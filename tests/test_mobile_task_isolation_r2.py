"""S5 impl-r4 B04 回归：重启后持久隔离与损坏扫描不抹除共享池占用。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from synodx.orchestration.mobile import mobile_task_turn_isolation as iso
from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub


def _project(base: Path, name: str) -> dict:
    root = base / name
    config = root / "coordination" / "project-config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": "project-coop-config/1", "mode": "active",
               "enforce_pool_gates": False, "default_pool_enabled": True,
               "pool_concurrency_limits": {"P": 1}}
    config.write_text(json.dumps(payload), encoding="utf-8")
    return {"project_id": name, "target_root": str(root)}


class RestartIsolationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="iso-r2-")
        base = Path(self._tmp.name)
        self.entries = [_project(base, "project-a"), _project(base, "project-b")]
        self.root_a = Path(self.entries[0]["target_root"])
        self.turns_a = resolve_turn_store_dir(self.root_a, None)
        iso.record_worktree_isolation(
            self.turns_a, project_id="project-a", worktree_path=str(self.root_a),
            turn_id="trn-a", attempt_id="att-a", pool_id="P", reason="orphan")
        self.first_hub = UnifiedSchedulerHub(self.root_a, project_entries=self.entries)

    def tearDown(self):
        self._tmp.cleanup()

    def _state(self) -> dict:
        path = iso.isolation_state_path(self.turns_a)
        return json.loads(path.read_text(encoding="utf-8"))

    def test_restart_corrupt_scan_keeps_persisted_isolation_pool_occupancy(self):
        restarted = UnifiedSchedulerHub(self.root_a, project_entries=self.entries)
        self.assertEqual(restarted._held, {})
        self.assertEqual(restarted._scan()["total"], {"P": 1})
        self.assertIs(restarted._acquire("project-b", "P"), False)
        (self.turns_a / "corrupt.json").write_text("{bad", encoding="utf-8")
        restarted.start()
        try:
            self.assertIn("project-a", restarted._scan()["blocked"])
            self.assertEqual(self._state()["active"]["pool_id"], "P")
            self.assertIs(restarted._acquire("project-b", "P"), False)
        finally:
            restarted.stop()
        third = UnifiedSchedulerHub(self.root_a, project_entries=self.entries)
        self.assertEqual(third._held, {})
        third.start()
        try:
            self.assertEqual(self._state()["active"]["pool_id"], "P")
            self.assertIs(third._acquire("project-b", "P"), False)
        finally:
            third.stop()


if __name__ == "__main__":
    unittest.main()
