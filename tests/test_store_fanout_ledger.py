"""扇出账本存储层：损坏 fail-closed、锁失败 fail-closed、摘要与分层归属。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.mobile import mobile_task_turn_store
from synodx.storage.ledgers import store_fanout_ledger
from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports, classify_module_name
from synodx.orchestration.scheduler.project_fanout_coordinator import build_fanout_proposal
from synodx.orchestration.scheduler.project_fanout_service import FANOUT_LEDGER_SCHEMA, FanoutLedgerCorruptError, FanoutLedgerLockError, submit_fanout_to_scheduler_queue
from synodx.storage.ledgers.store_fanout_ledger import compute_proposal_digest


def _item(root: Path, **overrides: object) -> dict:
    item = {
        "project_root": str(root),
        "prompt": "实现分配切片",
        "mode": "ask",
        "assistant_role": {
            "role_id": "executor",
            "summary": "实现跨项目切片",
            "allowed_modes": ["ask", "work"],
        },
    }
    item.update(overrides)
    return item


def _proposal(root: Path) -> dict:
    return build_fanout_proposal(
        fanout_id="fan-1",
        revision="rev-7",
        summary_owner="coordinator",
        items=[_item(root), _item(root, prompt="实现第二切片")],
        now_ts=1000.0,
    )


class LedgerCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.alpha = self.base / "alpha"
        self.alpha.mkdir()
        self.ledger = self.base / "state" / "fanout-ledger.json"

    def _submit(self) -> dict:
        return submit_fanout_to_scheduler_queue(
            _proposal(self.alpha), ledger_path=self.ledger, now_ts=2000.0
        )

    def _turns(self) -> list[dict]:
        return mobile_task_turn_store.list_task_turns(self.alpha, limit=50)


class CorruptLedgerTests(LedgerCase):
    def test_corrupt_ledger_fails_closed_and_preserves_bytes(self) -> None:
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_bytes(b"{broken")
        with self.assertRaises(FanoutLedgerCorruptError) as caught:
            self._submit()
        self.assertEqual(caught.exception.code, "fanout_ledger_corrupt")
        self.assertEqual(self.ledger.read_bytes(), b"{broken")
        self.assertEqual(self._turns(), [])

    def test_ledger_without_fanouts_dict_is_corrupt(self) -> None:
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text(
            json.dumps({"schema": FANOUT_LEDGER_SCHEMA}), encoding="utf-8"
        )
        with self.assertRaises(FanoutLedgerCorruptError):
            self._submit()
        self.assertEqual(self._turns(), [])


class LockFailClosedTests(LedgerCase):
    def test_acquire_failure_raises_without_turn_or_ledger_write(self) -> None:
        with mock.patch.object(
            store_fanout_ledger, "_acquire_file_lock",
            side_effect=OSError("lock unavailable"),
        ):
            with self.assertRaises(FanoutLedgerLockError) as caught:
                self._submit()
        self.assertEqual(caught.exception.code, "fanout_ledger_lock_failed")
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self._turns(), [])

    def test_open_failure_raises_without_turn_or_ledger_write(self) -> None:
        with mock.patch.object(
            store_fanout_ledger, "open", side_effect=OSError("denied"), create=True
        ):
            with self.assertRaises(FanoutLedgerLockError):
                self._submit()
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self._turns(), [])


class ProposalDigestTests(LedgerCase):
    def test_digest_ignores_created_at_and_binds_business_fields(self) -> None:
        base = _proposal(self.alpha)
        self.assertEqual(
            compute_proposal_digest(base),
            compute_proposal_digest(dict(base, created_at=99.0)),
        )
        for key, value in (
            ("fanout_id", "fan-10"), ("revision", "rev-2"), ("summary_owner", "other"),
        ):
            self.assertNotEqual(
                compute_proposal_digest(base),
                compute_proposal_digest(dict(base, **{key: value})),
            )
        tampered = dict(base, items=[dict(base["items"][0], prompt="篡改指令")])
        self.assertNotEqual(compute_proposal_digest(base), compute_proposal_digest(tampered))


class ArchitectureLayerTests(unittest.TestCase):
    def test_store_fanout_ledger_is_layer3_and_catalog_aligned(self) -> None:
        self.assertEqual(classify_module_name("store_fanout_ledger"),
                         "3_store_fencing_and_wal")
        result = audit_architecture_catalog_and_imports(
            Path(__file__).resolve().parent.parent
        )
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["unmapped_modules"], [])
        self.assertEqual(result["dependency_violations"], [])
        layer = next(row for row in result["layers"]
                     if row["layer_id"] == "3_store_fencing_and_wal")
        self.assertIn("synodx/storage/ledgers/store_fanout_ledger.py", layer["modules"])


if __name__ == "__main__":
    unittest.main()
