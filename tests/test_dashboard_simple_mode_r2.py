"""S5 安全告警回归：同键非 completed 不清除、全量扫描与 completed 撤销。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.dashboard.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, update_task_turn


def _finish(root, prompt, session_id, status, error_code, created_at, *, mode="ask", approval_required=False):
    turn = create_task_turn(root, prompt=prompt, mode=mode, now_ts=created_at,
                            extra_fields={"session_id": session_id, "approval_required": approval_required})
    update_task_turn(root, turn["turn_id"],
                     {"status": status, "error_code": error_code}, now_ts=created_at + 0.5)


class SchedulerSafetyPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.global_path = self.root / "global.json"
        self.project_path = self.root / "project.json"

    def tearDown(self):
        self.temp.cleanup()

    def _alerts(self):
        snapshot = build_dashboard_snapshot(
            self.root, global_config_path=self.global_path, project_config_path=self.project_path)
        return {alert["alert_id"] for alert in snapshot["simple_mode_view"]["safety_alerts"]}

    def test_drift_alert_survives_later_denied_or_failed_same_key(self):
        _finish(self.root, "bad", "s1", "failed", "approval_binding_drifted", 1.0)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())
        _finish(self.root, "bad", "s1", "failed", "approval_denied", 2.0)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())
        _finish(self.root, "bad", "s1", "failed", "executor_selection_failed", 3.0)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())
        _finish(self.root, "bad", "s1", "failed", None, 4.0)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())

    def test_drift_alert_survives_more_than_100_newer_terminal_turns(self):
        _finish(self.root, "old", "s-old", "failed", "approval_binding_drifted", 1.0)
        for index in range(105):
            _finish(self.root, "new-%s" % index, "s-new-%s" % index,
                    "completed", None, 10.0 + index)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())

    def test_same_key_completed_clears_drift_alert(self):
        _finish(self.root, "bad", "s1", "failed", "approval_binding_drifted", 1.0)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())
        _finish(self.root, "bad", "s1", "completed", None, 2.0)
        self.assertNotIn("scheduler_approval_binding_drifted", self._alerts())

    def test_ask_success_never_clears_work_approval_drift_alert(self):
        _finish(self.root, "drift", "s-work", "failed", "approval_binding_drifted", 1.0,
                mode="work", approval_required=True)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())
        _finish(self.root, "drift", "s-work", "completed", None, 2.0,
                mode="ask", approval_required=False)
        self.assertIn("scheduler_approval_binding_drifted", self._alerts())
        _finish(self.root, "drift", "s-work", "completed", None, 3.0,
                mode="work", approval_required=True)
        self.assertNotIn("scheduler_approval_binding_drifted", self._alerts())


if __name__ == "__main__":
    unittest.main()
