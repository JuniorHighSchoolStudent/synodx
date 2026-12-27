"""Unit tests for project model cooldown storage and avoidance helpers (PROD-F02)."""
import json
import tempfile
import unittest
from pathlib import Path

from synodx.store_project_capability_matrix import (
    COOLDOWN_REASONS,
    DEFAULT_TIMEOUT_COOLDOWN_SEC,
    FAILURE_THRESHOLD_FOR_COOLDOWN,
    MAX_COOLDOWN_SEC,
    PROJECT_CAPABILITY_MATRIX_SCHEMA,
    ProjectCapabilityMatrixError,
    clear_project_model_cooldown,
    encode_model_key,
    load_project_active_cooldowns,
    load_project_capability_matrix,
    record_project_model_cooldown,
    save_synced_project_matrix,
)


class ModelCooldownTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project = self.root / "proj"
        (self.project / ".git").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _legacy_document(self):
        return {
            "schema": PROJECT_CAPABILITY_MATRIX_SCHEMA,
            "project_id": "proj",
            "config_digest": "d1",
            "pools": {"p1": {"usage_weight": 1.0, "dispatches": {"exec": 0, "audit": 0, "turn": 0, "total": 0}}},
            "models": {},
            "historical_dispatches": {},
            "historical_quotas": {},
            "historical_models": {},
            "recent_dispatches": [],
            "updated_at": 100,
        }

    def test_constants(self):
        self.assertEqual(COOLDOWN_REASONS, frozenset({"timeout", "hang", "consecutive_failures", "backend_refusal", "capacity_exhausted", "manual", "probe_failed"}))
        self.assertEqual(DEFAULT_TIMEOUT_COOLDOWN_SEC, 600)
        self.assertEqual(MAX_COOLDOWN_SEC, 3600)
        self.assertEqual(FAILURE_THRESHOLD_FOR_COOLDOWN, 2)

    def test_legacy_document_without_model_cooldowns_loads(self):
        path = self.project / ".git" / "synodx" / "project-capability-matrix.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self._legacy_document()), encoding="utf-8")
        doc = load_project_capability_matrix(self.project)
        self.assertEqual(doc["model_cooldowns"], {})
        self.assertEqual(doc["pools"]["p1"]["dispatches"]["total"], 0)
        active = load_project_active_cooldowns(self.project, now_ts=100)
        self.assertEqual(active, {})

    def test_progressive_timeout_backoff_and_cap(self):
        t0 = 1000
        r1 = record_project_model_cooldown(self.project, "p1", "m1", reason="timeout", now_ts=t0)
        self.assertTrue(r1["active"])
        self.assertEqual(r1["consecutive_failures"], 1)
        self.assertEqual(r1["cooldown_until"], t0 + 600)
        self.assertEqual(r1["remaining_sec"], 600)
        self.assertEqual(r1["cooldown_reason"], "timeout")
        r2 = record_project_model_cooldown(self.project, "p1", "m1", reason="timeout", now_ts=t0 + 10)
        self.assertEqual(r2["consecutive_failures"], 2)
        self.assertEqual(r2["cooldown_until"], t0 + 10 + 1200)
        r3 = record_project_model_cooldown(self.project, "p1", "m1", reason="hang", now_ts=t0 + 20)
        self.assertEqual(r3["cooldown_until"], t0 + 20 + 1800)
        r4 = record_project_model_cooldown(self.project, "p1", "m1", reason="backend_refusal", now_ts=t0 + 30)
        self.assertEqual(r4["cooldown_until"], t0 + 30 + 1800)
        self.assertEqual(r4["cooldown_reason"], "backend_refusal")

    def test_explicit_duration_and_clamp(self):
        t0 = 5000
        r = record_project_model_cooldown(self.project, "p1", "m2", reason="manual", duration_sec=120, now_ts=t0)
        self.assertEqual(r["cooldown_until"], t0 + 120)
        self.assertEqual(r["remaining_sec"], 120)
        r2 = record_project_model_cooldown(self.project, "p1", "m2", reason="manual", duration_sec=99999, now_ts=t0)
        self.assertEqual(r2["cooldown_until"], t0 + MAX_COOLDOWN_SEC)
        self.assertEqual(r2["remaining_sec"], MAX_COOLDOWN_SEC)

    def test_consecutive_failures_threshold(self):
        t0 = 2000
        r1 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0)
        self.assertFalse(r1["active"])
        self.assertEqual(r1["consecutive_failures"], 1)
        self.assertIsNone(r1["cooldown_until"])
        self.assertEqual(load_project_active_cooldowns(self.project, now_ts=t0), {})
        r2 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0 + 5)
        self.assertTrue(r2["active"])
        self.assertEqual(r2["cooldown_until"], t0 + 5 + 600)
        r3 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0 + 10)
        self.assertEqual(r3["cooldown_until"], t0 + 10 + 1200)
        r4 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0 + 15)
        self.assertEqual(r4["cooldown_until"], t0 + 15 + 1800)
        r5 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0 + 20)
        self.assertEqual(r5["cooldown_until"], t0 + 20 + 2400)
        r6 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0 + 25)
        self.assertEqual(r6["cooldown_until"], t0 + 25 + 3000)
        r7 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0 + 30)
        self.assertEqual(r7["cooldown_until"], t0 + 30 + 3600)
        r8 = record_project_model_cooldown(self.project, "p1", "m3", reason="consecutive_failures", now_ts=t0 + 35)
        self.assertEqual(r8["cooldown_until"], t0 + 35 + MAX_COOLDOWN_SEC)

    def test_cooldown_auto_expires_and_active_map(self):
        t0 = 3000
        rec = record_project_model_cooldown(self.project, "p1", "m4", reason="timeout", now_ts=t0)
        until = rec["cooldown_until"]
        active = load_project_active_cooldowns(self.project, now_ts=until - 1)
        self.assertIn(("p1", "m4"), active)
        self.assertEqual(active[("p1", "m4")]["remaining_sec"], 1)
        self.assertEqual(active[("p1", "m4")]["pool"], "p1")
        self.assertEqual(active[("p1", "m4")]["model_id"], "m4")
        self.assertEqual(load_project_active_cooldowns(self.project, now_ts=until), {})
        self.assertEqual(load_project_active_cooldowns(self.project, now_ts=until + 100), {})
        # provided document path
        doc = load_project_capability_matrix(self.project)
        active_doc = load_project_active_cooldowns(self.project, now_ts=t0 + 1, document=doc)
        self.assertIn(("p1", "m4"), active_doc)
        rec2 = record_project_model_cooldown(self.project, "p1", "m4", reason="timeout", now_ts=until + 100)
        self.assertTrue(rec2["active"])
        self.assertEqual(rec2["cooldown_until"], until + 100 + 1200)

    def test_clear_resets_streak_and_removes_active(self):
        t0 = 4000
        record_project_model_cooldown(self.project, "p1", "m5", reason="timeout", now_ts=t0)
        record_project_model_cooldown(self.project, "p1", "m5", reason="timeout", now_ts=t0 + 1)
        self.assertIn(("p1", "m5"), load_project_active_cooldowns(self.project, now_ts=t0 + 2))
        res = clear_project_model_cooldown(self.project, "p1", "m5", now_ts=t0 + 3)
        self.assertEqual(res, {"pool": "p1", "model_id": "m5", "cleared": True, "cleared_at": t0 + 3})
        self.assertEqual(load_project_active_cooldowns(self.project, now_ts=t0 + 4), {})
        doc = load_project_capability_matrix(self.project)
        self.assertNotIn(encode_model_key("p1", "m5"), doc["model_cooldowns"])
        again = clear_project_model_cooldown(self.project, "p1", "m5", now_ts=t0 + 5)
        self.assertFalse(again["cleared"])
        r = record_project_model_cooldown(self.project, "p1", "m5", reason="timeout", now_ts=t0 + 6)
        self.assertEqual(r["consecutive_failures"], 1)
        self.assertEqual(r["cooldown_until"], t0 + 6 + 600)

    def test_clear_missing_file_is_noop(self):
        res = clear_project_model_cooldown(self.project, "p1", "m6", now_ts=10)
        self.assertFalse(res["cleared"])
        path = self.project / ".git" / "synodx" / "project-capability-matrix.json"
        self.assertFalse(path.exists())

    def test_save_synced_preserves_cooldowns(self):
        t0 = 6000
        record_project_model_cooldown(self.project, "p1", "m7", reason="timeout", now_ts=t0)
        record_project_model_cooldown(self.project, "p2", "m8", reason="manual", duration_sec=300, now_ts=t0)
        before = load_project_capability_matrix(self.project)["model_cooldowns"]
        self.assertEqual(len(before), 2)
        save_synced_project_matrix(
            self.project,
            project_id="proj",
            config_digest="d2",
            pools={"p1": {"usage_weight": 1.0, "dispatches": {"exec": 1, "audit": 0, "turn": 0, "total": 1}}},
            models={},
            now_ts=t0 + 10,
        )
        after = load_project_capability_matrix(self.project)["model_cooldowns"]
        self.assertEqual(after, before)
        self.assertIn(("p1", "m7"), load_project_active_cooldowns(self.project, now_ts=t0 + 11))

    def test_invalid_reason_fails_closed(self):
        with self.assertRaises(ProjectCapabilityMatrixError) as cm:
            record_project_model_cooldown(self.project, "p1", "m1", reason="bogus", now_ts=100)
        self.assertEqual(cm.exception.code, "invalid_cooldown_reason")
        self.assertEqual(cm.exception.status_code, 400)
        with self.assertRaises(ProjectCapabilityMatrixError):
            record_project_model_cooldown(self.project, "p1", "m1", reason=None, now_ts=100)
        path = self.project / ".git" / "synodx" / "project-capability-matrix.json"
        self.assertFalse(path.exists())

    def test_invalid_duration_fails_closed(self):
        for bad in (0, -1, True, False, 1.5, "100"):
            with self.assertRaises(ProjectCapabilityMatrixError) as cm:
                record_project_model_cooldown(self.project, "p1", "m1", reason="manual", duration_sec=bad, now_ts=100)
            self.assertEqual(cm.exception.code, "invalid_cooldown_duration")
            self.assertEqual(cm.exception.status_code, 400)
        path = self.project / ".git" / "synodx" / "project-capability-matrix.json"
        self.assertFalse(path.exists())

    def test_invalid_identity_fails_closed(self):
        with self.assertRaises(ProjectCapabilityMatrixError):
            record_project_model_cooldown(self.project, "", "m1", now_ts=100)
        with self.assertRaises(ProjectCapabilityMatrixError):
            record_project_model_cooldown(self.project, "p1", "  ", now_ts=100)

    def test_corrupt_cooldowns_rejected(self):
        path = self.project / ".git" / "synodx" / "project-capability-matrix.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        base = self._legacy_document()
        bad_rows = [
            {"bad-key": {"pool": "p1", "model_id": "m1", "consecutive_failures": 1}},
            {encode_model_key("p1", "m1"): {"pool": "p1", "model_id": "m1", "consecutive_failures": -1}},
            {encode_model_key("p1", "m1"): {"pool": "p1", "model_id": "m1", "consecutive_failures": 1, "cooldown_reason": "bogus"}},
            {encode_model_key("p1", "m1"): {"pool": "p1", "model_id": "m1", "consecutive_failures": 1, "cooldown_until": -5}},
        ]
        for rows in bad_rows:
            doc = dict(base, model_cooldowns=rows)
            path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaises(ProjectCapabilityMatrixError):
                load_project_capability_matrix(self.project)


if __name__ == "__main__":
    unittest.main()