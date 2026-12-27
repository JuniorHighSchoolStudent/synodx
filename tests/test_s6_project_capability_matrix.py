"""WP-S6-MATRIX-A: 每项目能力-权重矩阵表存储（L3）与同步器（L4）回归测试。"""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.evidence.capability_evidence_catalog_cache import catalog_cache_path
from synodx.runtime.evidence.capability_evidence_store import evidence_store_path
from synodx.interfaces.dashboard.dashboard_control_center_routes import run_control_center_scan
from synodx.orchestration.projects.project_capability_matrix import _runtime_base, fallback_runtime_paths, sync_project_capability_matrix
from synodx.storage.ledgers.store_project_capability_matrix import PROJECT_CAPABILITY_MATRIX_SCHEMA, ProjectCapabilityMatrixCorruptError, ProjectCapabilityMatrixError, load_project_capability_matrix, load_project_known_quota, load_project_pool_usage, mark_project_model_quota, record_project_pool_dispatch, resolve_project_matrix_path, save_synced_project_matrix

_NOW = 1000


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _executor(pool, model_id):
    return {"pool": pool, "model_id": model_id, "modes": ["ask"],
            "argv_template": ["python", "-c", "pass"], "stdin_mode": "prompt"}


def _write_global_runtime(global_dir):
    """全局目录：用户配置 + 模型探测清单 + 三池执行器。"""
    global_dir.mkdir(parents=True, exist_ok=True)
    probes = []
    for pool, model_id, token in (("kimi-code-pool", "kimi-k3", "kimi"),
                                  ("doubao-pool", "doubao-pro", "doubao"),
                                  ("codebuddy-pool", "codebuddy-1", "codebuddy"),
                                  ("stray-pool", "stray-model", "stray")):
        source = global_dir / f"probe-{pool}.json"
        _write_json(source, {"models": [{"id": model_id}]})
        probes.append({"pool": pool, "source": {"kind": "json_file", "path": str(source)},
                       "parse": {"kind": "json_list", "list_key": "models", "id_key": "id"},
                       "tier_rules": [{"contains": token, "tier": "tier_e2"}]})
    _write_json(global_dir / "model-probes.json",
                {"schema": "model-probes/1", "probes": probes})
    _write_json(global_dir / "turn-executors.json", {"executors": [
        _executor("kimi-code-pool", "kimi-k3"), _executor("doubao-pool", "doubao-pro"),
        _executor("codebuddy-pool", "codebuddy-1")]})
    _write_json(global_dir / "user-config.json", {
        "schema": "user-global-config/1",
        "pool_usage_weights": {"kimi-code-pool": 2.0}})


class StoreMatrixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_counts_pressures_and_reweight_keep_history(self):
        self.assertEqual(resolve_project_matrix_path(self.root),
                         self.root / ".synodx" / "project-capability-matrix.json")
        self.assertIsNone(load_project_capability_matrix(self.root))
        record_project_pool_dispatch(self.root, exec_pools=("pool-a",), audit_pools=("pool-b",),
                                     turn_pool="pool-a", role="EXEC-E1", now_ts=_NOW)
        receipt = record_project_pool_dispatch(self.root, exec_pools=("pool-a",),
                                               now_ts=_NOW + 1)
        self.assertEqual(load_project_pool_usage(self.root), {"pool-a": 3, "pool-b": 0})
        self.assertEqual(load_project_pool_usage(self.root, kind="audit"),
                         {"pool-a": 0, "pool-b": 1})
        self.assertEqual(load_project_pool_usage(self.root, kind="all"),
                         {"pool-a": 3, "pool-b": 1})
        self.assertEqual(receipt["exec_usage"]["pool-a"], 3)
        document = save_synced_project_matrix(
            self.root, project_id="reports", config_digest="d1",
            pools={"pool-a": {"usage_weight": 2.0}, "pool-b": {"usage_weight": 4.0}},
            models={}, now_ts=_NOW + 2)
        self.assertEqual(document["schema"], PROJECT_CAPABILITY_MATRIX_SCHEMA)
        self.assertEqual(document["pools"]["pool-a"]["dispatches"],
                         {"exec": 2, "audit": 0, "turn": 1, "total": 3})
        self.assertEqual(document["pools"]["pool-a"]["exec_pressure"], 1.5)
        self.assertEqual(document["pools"]["pool-b"]["audit_pressure"], 0.25)
        resaved = save_synced_project_matrix(
            self.root, project_id="reports", config_digest="d2",
            pools={"pool-a": {"usage_weight": 4.0}, "pool-b": {"usage_weight": 4.0}},
            models={}, now_ts=_NOW + 3)
        self.assertEqual(resaved["pools"]["pool-a"]["dispatches"]["total"], 3)
        self.assertEqual(resaved["pools"]["pool-a"]["exec_pressure"], 0.75)
        self.assertEqual(len(resaved["recent_dispatches"]), 2)
        (self.root / ".git" / "synodx").mkdir(parents=True)
        self.assertEqual(resolve_project_matrix_path(self.root),
                         self.root / ".git" / "synodx" / "project-capability-matrix.json")

    def test_corrupt_documents_fail_closed(self):
        path = self.root / "matrix.json"
        schema = PROJECT_CAPABILITY_MATRIX_SCHEMA
        broken_counts = {"exec": True, "audit": 0, "turn": 0, "total": 1}
        negative = {"exec": -1, "audit": 0, "turn": 0, "total": 0}
        payloads = ["{broken", "[]", json.dumps({"schema": "other/1", "pools": {}, "models": {}}),
                    json.dumps({"schema": schema, "pools": {}, "models": []}),
                    json.dumps({"schema": schema, "models": {}}),
                    json.dumps({"schema": schema, "pools": {"p": {"dispatches": broken_counts}},
                                "models": {}}),
                    json.dumps({"schema": schema, "pools": {"p": {"dispatches": negative}},
                                "models": {}})]
        for payload in payloads:
            path.write_text(payload, encoding="utf-8")
            with self.assertRaises(ProjectCapabilityMatrixCorruptError) as caught:
                load_project_capability_matrix(self.root, matrix_path=path)
            self.assertEqual((caught.exception.code, caught.exception.status_code),
                             ("project_capability_matrix_corrupt", 500))
        with self.assertRaises(ProjectCapabilityMatrixError) as caught:
            load_project_pool_usage(self.root, kind="bogus", matrix_path=path)
        self.assertEqual((caught.exception.code, caught.exception.status_code),
                         ("invalid_usage_kind", 400))

    def test_known_quota_bool_only_and_runtime_exhaustion_survives(self):
        def sync(models, stamp):
            return save_synced_project_matrix(
                self.root, project_id="p", config_digest="d",
                pools={"pool-a": {"usage_weight": 1.0}}, models=models, now_ts=stamp)

        sync({"pool-a:m1": {"pool": "pool-a", "model_id": "m1", "quota_exhausted": None},
              "pool-a:m2": {"pool": "pool-a", "model_id": "m2", "quota_exhausted": False,
                            "credit_multiplier": 0.5}}, _NOW)
        self.assertEqual(load_project_known_quota(self.root), {
            ("pool-a", "m2"): {"quota_exhausted": False, "credit_multiplier": 0.5}})
        mark_project_model_quota(self.root, "pool-a", "m1", quota_exhausted=True,
                                 now_ts=_NOW + 1)
        self.assertIs(load_project_known_quota(self.root)[("pool-a", "m1")]["quota_exhausted"],
                      True)
        kept = sync({"pool-a:m1": {"pool": "pool-a", "model_id": "m1",
                                   "quota_exhausted": None}}, _NOW + 2)
        self.assertIs(kept["models"]["pool-a:m1"]["quota_exhausted"], True)
        self.assertEqual(kept["models"]["pool-a:m1"]["quota_source"], "runtime_failure")
        recovered = sync({"pool-a:m1": {"pool": "pool-a", "model_id": "m1",
                                        "quota_exhausted": False,
                                        "quota_source": "live_probe"}}, _NOW + 3)
        self.assertIs(recovered["models"]["pool-a:m1"]["quota_exhausted"], False)
        self.assertEqual(recovered["models"]["pool-a:m1"]["quota_source"], "live_probe")

    def test_linked_worktree_shares_main_repo_runtime_paths(self):
        main_repo = self.root / "main"
        wt = self.root / "wt"
        main_repo.mkdir()

        def git(*args):
            subprocess.run(["git", *args], cwd=main_repo, check=True,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")

        git("init")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "init")
        git("worktree", "add", "-b", "wt-paths", str(wt))
        try:
            self.assertTrue((wt / ".git").is_file())
            expected_base = (main_repo / ".git" / "synodx").resolve()
            self.assertEqual(_runtime_base(wt).resolve(), expected_base)
            self.assertEqual(resolve_project_matrix_path(wt).resolve(),
                             expected_base / "project-capability-matrix.json")
            self.assertEqual(resolve_project_matrix_path(wt).resolve(),
                             resolve_project_matrix_path(main_repo).resolve())
            self.assertEqual(evidence_store_path(wt).resolve(),
                             expected_base / "capability-evidence.json")
            self.assertEqual(evidence_store_path(wt).resolve(),
                             evidence_store_path(main_repo).resolve())
            self.assertEqual(catalog_cache_path(wt).resolve(),
                             expected_base / "model-probes-cache.json")
            self.assertEqual(catalog_cache_path(wt).resolve(),
                             catalog_cache_path(main_repo).resolve())
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)],
                           cwd=main_repo, check=False, capture_output=True,
                           text=True, encoding="utf-8", errors="replace")

    def test_linked_worktree_control_center_scan_reads_main_runtime(self):
        main_repo = self.root / "main-scan"
        wt = self.root / "wt-scan"
        other = self.root / "other-project"
        main_repo.mkdir()
        other.mkdir()

        def git(*args):
            subprocess.run(["git", *args], cwd=main_repo, check=True,
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")

        git("init")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "init")
        git("worktree", "add", "-b", "wt-scan", str(wt))
        try:
            self.assertTrue((wt / ".git").is_file())
            runtime_dir = main_repo / ".git" / "synodx"
            _write_json(runtime_dir / "discovered-models.json", {"models": [
                {"pool": "pool-cat", "model_id": "cat-model-1"}]})
            _write_json(runtime_dir / "turn-executors.json", {"executors": [
                _executor("pool-exec", "exec-model-1")]})
            cfg = {"project_id": "scan-proj"}
            with mock.patch("synodx.interfaces.dashboard.dashboard_control_center_routes.probe_all_pools",
                            return_value={}):
                main_scan = run_control_center_scan(main_repo, effective_config=cfg)
                wt_scan = run_control_center_scan(wt, effective_config=cfg)
            self.assertEqual(wt_scan["models"], main_scan["models"])
            found = {(row["pool"], row["model_id"]) for row in wt_scan["models"]}
            self.assertEqual(found, {("pool-cat", "cat-model-1"),
                                     ("pool-exec", "exec-model-1")})
            fallbacks = fallback_runtime_paths(
                "turn-executors.json",
                global_config_path=self.root / "empty-home" / "user-config.json",
                primary_root=wt, target_root=other)
            self.assertIn((runtime_dir / "turn-executors.json").resolve(),
                          tuple(path.resolve() for path in fallbacks))
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)],
                           cwd=main_repo, check=False, capture_output=True,
                           text=True, encoding="utf-8", errors="replace")


class SyncMatrixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.global_dir = base / "home" / ".synodx"
        self.reports = base / "reports"
        self.reports.mkdir()
        self.config = self.global_dir / "user-config.json"
        _write_global_runtime(self.global_dir)

    def test_fallback_paths_skip_local_and_missing_files(self):
        self.assertEqual(fallback_runtime_paths(
            "turn-executors.json", global_config_path=self.config,
            primary_root=self.reports, target_root=self.reports),
            (self.global_dir / "turn-executors.json",))
        self.assertEqual(fallback_runtime_paths(
            "absent.json", global_config_path=self.config, target_root=self.reports), ())

    def test_external_project_backfills_executors_and_probes(self):
        document = sync_project_capability_matrix(
            self.reports, global_config_path=self.config, now_ts=_NOW, force_probe=True)
        for pool in ("kimi-code-pool", "doubao-pool", "codebuddy-pool"):
            self.assertTrue(document["pools"][pool]["executor_configured"], pool)
        kimi = document["models"]["kimi-code-pool:kimi-k3"]
        self.assertEqual((kimi["quota_exhausted"], kimi["quota_source"]), (False, "live_probe"))
        self.assertEqual((kimi["capability_tier"], kimi["dispatchable"], kimi["block_reason"]),
                         ("tier_e2", True, None))
        self.assertEqual(document["pools"]["kimi-code-pool"]["usage_weight"], 2.0)
        stray = document["models"]["stray-pool:stray-model"]
        self.assertFalse(stray["dispatchable"])
        self.assertEqual(stray["block_reason"], "executor_not_configured")
        self.assertFalse(document["pools"]["stray-pool"]["executor_configured"])

    def test_catalog_models_dedupe_per_pool_key(self):
        _write_json(self.reports / ".synodx" / "discovered-models.json", {"models": [
            {"pool": "pool-a", "model_id": "shared"},
            {"pool": "pool-b", "model_id": "shared"}]})
        _write_json(self.reports / ".synodx" / "turn-executors.json", {"executors": [
            _executor("pool-a", "shared"), _executor("pool-b", "shared")]})
        document = sync_project_capability_matrix(
            self.reports, global_config_path=self.config, now_ts=_NOW, force_probe=True)
        self.assertIn("pool-a:shared", document["models"])
        self.assertIn("pool-b:shared", document["models"])
        self.assertTrue(document["models"]["pool-b:shared"]["dispatchable"])

    def test_pool_gate_blocks_models_with_reason(self):
        _write_json(self.reports / "coordination" / "project-config.json", {
            "schema": "project-coop-config/1", "project_id": "reports",
            "pool_gates": {"codebuddy-pool": {"enabled": False, "reason": "budget"}}})
        document = sync_project_capability_matrix(
            self.reports, global_config_path=self.config, now_ts=_NOW, force_probe=True)
        self.assertFalse(document["pools"]["codebuddy-pool"]["enabled"])
        blocked = document["models"]["codebuddy-pool:codebuddy-1"]
        self.assertFalse(blocked["dispatchable"])
        self.assertEqual(blocked["block_reason"], "budget")
        self.assertTrue(document["models"]["doubao-pool:doubao-pro"]["dispatchable"])
        self.assertFalse(document["pools"]["codebuddy-pool"]["executor_configured"])


if __name__ == "__main__":
    unittest.main()
