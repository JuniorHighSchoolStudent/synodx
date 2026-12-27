"""Simple-mode configuration, read-only projection, and dashboard markup."""

import copy, inspect, json, tempfile, unittest
from collections import Counter
from pathlib import Path

from synodx.interfaces.dashboard import dashboard_simple_mode
from synodx.interfaces.dashboard.dashboard_simple_mode import HIDDEN_GOVERNANCE_PANELS, NON_HIDEABLE_ALERT_TYPES, SIMPLE_MODE_SCHEMA, build_simple_mode_projection, format_observed_model_label, normalize_ui_mode
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.policy.config.layered_config_manager import LayeredConfigError, apply_config_patch, load_effective_config
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, update_task_turn

ALERT_KEYS = {"alert_id", "alert_type", "severity", "title", "detail", "hideable", "observed_model_label"}


def _full_snapshot(mode="simple"):
    return {"project_id": "demo",
            "config_view": {"effective": {"ui_mode": mode}, "project_sha256": "sha", "effective_digest": "digest"},
            "pools": [{"backend_pool_id": "pool-open", "allowed": True, "gate_status": "open"},
                      {"backend_pool_id": "pool-closed", "allowed": False, "gate_status": "closed", "reason": "gate closed"}],
            "mobile_sync": {"open_help_count": 2},
            "dev_execution_telemetry": {
                "active_processes": [{"run_id": "run-1", "observed_model_id": "model-live", "elapsed_sec": 12.5},
                    {"run_id": "run-2", "configured_model_id": "model-cfg"}],
            "recent_failures": [{"run_id": "run-3", "status": "failed", "observed_model_id": "model-live"}],
            "failover_reports": [{"id": "fo-1", "failover_from": "seat-a", "observed_model_id": "model-live"}]},
        "open_blockers": [{"id": "B-1", "title": "blocked item"}],
        "swimlane_topology": {"nodes": [
            {"id": "stage-fail", "title": "失败阶段", "status": "failed"},
            {"id": "stage-done", "title": "完成阶段", "status": "done"},
            {"id": "stage-run", "title": "运行阶段", "status": "running"}]},
        "roadmap_projection": [{"id": "R-1", "title": "已完成路线图项", "status": "merged"}],
    }


class UiModeConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "proj"
        self.root.mkdir()
        self.global_path = Path(self.temp.name) / "global.json"
        self.project_path = Path(self.temp.name) / "project.json"

    def tearDown(self):
        self.temp.cleanup()

    def _load(self):
        return load_effective_config(self.root, global_config_path=self.global_path, project_config_path=self.project_path)

    def test_defaults_to_expert(self):
        self.assertEqual(self._load()["effective"]["ui_mode"], "expert")

    def test_simple_mode_persists_and_validates(self):
        view = self._load()
        result = apply_config_patch(self.root, {"ui_mode": "simple"}, global_config_path=self.global_path, project_config_path=self.project_path, expected_sha256=view["project_sha256"])
        self.assertEqual(result["effective_config"]["effective"]["ui_mode"], "simple")
        self.assertEqual(self._load()["effective"]["ui_mode"], "simple")
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["ui_mode"], "simple")

    def test_new_project_first_persist_with_none_sha(self):
        self.assertIsNone(self._load()["project_sha256"])
        result = apply_config_patch(self.root, {"ui_mode": "simple"}, global_config_path=self.global_path, project_config_path=self.project_path, expected_sha256=None)
        self.assertEqual(result["effective_config"]["effective"]["ui_mode"], "simple")
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["ui_mode"], "simple")
        self.assertEqual(self._load()["effective"]["ui_mode"], "simple")

    def test_invalid_mode_is_rejected(self):
        with self.assertRaises(LayeredConfigError) as caught:
            apply_config_patch(self.root, {"ui_mode": "bogus"}, global_config_path=self.global_path, project_config_path=self.project_path, require_cas=False)
        self.assertEqual(caught.exception.code, "ui_mode_invalid")

    def test_normalize_rejects_unknown(self):
        self.assertEqual(normalize_ui_mode(" simple "), "simple")
        for bad in ("", "SIMPLE", "simple mode", "expert!", None, 1, True):
            with self.assertRaises(ValueError):
                normalize_ui_mode(bad)


