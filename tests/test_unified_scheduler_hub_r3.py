"""S5 impl-r4 核心回归：B09/B10 与 M01/M02/M07 fail-closed 合同。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.dashboard import dashboard_scheduler_routes
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_executor import load_turn_executors
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, create_task_turn, get_task_turn
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub


def _outcome(**fields) -> dict:
    base = {"ok": True, "cancelled": False, "reply_text": "done", "exit_code": 0, "error_code": None, "stderr_excerpt": "",
            "duration_ms": 1, "process_spawned": True, "qualified_stop_proven": True}
    return {**base, **fields}


def _write_config(path: Path, **overrides) -> None:
    config = {"schema": "project-coop-config/1", "mode": "active",
              "enforce_pool_gates": False, "default_pool_enabled": True}
    config.update(overrides)
    if config.get("mode") == "active":
        from tests._owner_auth_helper import write_active_test_config
        root = path.parent.parent if path.parent.name == "coordination" else path.parent
        write_active_test_config(root, config, config_path=path)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config), encoding="utf-8")


def _project(base: Path, name: str, *, pools=("pool-a",), **config) -> dict:
    root = base / name
    cfg_path = root / "coordination" / "project-config.json"
    _write_config(cfg_path, **config)
    rows = [{"pool": pool, "model_id": "m-" + pool, "modes": ["ask", "work"],
             "declared_readonly": True, "argv_template": [sys.executable, "-c", "pass"],
             "skip_which_check": True} for pool in pools]
    (root / ".synodx").mkdir(parents=True, exist_ok=True)
    (root / ".synodx" / "turn-executors.json").write_text(json.dumps(rows), encoding="utf-8")
    return {"project_id": name, "target_root": str(root), "config_path": str(cfg_path), "mode": "observe"}


def _unreadable_path(target: Path):
    real = Path.read_bytes

    def read_bytes(path, *args, **kwargs):
        if path == target:
            raise OSError("unreadable config")
        return real(path, *args, **kwargs)

    return mock.patch.object(Path, "read_bytes", read_bytes)


class CoreRegressionR4Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="hub-r3-")
        self.base = Path(self._tmp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.base)
        fake_home = self.base / "_home"
        fake_home.mkdir(exist_ok=True)
        env = {"HOME": str(fake_home), "USERPROFILE": str(fake_home),
               "SYNODX_REGISTRY_PATH": str(fake_home / "registry.json")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def test_b09_primary_config_unavailable_fails_closed(self):
        global_cfg = self.base / "b09-global.json"
        global_cfg.write_text(json.dumps({
            "schema": "user-global-config/1",
            "pool_concurrency_limits": {"P": 1},
        }), encoding="utf-8")
        entry_a = _project(self.base, "a", pools=("P",))
        entry_b = _project(self.base, "b", pools=("P",))
        root_a, root_b = Path(entry_a["target_root"]), Path(entry_b["target_root"])
        create_task_turn(root_b, prompt="waiting-for-primary")
        hub = UnifiedSchedulerHub(
            root_a, project_entries=[entry_a, entry_b],
            config_paths={"global_config_path": global_cfg})
        self.assertTrue(hub._acquire("a", "P"))
        with _unreadable_path(Path(entry_a["config_path"])):
            result = hub.tick_once()
            self.assertEqual(result["started"], [])
            self.assertEqual(result.get("config_error"), "primary_config_unavailable")
            self.assertIs(hub._acquire("b", "P"), False)

    def test_b10_observe_work_always_rejected(self):
        entry = _project(self.base, "observe-b10", mode="observe")
        root = Path(entry["target_root"])
        rows = load_turn_executors(root)
        self.assertEqual((rows[0]["declared_readonly"], rows[0]["modes"]), (True, ["ask", "work"]))
        bridge = MobileTaskBridge(root, project_mode="observe")
        with self.assertRaises(TaskTurnError) as caught:
            bridge._choose_attempt({"turn_id": "t", "mode": "work"}, "work")
        self.assertEqual((caught.exception.code, caught.exception.status_code),
                         ("project_observe_only", 403))

    def test_m01_primary_prefers_explicit_config_over_registry(self):
        entry = _project(self.base, "primary-m01", pools=("pool-a", "pool-b"))
        root = Path(entry["target_root"])
        explicit = root / "coordination" / "explicit.json"
        registry = root / "coordination" / "registry.json"
        _write_config(explicit, scheduler_routing={"allow_auto_failover": False})
        _write_config(registry, scheduler_routing={"allow_auto_failover": True})
        registered = {**entry, "config_path": str(registry)}
        hub = UnifiedSchedulerHub(root, project_entries=[registered],
                                  config_paths={"project_config_path": str(explicit)})
        self.assertIs(hub._effective()["scheduler_routing"]["allow_auto_failover"], False)
        bridge = hub._projects[entry["project_id"]].bridge
        self.assertEqual(bridge._config_paths["project_config_path"], str(explicit))
        self.assertIs(bridge._auto_failover(), False)

    def test_m01_registry_config_path_matches_primary_effective(self):
        entry = _project(self.base, "primary-registry-m01")
        root = Path(entry["target_root"])
        registry_cfg = root / "coordination" / "registry-m01.json"
        _write_config(Path(entry["config_path"]), scheduler_routing={"allow_auto_failover": True})
        _write_config(registry_cfg, scheduler_routing={"allow_auto_failover": False})
        registered = {**entry, "config_path": str(registry_cfg)}
        hub = UnifiedSchedulerHub(root, project_entries=[registered])
        effective = hub._effective()
        self.assertEqual(effective["scheduler_routing"]["allow_auto_failover"], False)
        self.assertEqual(effective, hub._effective(entry["project_id"]))
        self.assertEqual(hub._projects[entry["project_id"]].bridge._config_paths["project_config_path"],
                         str(registry_cfg))

    def test_m10_live_effective_mode_is_single_authority(self):
        entry = _project(self.base, "m10-live", mode="observe", pools=("pool-a",))
        root, cfg_path = Path(entry["target_root"]), Path(entry["config_path"])
        hub = UnifiedSchedulerHub(root, project_entries=[entry])
        project = hub._projects[entry["project_id"]]
        with self.assertRaises(TaskTurnError) as caught:
            project.bridge._choose_attempt({"turn_id": "t", "mode": "work"}, "work")
        self.assertEqual(caught.exception.code, "project_observe_only")
        _write_config(cfg_path, mode="active")
        self.assertEqual(hub._project_row(project)["execution_mode"], "active")
        chosen = project.bridge._choose_attempt({"turn_id": "t", "mode": "work"}, "work")
        self.assertEqual(chosen["pool"], "pool-a")
        config = {"global_config_path": None, "project_config_path": cfg_path}
        handler = SimpleNamespace(path="", _resolve_target=lambda selector: (root, entry, config, {}))
        body = {"project_id": entry["project_id"], "prompt": "m10", "mode": "work",
                "idempotency_key": "m10-key", "expected_revision": "a" * 40}
        with mock.patch.object(dashboard_scheduler_routes, "live_revision", return_value="a" * 40):
            plan = dashboard_scheduler_routes._dispatch_plan(
                handler, {"role": "owner", "actor_id": "owner"}, body)
        self.assertEqual((plan["mode"], plan["authz"]["require_readonly"]), ("work", False))
        self.assertEqual(plan["requested_pool_input"], "__follow_default__")

    def test_m02_custom_config_unavailable_fails_closed(self):
        entry = _project(self.base, "m02")
        root = Path(entry["target_root"])
        custom = root / "coordination" / "custom.json"
        _write_config(custom, scheduler_routing={"allow_auto_failover": True})
        bridge = MobileTaskBridge(root, project_config_path=custom)
        with _unreadable_path(custom):
            with self.assertRaises(TaskTurnError) as caught:
                bridge._choose_attempt({"turn_id": "t", "mode": "ask"}, "ask")
        self.assertEqual((caught.exception.code, caught.exception.status_code),
                         ("config_unavailable", 500))

    def test_m07_runtime_auto_failover_disabled_never_tries_backup_pool(self):
        entry = _project(self.base, "m07", pools=("pool-a", "pool-b"))
        root = Path(entry["target_root"])
        turn = create_task_turn(root, prompt="m07", extra_fields={
            "attempted_pools": [{"pool": "pool-a", "model": "m-pool-a",
                                 "error_code": "executor_timeout", "failed_at": 1.0}],
            "error_code": "pool_capacity_waiting"})
        cfg_path = Path(entry["config_path"])
        config = json.loads(cfg_path.read_text(encoding="utf-8"))
        config["scheduler_routing"] = {"allow_auto_failover": False}
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        calls = []

        def fake(spec, prompt, root_dir, **kwargs):
            calls.append(spec["pool"])
            return _outcome()

        bridge = MobileTaskBridge(root, executor_fn=fake)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(calls, [])
        saved = get_task_turn(root, turn["turn_id"])
        self.assertEqual((saved["status"], saved["error_code"]),
                         ("failed", "auto_failover_disabled"))


if __name__ == "__main__":
    unittest.main()
