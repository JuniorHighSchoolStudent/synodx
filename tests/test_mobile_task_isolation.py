"""S5 单文件原子隔离状态：创建/解除、崩溃重放、跨实例、FIFO 与严格恢复防漏扫。"""
from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.mobile import mobile_task_turn_isolation as iso
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError, create_task_turn, iter_active_turns, list_task_turns, recover_interrupted_turns, resolve_turn_store_dir, update_task_turn
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub


def _record(turns: Path, **extra) -> dict:
    base = {"project_id": "p", "worktree_path": "wt", "turn_id": "t", "attempt_id": "a",
            "pool_id": "pool", "reason": "orphan"}
    base.update(extra)
    return iso.record_worktree_isolation(turns, **base)


def _clear(turns: Path, isolation: dict, key: str = "k1", reason: str = "cleared") -> dict:
    return iso.clear_worktree_isolation(
        turns, project_id=isolation["project_id"], isolation_id=isolation["isolation_id"],
        attempt_id=isolation["attempt_id"], expected_revision=isolation["isolation_revision"],
        idempotency_key=key, reason=reason, actor_id="owner")


def _unreadable(name: str):
    """仅让指定回合文件读取抛真实 ``OSError``（模拟不可读），其余路径委托原实现。"""
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name == name:
            raise OSError("unreadable turn record")
        return real(self, *args, **kwargs)

    return mock.patch.object(Path, "read_text", read_text)


_CORRUPT = {"oserror": lambda path: path.write_text("{}", encoding="utf-8"),
            "unicode": lambda path: path.write_bytes(b"\xff\xfe"),
            "json": lambda path: path.write_text("{bad", encoding="utf-8"),
            "nondict": lambda path: path.write_text("[1,2,3]", encoding="utf-8")}


class StateFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="iso-state-")
        self.turns = Path(self._tmp.name) / "turns"

    def tearDown(self):
        self._tmp.cleanup()

    def test_single_file_create_then_clear(self):
        active = _record(self.turns, now_ts=1)
        path = iso.isolation_state_path(self.turns)
        self.assertTrue(path.is_file())
        state = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((state["schema"], state["revision"]), ("worktree-isolation-state/1", 1))
        result = _clear(self.turns, active)
        self.assertEqual((result["ok"], result["idempotent_replay"], result["new_revision"]), (True, False, 2))
        state = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsNone(state["active"])
        self.assertEqual(state["revision"], 2)
        self.assertIn("k1", state["cleared_keys"])
        self.assertIsNone(iso.get_active_isolation(self.turns))

    def test_active_overwrite_bumps_revision_and_records_previous(self):
        first = _record(self.turns)
        second = _record(self.turns, turn_id="t2", attempt_id="a2")
        self.assertEqual(first["isolation_revision"], 1)
        self.assertEqual(second["isolation_revision"], 2)
        self.assertEqual(second["previous_isolation_id"], first["isolation_id"])

    def test_crash_before_rename_keeps_isolation_then_retry(self):
        active = _record(self.turns)
        with mock.patch.object(iso, "atomic_write_compact_json", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                _clear(self.turns, active)
        self.assertIsNotNone(iso.get_active_isolation(self.turns))
        retried = _clear(self.turns, active)
        self.assertEqual((retried["ok"], retried["idempotent_replay"]), (True, False))
        self.assertIsNone(iso.get_active_isolation(self.turns))
        replay = _clear(self.turns, active)
        self.assertEqual((replay["idempotent_replay"], replay["new_revision"]), (True, 2))

    def test_cross_isolation_replay_keeps_newer_active(self):
        first = _record(self.turns)
        _clear(self.turns, first, key="k1")
        second = _record(self.turns)
        self.assertEqual(second["isolation_revision"], 2)
        replay = _clear(self.turns, first, key="k1")
        self.assertEqual((replay["idempotent_replay"], replay["cleared_isolation_id"]),
                         (True, first["isolation_id"]))
        self.assertEqual(iso.get_active_isolation(self.turns)["isolation_id"], second["isolation_id"])
        with self.assertRaises(iso.IsolationError) as conflict:
            _clear(self.turns, first, key="k2")
        self.assertEqual(conflict.exception.code, "isolation_revision_conflict")
        self.assertEqual(conflict.exception.status_code, 409)

    def test_cleared_keys_fifo_is_bounded(self):
        cleared = {f"k{i}": {"isolation_id": f"iso-{i}", "attempt_id": "a", "expected_revision": i,
                             "new_revision": i + 1, "reason": "r", "actor_id": "owner"}
                   for i in range(iso.CLEARED_KEYS_CAP)}
        active = {"isolation_id": "iso-live", "isolation_revision": 300, "project_id": "p",
                  "worktree_path": "wt", "turn_id": "t", "attempt_id": "a", "pool_id": "pool",
                  "unknown_pool_occupancy": False, "reason": "orphan", "created_at": 1}
        iso.atomic_write_compact_json(iso.isolation_state_path(self.turns), {
            "schema": iso.ISOLATION_SCHEMA, "revision": 300, "active": active, "cleared_keys": cleared})
        _clear(self.turns, active, key="knew")
        saved = json.loads(iso.isolation_state_path(self.turns).read_text(encoding="utf-8"))
        self.assertEqual(len(saved["cleared_keys"]), iso.CLEARED_KEYS_CAP)
        self.assertNotIn("k0", saved["cleared_keys"])
        self.assertIn("knew", saved["cleared_keys"])

    def test_clear_requires_reason_and_key(self):
        active = _record(self.turns)
        args = {"project_id": "p", "isolation_id": active["isolation_id"], "attempt_id": "a",
                "expected_revision": 1, "actor_id": "owner"}
        with self.assertRaises(iso.IsolationError) as no_reason:
            iso.clear_worktree_isolation(self.turns, idempotency_key="k", reason="  ", **args)
        self.assertEqual(no_reason.exception.code, "reason_required")
        with self.assertRaises(iso.IsolationError) as no_key:
            iso.clear_worktree_isolation(self.turns, idempotency_key="", reason="ok", **args)
        self.assertEqual(no_key.exception.code, "idempotency_key_required")

    def test_corrupt_scan_preserves_held_shared_pool_slot(self):
        root_a, root_b = Path(self._tmp.name) / "held-a", Path(self._tmp.name) / "held-b"
        global_cfg = Path(self._tmp.name) / "global-config.json"
        global_cfg.write_text(
            json.dumps({"schema": "user-global-config/1", "pool_concurrency_limits": {"pool-p": 1}}),
            encoding="utf-8")
        entries = [{"project_id": n, "target_root": str(r)} for n, r in (("held-a", root_a), ("held-b", root_b))]
        hub = UnifiedSchedulerHub(
            root_a, project_entries=entries,
            config_paths={"global_config_path": global_cfg})
        self.assertTrue(hub._acquire("held-a", "pool-p"))
        turns = resolve_turn_store_dir(root_a, None)
        turns.mkdir(parents=True, exist_ok=True)
        (turns / "corrupt.json").write_text("{bad", encoding="utf-8")
        self.assertFalse(hub._acquire("held-b", "pool-p"))


class StrictRecoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="iso-recover-")
        self.root, self.state = Path(self._tmp.name), Path(self._tmp.name) / "state"
        self.turns = resolve_turn_store_dir(self.root, self.state)
        self.turns.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _workspace(self, kind: str, label: str):
        """每类损坏与每个阶段各自独立子目录；返回 (根, 状态目录, 回合目录, 读取补丁)。"""
        base, state = self.root / label, self.root / label / "state"
        turns = resolve_turn_store_dir(base, state)
        turns.mkdir(parents=True, exist_ok=True)
        path = turns / f"corrupt-{kind}.json"
        _CORRUPT[kind](path)
        patch = _unreadable(path.name) if kind == "oserror" else contextlib.nullcontext()
        return base, state, turns, patch

    def _assert_isolated(self, turns: Path, active: dict, project_id: str) -> None:
        self.assertTrue(iso.isolation_state_path(turns).is_file())
        self.assertEqual((active["project_id"], active["unknown_pool_occupancy"]), (project_id, True))
        self.assertEqual(active["reason"], "recovery_scan_corrupt_or_unreadable")
        self.assertIsNone(active["pool_id"])

    def test_startup_recovery_isolates_every_corrupt_kind(self):
        for kind in _CORRUPT:
            with self.subTest(kind=kind):
                project_id = "rec-" + kind
                root, state, turns, patch = self._workspace(kind, "recovery-" + kind)
                with patch:
                    recover_interrupted_turns(
                        root, state_dir=state, strict_corrupt=True, now_ts=5,
                        on_orphan=lambda d, turn, **kw: iso.isolate_orphan_turn(
                            d, turn, project_id=project_id, **kw))
                active = iso.get_active_isolation(turns)
                self._assert_isolated(turns, active, project_id)
                cleared = _clear(turns, active, key="k-" + kind)
                self.assertEqual((cleared["ok"], cleared["idempotent_replay"]), (True, False))
                self.assertIsNone(iso.get_active_isolation(turns))

    def test_runtime_tick_isolates_every_corrupt_kind(self):
        for kind in _CORRUPT:
            with self.subTest(kind=kind):
                project_id = "hub-" + kind
                root, state, turns, patch = self._workspace(kind, "runtime-" + kind)
                hub = UnifiedSchedulerHub(
                    root, state_dir=state, executor_fn=lambda *args, **kwargs: {"ok": True},
                    project_entries=[{"project_id": project_id, "target_root": str(root)}])
                with patch:
                    hub.tick_once()
                active = iso.get_active_isolation(turns)
                self._assert_isolated(turns, active, project_id)
                cleared = hub.clear_isolation(
                    root, isolation_id=active["isolation_id"], attempt_id=active["attempt_id"],
                    expected_revision=active["isolation_revision"], actor_id="owner",
                    idempotency_key="k-" + kind, reason="owner verified")
                self.assertEqual(cleared["ok"], True)
                self.assertIsNone(iso.get_active_isolation(turns))

    def test_running_orphan_isolated_before_failed(self):
        turn = create_task_turn(self.root, prompt="orphan", state_dir=self.state)
        update_task_turn(self.root, turn["turn_id"], {"status": "running"}, state_dir=self.state)
        recovered = recover_interrupted_turns(self.root, state_dir=self.state,
                                              on_orphan=iso.isolate_orphan_turn,
                                              strict_corrupt=True, now_ts=6)
        self.assertEqual([(row["status"], row["error_code"]) for row in recovered],
                         [("failed", "interrupted_on_restart")])
        active = iso.get_active_isolation(self.turns)
        self.assertEqual(active["reason"], "orphan_running_unproven_stop")
        self.assertEqual(active["turn_id"], turn["turn_id"])

    def test_strict_without_callback_raises_and_non_strict_skips(self):
        (self.turns / "bad-json.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(TaskTurnError) as caught:
            recover_interrupted_turns(self.root, state_dir=self.state, strict_corrupt=True)
        self.assertEqual(caught.exception.code, "turn_record_corrupt")
        self.assertEqual(recover_interrupted_turns(self.root, state_dir=self.state), [])
        self.assertFalse(iso.isolation_state_path(self.turns).exists())

    def test_isolation_dir_invisible_to_turn_scans(self):
        turn = create_task_turn(self.root, prompt="visible", state_dir=self.state)
        _record(self.turns)
        iso.record_worktree_isolation(self.turns, project_id="p", worktree_path="wt", turn_id="iso",
                                      attempt_id="a", pool_id="pool", reason="orphan")
        ids = [row["turn_id"] for row in list_task_turns(self.root, state_dir=self.state)]
        self.assertEqual(ids, [turn["turn_id"]])
        self.assertEqual([row["turn_id"] for row in iter_active_turns(self.root, state_dir=self.state)],
                         [turn["turn_id"]])
        self.assertEqual(recover_interrupted_turns(self.root, state_dir=self.state), [])


if __name__ == "__main__":
    unittest.main()
