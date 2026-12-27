"""R17 backend and dispatch governance counterexamples."""
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.dashboard.dashboard_control_center_routes import run_control_center_scan
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.governance.dispatch_governance_gate import verify_dispatch_governance
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.storage.ledgers.store_project_capability_matrix import load_project_capability_matrix, mark_project_model_quota, record_project_pool_dispatch, save_synced_project_matrix
from tests.test_s6_dispatch_gate_and_carry import _commit, _git, _seat_audit
from tests.test_u16_backend_and_gate import executor, request, write_json


def probe(pool, command):
    return {"pool": pool, "source": {"kind": "command", "argv": [command]},
            "parse": {"kind": "json_list", "list_key": "models", "id_key": "id"}}


def create_catalog(root, pairs):
    write_json(root / ".synodx" / "discovered-models.json",
               {"models": [{"pool": pool, "model_id": model} for pool, model in pairs]})


def make_receipt(request_dir, name, task_name, scope):
    body = scope if "\n" in scope else f"## Allowed Write Set\n- `{scope}`"
    task = ("# Task\n" + body + "\n").encode()
    output = ("completed work " + name + "\n").encode()
    (request_dir / task_name).write_bytes(task)
    (request_dir / (name + ".txt")).write_bytes(output)
    digest = hashlib.sha256
    write_json(request_dir / (name + ".json"), {
        "schema": "dispatch-receipt/1", "status": "dispatched",
        "execution": {"exit_code": 0, "semantic_state": "ok"},
        "output": {"file": name + ".txt", "bytes": len(output),
                   "sha256": digest(output).hexdigest()},
        "prompt": {"task_file": task_name, "bytes": len(task),
                   "sha256": digest(task).hexdigest()},
        "seats": {"execution": [{"pool": "pool-ok", "family": "author"}]},
    })


def add_commit(repo, name, value, receipt, task, package):
    content = ("VALUE = " + str(value) + "\n").encode()
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {"commit": _commit(repo, "change " + str(value)), "work_package": package,
            "files": [{"status": "A", "path": name,
                       "blob_sha256": hashlib.sha256(content).hexdigest()}],
            "receipt_path": receipt + ".json", "output_path": receipt + ".txt",
            "task_file": task}


def check_manifest(repo, request_dir, base, entries):
    write_json(request_dir / "dispatch-manifest.json", {
        "schema": "dispatch-governance-manifest/1", "commits": entries,
        "final_audit_seats": _seat_audit(),
    })
    return verify_dispatch_governance(repo, base_commit=base, request_dir=request_dir)


def codes(result):
    return {violation["code"] for violation in result["violations"]}