class SafetyAlertTests(unittest.TestCase):
    def setUp(self):
        self.view = build_simple_mode_projection(_full_snapshot(), permission_requests=[{"id": "ask-1", "title": "确认写入"}])

    def test_all_four_types_present_and_non_hideable(self):
        types = {alert["alert_type"] for alert in self.view["safety_alerts"]}
        self.assertEqual(types, set(NON_HIDEABLE_ALERT_TYPES))
        for alert in self.view["safety_alerts"]:
            self.assertEqual(set(alert), ALERT_KEYS)
            self.assertIs(alert["hideable"], False)
        self.assertIs(self.view["non_hideable_enforced"], True)
        self.assertEqual(self.view["non_hideable_alert_types"],
                         list(NON_HIDEABLE_ALERT_TYPES))

    def test_counts_and_needs_me(self):
        counts = self.view["safety_alert_counts"]
        self.assertEqual(counts["permission_request"], 2)
        self.assertEqual(counts["execution_failure"], 3)
        self.assertEqual(counts["pool_blocked"], 1)
        self.assertEqual(counts["executor_failover"], 1)
        self.assertEqual(len(self.view["needs_me"]), 6)
        self.assertNotIn("executor_failover", {item["alert_type"] for item in self.view["needs_me"]})

    def test_columns(self):
        self.assertEqual([row["id"] for row in self.view["in_progress"]], ["run-1", "run-2"])
        self.assertEqual(self.view["in_progress"][0]["observed_model_label"], "model-live")
        self.assertEqual({row["title"] for row in self.view["recent_results"]}, {"完成阶段", "已完成路线图项"})
        self.assertLessEqual(len(self.view["recent_results"]), 10)


class ObservedModelLabelTests(unittest.TestCase):
    def test_observed_model_wins(self):
        self.assertEqual(format_observed_model_label({"observed_model_id": "m-live"}), "m-live")

    def test_unknown_falls_back_to_configured(self):
        label = format_observed_model_label({"observed_model_id": "unknown", "configured_model_id": "m-cfg"})
        self.assertEqual(label, "observed_model: unknown (configured: m-cfg)")
        self.assertEqual(format_observed_model_label({"model_id": "m-cfg"}),
                         "observed_model: unknown (configured: m-cfg)")
        self.assertEqual(format_observed_model_label({}), "observed_model: unknown")

    def test_failover_alert_carries_label(self):
        view = build_simple_mode_projection(_full_snapshot())
        failover = [a for a in view["safety_alerts"] if a["alert_type"] == "executor_failover"]
        self.assertEqual(failover[0]["observed_model_label"], "model-live")


class ModeProjectionTests(unittest.TestCase):
    def test_simple_hides_governance_and_expert_keeps_it(self):
        simple = build_simple_mode_projection(_full_snapshot("simple"))
        expert = build_simple_mode_projection(_full_snapshot("expert"))
        self.assertEqual(simple["schema"], SIMPLE_MODE_SCHEMA)
        self.assertIs(simple["governance_jargon_hidden"], True)
        self.assertEqual(simple["hidden_governance_panels"], list(HIDDEN_GOVERNANCE_PANELS))
        self.assertIs(expert["governance_jargon_hidden"], False)
        self.assertEqual(expert["hidden_governance_panels"], [])
        self.assertEqual([a["alert_type"] for a in expert["safety_alerts"]],
                         [a["alert_type"] for a in simple["safety_alerts"]])

    def test_explicit_mode_overrides_snapshot(self):
        view = build_simple_mode_projection(_full_snapshot("expert"), ui_mode="simple")
        self.assertEqual(view["ui_mode"], "simple")
        with self.assertRaises(ValueError):
            build_simple_mode_projection(_full_snapshot(), ui_mode="bogus")

    def test_projection_is_read_only(self):
        snapshot = _full_snapshot()
        before = copy.deepcopy(snapshot)
        build_simple_mode_projection(snapshot, permission_requests=[{"id": "x"}])
        self.assertEqual(snapshot, before)

    def test_simple_text_avoids_deep_jargon(self):
        view = build_simple_mode_projection(_full_snapshot())
        blob = json.dumps(view, ensure_ascii=False)
        for word in ("WAL", "Epoch", "SHA256", "sha256"):
            self.assertNotIn(word, blob)


class DashboardMarkupTests(unittest.TestCase):

    def test_snapshot_contains_simple_mode_view(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name) / "proj"
            root.mkdir()
            snapshot = build_dashboard_snapshot(root, global_config_path=Path(name) / "g.json", project_config_path=Path(name) / "p.json")
            self.assertEqual(snapshot["simple_mode_view"]["schema"], SIMPLE_MODE_SCHEMA)
            self.assertEqual(snapshot["simple_mode_view"]["ui_mode"], "expert")
            self.assertIn("snapshot_revision_digest", snapshot)


