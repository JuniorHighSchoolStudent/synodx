"""U22 metadata precedence, quota watermarks, colon pool keys, and gate authoring regressions."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from synodx.interfaces.dashboard import dashboard_scheduler_routes
from synodx.runtime.discovery import runtime_model_probe
from synodx.interfaces.governance.dispatch_governance_gate import verify_dispatch_governance
from synodx.orchestration.mobile.mobile_task_executor import select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixCorruptError, encode_model_key, load_project_capability_matrix, load_project_known_quota, mark_project_model_quota, record_project_pool_dispatch, resolve_project_matrix_path
from synodx.policy.routing.user_selection_policy import apply_user_selection_policy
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
def setup_probe_project(root, spec=None):
    write_json(root / ".synodx" / "model-probes.json",
               {"schema": "model-probes/1", "probes": [spec or PROBE_SPEC]})
    write_json(root / ".synodx" / "turn-executors.json", [executor("P", "M1")])
def setup_catalog_project(root, **meta):
    write_json(root / ".synodx" / "discovered-models.json",
               {"models": [{"pool": "P", "model_id": "M1", **meta}]})
    write_json(root / ".synodx" / "turn-executors.json", [executor("P", "M1")])
def approval_pair(root, config):
    plan = {"route": "approval_gated", "root": Path(root), "mode": "work", "pool": None,
            "effective": config, "expected": "a" * 40, "prompt": "work", "effort": "",
            "turn_id": "trn-test", "project_id": "proj", "session_id": "sess",
            "authz": {"require_readonly": False, "required_permission": "workspace_write"}}
    try:
        binding = dashboard_scheduler_routes._approval_binding(plan)
    except TaskTurnError:
        return (None, None)
    return (binding.get("approved_pool"), binding.get("approved_model"))
class U22BackendAndGateTests(unittest.TestCase):
    def setUp(self):
        runtime_model_probe._CACHE.clear()
    def tearDown(self):
        runtime_model_probe._CACHE.clear()
    def exercise_m01_stale_cache(self, root):
        old = {**PROBE_SPEC, "family_rules": [{"prefix": "M", "family": "old"}]}
        new = {**PROBE_SPEC, "family_rules": [{"prefix": "M", "family": "new"}]}
        setup_probe_project(root, old)
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            first = sync(root, {}, live=True, force=True, now_ts=100)
        self.assertIs(first["models"]["P:M1"]["dispatchable"], True)
        setup_probe_project(root, new)
        cfg = {"exclude_families": ["new"]}
        runtime_model_probe._CACHE.clear()
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            with mock.patch("synodx.runtime.discovery.runtime_model_probe.save_catalog_cache", return_value=False):
                matrix = sync(root, cfg, live=True, force=True, now_ts=200)
        self.assertEqual(matrix["models"]["P:M1"]["block_reason"], "excluded_by_family_filter")
        self.assertEqual(inspect_project_executors(root, cfg)["available_pools"], [])
        with self.assertRaises(TaskTurnError):
            select_turn_executor(root, mode="work", effective_config=cfg, require_bound_model=True)
        self.assertEqual(approval_pair(root, cfg), (None, None))
    def exercise_m01_observed_model(self, root):
        setup_catalog_project(root, observed_model_id="Real-M1")
        cfg = {"exclude_model_prefixes": ["Real-"]}
        sync(root, cfg)
        (root / ".synodx" / "discovered-models.json").unlink()
        matrix = sync(root, cfg)
        self.assertEqual(matrix["models"]["P:M1"]["block_reason"], "excluded_by_model_prefix")
        inspection = inspect_project_executors(root, cfg)
        self.assertEqual((inspection["available_pools"], inspection["blocked_pools"]), ([], ["P"]))
        with self.assertRaises(TaskTurnError):
            select_turn_executor(root, mode="work", effective_config=cfg, require_bound_model=True)
        self.assertEqual(approval_pair(root, cfg), (None, None))
    def test_r22_m01_failed_cache_write_never_lets_stale_cache_override_new_matrix_and_preserves_observed_model_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_m01_stale_cache(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_m01_observed_model(Path(tmp))
    def test_r22_m02_and_arch_major1_contradictory_quota_timestamps_and_invalid_model_quota_sources_fail_closed(self):
        hq = {"pool": "P", "model_id": "M1", "quota_exhausted": True, "quota_source": "runtime_failure", "quota_updated_at": 400, "quota_verified_at": None}
        model = {"pool": "P", "model_id": "M1", "quota_exhausted": True, "quota_source": "runtime_failure", "quota_updated_at": 400}
        variants = (("historical_quotas", {**hq, "quota_verified_at": 500}),
                    ("historical_quotas", {**hq, "quota_source": []}),
                    ("historical_quotas", {**hq, "quota_source": {}}),
                    ("models", {**model, "quota_source": "invalid_source"}),
                    ("models", {**model, "quota_source": []}),
                    ("models", {**model, "quota_verified_at": 500}))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup_probe_project(root)
            sync(root, {})
            path = resolve_project_matrix_path(root)
            template = json.loads(path.read_text(encoding="utf-8"))
            with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
                for section, row in variants:
                    with self.subTest(section=section, row=row):
                        document = json.loads(json.dumps(template))
                        document[section] = {"P:M1": row}
                        write_json(path, document)
                        calls = (lambda: load_project_capability_matrix(root),
                                 lambda: load_project_known_quota(root),
                                 lambda: sync(root, {}, live=True, force=True, now_ts=350))
                        for call in calls:
                            with self.assertRaises(ProjectCapabilityMatrixCorruptError):
                                call()
    def test_r22_m03_colon_pool_name_roundtrip_across_sync_dispatch_and_quota_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_json(root / ".synodx" / "discovered-models.json", {"models": [{"pool": "P:sub", "model_id": "M1"}]})
            write_json(root / ".synodx" / "turn-executors.json", [executor("P:sub", "M1")])
            sync(root, {})
            record_project_pool_dispatch(root, exec_pools=("P:sub",), now_ts=300)
            mark_project_model_quota(root, "P:sub", "M1", quota_exhausted=True, now_ts=400)
            matrix = load_project_capability_matrix(root)
            known = load_project_known_quota(root)
            self.assertIn(encode_model_key("P:sub", "M1"), matrix["models"])
            self.assertIs(known[("P:sub", "M1")]["quota_exhausted"], True)
            sync(root, {"enforce_pool_gates": True, "pool_gates": {"P:sub": False}}, now_ts=410)
            reopened = sync(root, {"enforce_pool_gates": True, "pool_gates": {"P:sub": True}}, now_ts=420)
            self.assertEqual(reopened["models"][encode_model_key("P:sub", "M1")]["pool"], "P:sub")
            self.assertEqual(reopened["pools"]["P:sub"]["dispatches"]["exec"], 1)
            self.assertIs(load_project_known_quota(root)[("P:sub", "M1")]["quota_exhausted"], True)
    def test_r22_m04_known_quota_exhaustion_blocks_inspector_selector_and_approval_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            setup_probe_project(root)
            with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
                sync(root, {}, live=True, force=True, now_ts=100)
                mark_project_model_quota(root, "P", "M1", quota_exhausted=True, now_ts=400)
                blocked = sync(root, {}, live=True, force=True, now_ts=350)
                self.assertIs(blocked["models"]["P:M1"]["dispatchable"], False)
                self.assertIs(load_project_known_quota(root)[("P", "M1")]["quota_exhausted"], True)
                inspection = inspect_project_executors(root, {})
                self.assertEqual((inspection["available_pools"], inspection["blocked_pools"]), ([], ["P"]))
                with self.assertRaises(TaskTurnError):
                    select_turn_executor(root, mode="work", effective_config={}, require_bound_model=True)
                self.assertEqual(approval_pair(root, {}), (None, None))
                recovered = sync(root, {}, live=True, force=True, now_ts=500)
                self.assertIs(recovered["models"]["P:M1"]["dispatchable"], True)
                self.assertEqual(inspect_project_executors(root, {})["available_pools"], ["P"])
                chosen = select_turn_executor(root, mode="work", effective_config={}, require_bound_model=True)
                self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("P", "M1"))
                self.assertEqual(approval_pair(root, {}), ("P", "M1"))
    def exercise_m05_include_models(self, root):
        setup_catalog_project(root)
        profile = {"profile_id": "p1", "model_id": "M1", "backend_pool_id": "P"}
        allowed = {"pool_include_models": {"P": []}}
        selection = apply_user_selection_policy([profile], allowed)
        self.assertEqual([row["model_id"] for row in selection["selected_profiles"]], ["M1"])
        matrix = sync(root, allowed)
        self.assertIs(matrix["models"]["P:M1"]["dispatchable"], True)
        self.assertEqual(inspect_project_executors(root, allowed)["available_pools"], ["P"])
        chosen = select_turn_executor(root, mode="work", effective_config=allowed, require_bound_model=True)
        self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("P", "M1"))
        denied = {"pool_include_models": {"P": ["M2"]}}
        selection = apply_user_selection_policy([profile], denied)
        self.assertEqual(selection["selected_profiles"], [])
        self.assertEqual(selection["deselected_profiles"][0]["deselection_reason"],
                         "excluded_by_pool_model_allowlist")
        matrix = sync(root, denied)
        self.assertEqual(matrix["models"]["P:M1"]["block_reason"], "excluded_by_pool_model_allowlist")
        self.assertEqual(inspect_project_executors(root, denied)["available_pools"], [])
        with self.assertRaises(TaskTurnError):
            select_turn_executor(root, mode="work", effective_config=denied, require_bound_model=True)
    def exercise_m05_padded_probe_pool(self, root):
        setup_probe_project(root, {**PROBE_SPEC, "pool": " P "})
        slotted = {"pool": "P", "modes": ["ask", "work"], "argv_template": [*EXEC_ARGV, "{model}"],
                   "skip_which_check": True}
        write_json(root / ".synodx" / "turn-executors.json", [slotted])
        with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=PROBE_OUTPUT):
            sync(root, {}, live=True, force=True, now_ts=100)
        runtime_model_probe._CACHE.clear()
        matrix = sync(root, {})
        self.assertIs(matrix["models"]["P:M1"]["dispatchable"], True)
        self.assertNotIn(" P :M1", matrix["models"])
        self.assertEqual(inspect_project_executors(root, {})["available_pools"], ["P"])
        chosen = select_turn_executor(root, mode="work", effective_config={}, require_bound_model=True)
        self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("P", "M1"))
    def test_r22_m05_empty_pool_include_models_parity_and_padded_probe_pool_key_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_m05_include_models(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_m05_padded_probe_pool(Path(tmp))
    def exercise_g01_negated_scopes(self, base):
        scopes = ("## Allowed Write Set (只读)\n- `tests/test_a.py`\n",
                  "## Not Allowed Write Set\n- `tests/test_a.py`\n",
                  "## Allowed Write Set\n- `tests/test_a.py`\n  只读，不可修改\n")
        for index, scope in enumerate(scopes):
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
    def build_dual_receipts(self, base):
        repo, evidence, base_commit = make_repo(base)
        make_receipt(evidence, "direct-1", "task-direct.md", "tests/test_a.py")
        make_receipt(evidence, "author-1", "task-author.md", "tests/test_a.py")
        entry = add_commit(repo, "tests/test_a.py", 1, "direct-1", "task-direct.md", "WP-A")
        entry.update(authoring_receipt_path="author-1.json", exec_profile="profile-a")
        for name in ("direct-1", "author-1"):
            receipt = json.loads((evidence / (name + ".json")).read_text(encoding="utf-8"))
            receipt["seats"]["execution"][0]["profile_id"] = "profile-a"
            write_json(evidence / (name + ".json"), receipt)
        return repo, evidence, base_commit, entry
    def exercise_g02_authoring_receipts(self, base):
        variants = (("digest", "authoring_task_digest_mismatch"),
                    ("missing_task", "authoring_task_file_missing"),
                    ("failed_status", "authoring_receipt_not_dispatched"),
                    ("profile", "authoring_exec_profile_mismatch"))
        for name, expected in variants:
            with self.subTest(name=name):
                fixture = base / name
                fixture.mkdir()
                repo, evidence, base_commit, entry = self.build_dual_receipts(fixture)
                author_path = evidence / "author-1.json"
                receipt = json.loads(author_path.read_text(encoding="utf-8"))
                if name == "digest":
                    (evidence / "task-author.md").write_text("tampered\n", encoding="utf-8")
                elif name == "missing_task":
                    (evidence / "task-author.md").unlink()
                elif name == "failed_status":
                    receipt["status"] = "failed"
                    write_json(author_path, receipt)
                else:
                    receipt["seats"]["execution"][0]["profile_id"] = "profile-b"
                    write_json(author_path, receipt)
                write_json(evidence / "dispatch-manifest.json", {
                    "schema": "dispatch-governance-manifest/1", "commits": [entry],
                    "final_audit_seats": _seat_audit()})
                result = verify_dispatch_governance(repo, base_commit=base_commit,
                                                    request_dir=evidence)
                self.assertIs(result["ok"], False, result)
                self.assertIn(expected, codes(result), result)
    def test_r22_g01_and_g02_negated_headers_continuation_readonly_and_independent_authoring_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_g01_negated_scopes(Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise_g02_authoring_receipts(Path(tmp))
if __name__ == "__main__":
    unittest.main()
