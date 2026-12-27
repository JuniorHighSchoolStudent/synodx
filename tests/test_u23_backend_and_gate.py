"""U23 backend recovery, identity, CLI selection, and governance adversarial regressions."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.cli import dispatch_command
from synodx.orchestration.dispatch import dispatch_seats
from synodx.runtime.discovery import runtime_model_probe
from synodx.orchestration.mobile.mobile_task_executor import select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixCorruptError, ProjectCapabilityMatrixError, load_project_capability_matrix, load_project_known_quota, mark_project_model_quota, resolve_project_matrix_path
from synodx.policy.routing.user_selection_policy import apply_user_selection_policy
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u17_backend_and_gate import add_commit, check_manifest, codes, make_receipt
from tests.test_u18_backend_and_gate import make_repo
from tests.test_u22_backend_and_gate import (
    PROBE_OUTPUT, PROBE_SPEC, approval_pair, setup_catalog_project,
    setup_probe_project, sync)


class U23BackendAndGateTests(unittest.TestCase):
    def setUp(self):
        runtime_model_probe._CACHE.clear()

    def tearDown(self):
        runtime_model_probe._CACHE.clear()

    def exercise_offline_family_resync(self, root):
        old = {**PROBE_SPEC, "family_rules": [{"prefix": "M", "family": "old"}]}
        new = {**PROBE_SPEC, "family_rules": [{"prefix": "M", "family": "new"}]}
        setup_probe_project(root, old)
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            sync(root, {}, live=True, force=True, now_ts=100)
        setup_probe_project(root, new)
        cfg = {"exclude_families": ["new"]}
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            with mock.patch("synodx.runtime.discovery.runtime_model_probe.save_catalog_cache", return_value=False):
                sync(root, cfg, live=True, force=True, now_ts=200)
        runtime_model_probe._CACHE.clear()
        matrix = sync(root, cfg, live=False, now_ts=210)
        row = matrix["models"]["P:M1"]
        self.assertEqual((row["origin_family"], row["block_reason"]),
                         ("new", "excluded_by_family_filter"))
        self.assertEqual(inspect_project_executors(root, cfg)["available_pools"], [])
        with self.assertRaises(TaskTurnError):
            select_turn_executor(root, mode="work", effective_config=cfg, require_bound_model=True)
        self.assertEqual(approval_pair(root, cfg), (None, None))

    def exercise_declared_family_rejection(self, root):
        setup_catalog_project(root, declared_family="new")
        cfg = {"exclude_families": ["new"]}
        matrix = sync(root, cfg)
        persisted = load_project_capability_matrix(root)["models"]["P:M1"]
        self.assertEqual(matrix["models"]["P:M1"]["block_reason"], "excluded_by_family_filter")
        self.assertEqual((persisted["origin_family"], persisted["declared_family"]), ("new", "new"))
        profile = {"profile_id": "P:M1", "backend_pool_id": "P", "model_id": "M1",
                   "origin_family": "new", "declared_family": "new"}
        selected = apply_user_selection_policy([profile], cfg)
        self.assertEqual(selected["selected_profiles"], [])
        self.assertEqual(selected["deselected_profiles"][0]["deselection_reason"],
                         "excluded_by_family_filter")
        self.assertEqual(inspect_project_executors(root, cfg)["available_pools"], [])
        with self.assertRaises(TaskTurnError):
            select_turn_executor(root, mode="work", effective_config=cfg, require_bound_model=True)
        self.assertEqual(approval_pair(root, cfg), (None, None))

    def test_r23_m02_and_m03_offline_resync_after_failed_cache_write_and_declared_family_persistence(self):
        for exercise in (self.exercise_offline_family_resync, self.exercise_declared_family_rejection):
            with self.subTest(exercise=exercise.__name__), tempfile.TemporaryDirectory() as tmp:
                exercise(Path(tmp))

    def test_r23_m04_cli_scan_and_selection_profiles_preserve_observed_model_id_prefix_filtering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup_catalog_project(root, observed_model_id="Real-M1", origin_family="fam-a",
                                  declared_family="fam-a", capability_tier="tier_e1")
            cfg = {"exclude_model_prefixes": ["Real-"]}
            scan = dispatch_command._scan_project(root, cfg, False)
            profiles = dispatch_seats._selection_profiles(scan["models"])
            selection = apply_user_selection_policy(profiles, cfg)
            executors = [executor("P", "M1")]
            wanted, _ = dispatch_seats._classify(selection["selected_profiles"], executors, {})
            self.assertEqual(profiles[0]["observed_model_id"], "Real-M1")
            self.assertEqual(selection["selected_profiles"], [])
            self.assertEqual(selection["deselected_profiles"][0]["deselection_reason"],
                             "excluded_by_model_prefix")
            self.assertEqual(wanted, [])
            record_evidence(root, pool="P", model="M1", evidence_tier="verified_isolated_write",
                            now_ts=1000, ttl_seconds=500)
            policy = {}
            ok_models = dispatch_command._scan_project(root, policy, False)["models"]
            ok_profiles = dispatch_seats._selection_profiles(ok_models)
            quota = {("P", "M1"): {"quota_exhausted": False, "credit_multiplier": 0.5}}
            with mock.patch.object(dispatch_seats, "allocate_diverse_topology",
                                   wraps=dispatch_seats.allocate_diverse_topology) as allocate:
                ok = dispatch_seats.select_seats(
                    root, models=ok_models, selection_policy=policy, executors=executors,
                    exec_roles=("EXEC-E1",), audit_roles=(), now_ts=1000, quota_evidence=quota)
            candidate, seat = allocate.call_args.args[0][0], ok["exec_seats"][0]
            self.assertTrue(ok["ok"], ok)
            for row in (ok_profiles[0], candidate, seat):
                self.assertEqual((row["observed_model_id"], row["declared_family"]),
                                 ("Real-M1", "fam-a"))

    def exercise_corrupt_cached_recovery(self, root):
        setup_catalog_project(root)
        sync(root, {})
        mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
        path = resolve_project_matrix_path(root)
        document = json.loads(path.read_text(encoding="utf-8"))
        document["models"]["P:M1"] = {
            "pool": "P", "model_id": "M1", "quota_exhausted": False,
            "quota_source": "cached_probe", "quota_updated_at": 100, "quota_verified_at": 500}
        write_json(path, document)
        calls = (lambda: load_project_capability_matrix(root),
                 lambda: load_project_known_quota(root), lambda: sync(root, {}, now_ts=350))
        for call in calls:
            with self.subTest(call=call), self.assertRaises(ProjectCapabilityMatrixCorruptError):
                call()

    def exercise_untrusted_recovery_sources(self, root):
        setup_catalog_project(root)
        sync(root, {})
        mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
        for source in ("cached_probe", "runtime_failure", "unverified", [], None):
            with self.subTest(source=source):
                with self.assertRaises(ProjectCapabilityMatrixError) as caught:
                    mark_project_model_quota(root, "P", "M1", quota_exhausted=False,
                                             source=source, now_ts=500)
                self.assertEqual(caught.exception.code, "invalid_quota_source")
        self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], True)
        self.assertEqual(approval_pair(root, {}), (None, None))

    def exercise_inherited_recovery_source(self, root):
        setup_probe_project(root)
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            sync(root, {}, live=True, force=True, now_ts=100)
            mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
            recovered = sync(root, {}, live=True, force=True, now_ts=500)
            self.assertEqual(recovered["models"]["P:M1"]["quota_source"], "live_probe")
        runtime_model_probe._CACHE.clear()
        offline = sync(root, {}, live=False, now_ts=510)["models"]["P:M1"]
        self.assertEqual(offline["quota_source"], "live_probe")
        self.assertEqual(offline["quota_verified_at"], 500)
        self.assertIs(offline["quota_exhausted"], False)

    def test_r23_m05_untrusted_recovery_sources_and_corrupt_cached_probe_watermarks_fail_closed(self):
        exercises = (self.exercise_corrupt_cached_recovery, self.exercise_untrusted_recovery_sources,
                     self.exercise_inherited_recovery_source)
        for exercise in exercises:
            with self.subTest(exercise=exercise.__name__), tempfile.TemporaryDirectory() as tmp:
                exercise(Path(tmp))

    def exercise_collision_free_retention(self, root):
        rows = [{"pool": "P:sub", "model_id": "M1"}, {"pool": "P", "model_id": "sub:M1"}]
        catalog = root / ".synodx" / "discovered-models.json"
        write_json(catalog, {"models": rows})
        write_json(root / ".synodx" / "turn-executors.json",
                   [executor("P:sub", "M1"), executor("P", "sub:M1")])
        matrix = sync(root, {})
        self.assertEqual(set(matrix["models"]), {"P%3Asub:M1", "P:sub:M1"})
        mark_project_model_quota(root, "P:sub", "M1", quota_exhausted=True, now_ts=400)
        write_json(catalog, {"models": list(reversed(rows))})
        matrix = sync(root, {}, now_ts=410)
        self.assertIs(matrix["models"]["P%3Asub:M1"]["quota_exhausted"], True)
        self.assertIsNot(matrix["models"]["P:sub:M1"]["quota_exhausted"], True)
        self.assertIs(matrix["models"]["P:sub:M1"]["dispatchable"], True)
        self.assertEqual(inspect_project_executors(root, {})["available_pools"], ["P"])
        chosen = select_turn_executor(root, mode="work", effective_config={}, require_bound_model=True)
        self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("P", "sub:M1"))
        self.assertEqual(approval_pair(root, {}), ("P", "sub:M1"))

    def exercise_ambiguous_legacy_rejection(self, root):
        setup_catalog_project(root)
        sync(root, {})
        path = resolve_project_matrix_path(root)
        base = json.loads(path.read_text(encoding="utf-8"))
        ambiguous = json.loads(json.dumps(base))
        ambiguous["models"] = {"P:sub:M1": {"quota_exhausted": None, "quota_source": None}}
        duplicate = json.loads(json.dumps(base))
        row = {"pool": "P:sub", "model_id": "M1", "quota_exhausted": None, "quota_source": None}
        duplicate["models"] = {"P%3Asub:M1": row, "P:sub:M1": dict(row)}
        for document in (ambiguous, duplicate):
            with self.subTest(document=document):
                write_json(path, document)
                with self.assertRaises(ProjectCapabilityMatrixCorruptError):
                    load_project_capability_matrix(root)

    def test_r23_m06_collision_free_colon_pool_and_colon_model_keys_and_ambiguous_legacy_rejection(self):
        for exercise in (self.exercise_collision_free_retention, self.exercise_ambiguous_legacy_rejection):
            with self.subTest(exercise=exercise.__name__), tempfile.TemporaryDirectory() as tmp:
                exercise(Path(tmp))

    def exercise_positive_write_set_grammar(self, base):
        scopes = ("## 1. Not Allowed Write Set\n- `tests/test_a.py`\n",
                  "## 非独占写集\n- `tests/test_a.py`\n",
                  "## Allowed Write Set\nDo not edit the following files:\n- `tests/test_a.py`\n",
                  "## Allowed Write Set\n- `tests/test_a.py`\n  只读\n")
        for index, scope in enumerate(scopes):
            with self.subTest(index=index):
                fixture = base / str(index)
                fixture.mkdir()
                repo, evidence, base_commit = make_repo(fixture)
                make_receipt(evidence, "receipt-b", "task-b.md", scope)
                entry = add_commit(repo, "tests/test_a.py", 1, "receipt-b", "task-b.md", "WP-B")
                result = check_manifest(repo, evidence, base_commit, [entry])
                self.assertIs(result["ok"], False, result)
                expected = {"task_write_set_unverifiable", "commit_file_not_in_task_scope"}
                self.assertTrue(expected <= codes(result), result)

    def build_dual_receipts(self, base, author_scope="tests/test_a.py"):
        repo, evidence, base_commit = make_repo(base)
        make_receipt(evidence, "direct-1", "task-direct.md", "tests/test_a.py")
        make_receipt(evidence, "author-1", "task-author.md", author_scope)
        entry = add_commit(repo, "tests/test_a.py", 1, "direct-1", "task-direct.md", "WP-A")
        entry.update(authoring_receipt_path="author-1.json", exec_profile="profile-a")
        for name in ("direct-1", "author-1"):
            receipt = json.loads((evidence / (name + ".json")).read_text(encoding="utf-8"))
            receipt["seats"]["execution"][0]["profile_id"] = "profile-a"
            write_json(evidence / (name + ".json"), receipt)
        return repo, evidence, base_commit, entry

    def exercise_authoring_commit_checks(self, base):
        variants = (("author_scope", "commit_file_not_in_authoring_task_scope"),
                    ("zero_source", "invalid_source_commit"),
                    ("unknown_source", "source_commit_not_in_output"),
                    ("missing_profile", "exec_profile_missing"))
        for name, expected in variants:
            with self.subTest(name=name):
                fixture = base / name
                fixture.mkdir()
                scope = "tests/test_elsewhere.py" if name == "author_scope" else "tests/test_a.py"
                repo, evidence, base_commit, entry = self.build_dual_receipts(fixture, scope)
                if name == "zero_source":
                    entry["source_commit"] = "0" * 40
                elif name == "unknown_source":
                    entry["source_commit"] = "a" * 40
                elif name == "missing_profile":
                    del entry["exec_profile"]
                result = check_manifest(repo, evidence, base_commit, [entry])
                self.assertIs(result["ok"], False, result)
                self.assertIn(expected, codes(result), result)

    def test_r23_g01_g02_and_arch_g01_positive_write_set_grammar_bare_readonly_and_authoring_commit_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_positive_write_set_grammar(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_authoring_commit_checks(Path(tmp))


if __name__ == "__main__":
    unittest.main()