class AlertDedupTests(unittest.TestCase):
    def test_duplicate_alert_ids_stay_unique_and_visible(self):
        snapshot = {"open_blockers": [{"id": "B-1", "title": "same"}, {"id": "B-1", "title": "same"}]}
        alerts = build_simple_mode_projection(snapshot)["safety_alerts"]
        self.assertEqual(len(alerts), 2)
        ids = [alert["alert_id"] for alert in alerts]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(ids[1], "execution_failure:B-1#2")
        for alert in alerts:
            self.assertIs(alert["hideable"], False)

    def test_hash_suffix_input_never_collides(self):
        snapshot = {"open_blockers": [{"id": "x"}, {"id": "x"}, {"id": "x#2"}]}
        alerts = build_simple_mode_projection(snapshot)["safety_alerts"]
        self.assertEqual(len(alerts), 3)
        self.assertEqual(len({alert["alert_id"] for alert in alerts}), 3)
        for alert in alerts:
            self.assertIs(alert["hideable"], False)


def _html_tags(html):
    return [chunk[:chunk.find(">")] for chunk in html.split("<")[1:] if chunk.find(">") > 0]








class SchedulerSafetyAlertTests(unittest.TestCase):
    def test_scheduler_safety_alerts_are_stable_and_disappear_when_resolved(self):
        safety = {"awaiting_approval": ["trn-1"], "worktree_isolated": True,
                  "blocked_errors": ["approval_binding_drifted", "executor_readonly_not_declared",
                                     "pool_disabled_by_gate"]}
        view = build_simple_mode_projection({"scheduler_safety": safety}, ui_mode="simple")
        alerts = {alert["alert_id"]: alert for alert in view["safety_alerts"]}
        self.assertEqual({key: alert["alert_type"] for key, alert in alerts.items()}, {
            "scheduler_awaiting_approval": "permission_request",
            "scheduler_worktree_isolated": "execution_failure",
            "scheduler_approval_binding_drifted": "execution_failure",
            "scheduler_executor_readonly_not_declared": "pool_blocked",
            "scheduler_pool_disabled_by_gate": "pool_blocked"})
        for alert in alerts.values():
            self.assertEqual(set(alert), ALERT_KEYS)
            self.assertIs(alert["hideable"], False)
        self.assertEqual(view["hidden_governance_panels"], list(HIDDEN_GOVERNANCE_PANELS))
        self.assertEqual(build_simple_mode_projection({"scheduler_safety": {"awaiting_approval": []}})
                         ["safety_alerts"], [])

    def test_scheduler_safety_alerts_clear_after_resolution(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            alerts = lambda: {a["alert_id"] for a in build_dashboard_snapshot(
                root, global_config_path=root / "g.json")["simple_mode_view"]["safety_alerts"]}
            def finish(prompt, session_id, status, error_code, now_ts):
                turn = create_task_turn(root, prompt=prompt, now_ts=now_ts,
                                        extra_fields={"session_id": session_id})
                update_task_turn(root, turn["turn_id"],
                                 {"status": status, "error_code": error_code}, now_ts=now_ts + 1)
            finish("bad", "s1", "failed", "approval_binding_drifted", 1)
            self.assertIn("scheduler_approval_binding_drifted", alerts())
            finish("ok", "s1", "completed", None, 3)
            self.assertIn("scheduler_approval_binding_drifted", alerts())
            finish("bad", "s1", "completed", None, 5)
            self.assertNotIn("scheduler_approval_binding_drifted", alerts())
            finish("ro", "s1", "failed", "executor_readonly_not_declared", 7)
            self.assertIn("scheduler_executor_readonly_not_declared", alerts())
            path = root / ".synodx" / "turn-executors.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            good = {"pool": "pool-a", "argv_template": ["x"], "skip_which_check": True,
                    "declared_readonly": True}
            mixed = [good, {**good, "pool": "pool-b", "declared_readonly": False}]
            path.write_text(json.dumps(mixed), encoding="utf-8")
            self.assertIn("scheduler_executor_readonly_not_declared", alerts())
            path.write_text(json.dumps([good]), encoding="utf-8")
            self.assertNotIn("scheduler_executor_readonly_not_declared", alerts())


if __name__ == "__main__":
    unittest.main()