class R17BackendAndGateTests(unittest.TestCase):
    def test_r17_b04_single_pass_probe_gate_blocks_dynamic_undeclared_pool_under_default_disabled(self):
        config = {"project_id": "p", "enforce_pool_gates": True,
                  "default_pool_enabled": False, "pool_gates": {"pool-open": True}}
        specs = [probe("pool-open", "probe-open-stub"), probe("pool-q", "probe-q-stub")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch("synodx.runtime.discovery.runtime_model_probe.load_probe_specs", return_value=specs) as load:
                with mock.patch("synodx.runtime.discovery.runtime_model_probe._run_argv", return_value=('{"models": []}', None)) as run:
                    run_control_center_scan(root, effective_config=config, force_probe=True)
                    self.assertLessEqual(load.call_count, 1)
                    load.reset_mock()
                    sync_project_capability_matrix(root, effective_config=config, force_probe=True,
                                                   allow_live_probe=True, use_global_fallbacks=False)
                    self.assertLessEqual(load.call_count, 1)
                    self.assertTrue(any("probe-open-stub" in c.args[0] for c in run.call_args_list))
                    self.assertFalse(any("probe-q-stub" in c.args[0] for c in run.call_args_list))

    def test_r17_m01_corrupt_local_turn_executors_fails_closed_without_fallback_backfill(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, primary = base / "sub", base / "primary"
            root.mkdir()
            primary.mkdir()
            global_path = base / "global" / "turn-executors.json"
            primary_path = primary / ".synodx" / "turn-executors.json"
            write_json(global_path, [executor("G", "G1"), executor("G", "G2")])
            write_json(primary_path, [executor("P", "P1")])
            write_json(root / ".synodx" / "turn-executors.json",
                       {"executors": [{"pool": "L", "model_id": "L1", "argv_template": []}]})
            create_catalog(root, [("G", "G1"), ("L", "L1")])
            paths = (global_path, primary_path)
            with self.assertRaisesRegex(TaskTurnError, "invalid_executor_spec"):
                load_turn_executors(root, fallback_paths=paths)
            inspection = inspect_project_executors(root, {}, fallback_executor_paths=paths)
            self.assertFalse(inspection["configured"])
            self.assertEqual(inspection["executor_count"], 0)
            matrix = sync_project_capability_matrix(root, effective_config={}, primary_root=primary,
                global_config_path=global_path.parent / "user-config.json", allow_live_probe=False)
            self.assertFalse(matrix["pools"]["G"]["executor_configured"])
            model = matrix["models"]["G:G1"]
            self.assertFalse(model["dispatchable"])
            self.assertEqual(model["block_reason"], "invalid_executor_spec")

    def test_r17_m03_control_center_pool_and_model_gates_match_evaluate_pool_gate_policy(self):
        cases = [({"default_pool_enabled": False, "enforce_pool_gates": True}, False, False),
                 ({"enforce_pool_gates": False, "pool_gates": {"P": False}}, True, False)]
        for config, enabled, configured in cases:
            with self.subTest(config=config), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                create_catalog(root, [("P", "M")])
                scan = run_control_center_scan(root, effective_config=config, force_probe=True)
                pool = next(p for p in scan["pools"] if p["pool"] == "P")
                model = next(m for m in scan["models"] if m["pool"] == "P")
                self.assertEqual(pool["enabled"], enabled)
                self.assertEqual(pool["configured_enabled"], configured)
                self.assertEqual(pool["skipped_by_pool_gate"], not enabled)
                self.assertEqual(model["available"], enabled)
                if not enabled:
                    self.assertTrue(model["skipped_by_pool_gate"])

    def test_r17_m03_scan_syncs_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "project"
            root.mkdir()
            create_catalog(root, [("P", "M")])
            server, _ = make_dashboard_server(root, port=0, session_token="r16",
                global_config_path=base / "global.json", project_config_path=base / "project.json",
                registry_path=base / "registry.json")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                status, body = request("http://127.0.0.1:" + str(server.server_port),
                                       "/api/v1/discover/scan", {})
                self.assertEqual(status, 200)
                self.assertEqual(body["matrix_sync"]["status"], "synced")
                self.assertIsNotNone(load_project_capability_matrix(root))
                self.assertTrue(list(root.rglob("project-capability-matrix.json")))
            finally:
                server.coop_state["task_bridge"].stop(timeout_sec=3)
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_r17_m04_historical_dispatches_inherited_on_pool_reappearance_and_runtime_quota_blocks_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for _ in range(3):
                record_project_pool_dispatch(root, exec_pools=["P"])
            before = load_project_capability_matrix(root)
            self.assertEqual(before["pools"]["P"]["dispatches"]["total"], 3)
            saved = save_synced_project_matrix(root, project_id="p", config_digest="d", pools={}, models={})
            self.assertEqual(saved["historical_dispatches"]["P"]["total"], 3)
            record_project_pool_dispatch(root, exec_pools=["P"])
            self.assertEqual(load_project_capability_matrix(root)["pools"]["P"]["dispatches"]["total"], 4)
            saved = save_synced_project_matrix(root, project_id="p", config_digest="d",
                                               pools={"P": {}}, models={})
            self.assertEqual(saved["pools"]["P"]["dispatches"]["total"], 4)
            create_catalog(root, [("G", "G1")])
            write_json(root / ".synodx" / "turn-executors.json", [executor("G", "G1")])
            mark_project_model_quota(root, "G", "G1", quota_exhausted=True, source="runtime_failure")
            matrix = sync_project_capability_matrix(root, effective_config={}, allow_live_probe=False,
                                                    use_global_fallbacks=False)
            model = matrix["models"]["G:G1"]
            self.assertIs(model["quota_exhausted"], True)
            self.assertIs(model["dispatchable"], False)
            self.assertEqual(model["block_reason"], "quota_exhausted")

    def test_r17_g01_dispatch_gate_rejects_stripped_signoff_and_cross_task_receipt_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            repo, evidence = base_dir / "repo", base_dir / "request"
            repo.mkdir()
            evidence.mkdir()
            _git(repo, "init", "-q")
            (repo / "base.txt").write_text("base", encoding="utf-8")
            base = _commit(repo, "base")
            make_receipt(evidence, "receipt-a", "task-a.md", "tests/test_a.py")
            first = add_commit(repo, "tests/test_a.py", 1, "receipt-a", "task-a.md", "WP-A")
            (evidence / "evidence").mkdir()
            signoff = "evidence/dispatch-WP-X-SIGNOFF-receipt"
            make_receipt(evidence, signoff, "task-signoff.md", "tests/test_a.py")
            stripped = {**first, "receipt_path": signoff + ".json", "output_path": signoff + ".txt",
                        "task_file": "task-signoff.md"}
            result = check_manifest(repo, evidence, base, [stripped])
            self.assertFalse(result["ok"])
            self.assertTrue({"signoff_without_authoring_receipt", "unremediated_authoring_timeout"} <= codes(result), result)
            make_receipt(evidence, "receipt-b", "task-b.md", "synodx/b.py")
            second = add_commit(repo, "synodx/b.py", 2, "receipt-b", "task-b.md", "WP-B")
            valid = check_manifest(repo, evidence, base, [first, second])
            self.assertTrue(valid["ok"], valid)
            reused = {**second, "receipt_path": "receipt-a.json", "output_path": "receipt-a.txt",
                      "task_file": "task-a.md"}
            result = check_manifest(repo, evidence, base, [first, reused])
            self.assertFalse(result["ok"])
            self.assertIn("duplicate_execution_receipt", codes(result), result)
            make_receipt(evidence, "receipt-only-tests", "task-only-tests.md", "tests/test_a.py")
            swapped = {**second, "receipt_path": "receipt-only-tests.json",
                       "output_path": "receipt-only-tests.txt", "task_file": "task-only-tests.md"}
            result = check_manifest(repo, evidence, base, [first, swapped])
            self.assertFalse(result["ok"])
            self.assertIn("commit_file_not_in_task_scope", codes(result), result)
