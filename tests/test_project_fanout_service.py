"""扇出入队服务：幂等去重、并发竞态、冲突、建 turn 失败收敛与收件箱聚合。"""

from __future__ import annotations

import contextlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.scheduler import fanout_confirmation_store
from synodx.orchestration.mobile import mobile_task_turn_store
from synodx.orchestration.scheduler.fanout_confirmation_store import cancel_staged_fanout, confirm_and_submit_fanout, stage_fanout_proposal
from synodx.orchestration.scheduler.project_fanout_coordinator import FanoutCoordinatorError, build_fanout_proposal
from synodx.orchestration.scheduler.project_fanout_service import FANOUT_LEDGER_SCHEMA, FanoutLedgerCorruptError, FanoutLedgerLockError, query_project_inbox, submit_fanout_to_scheduler_queue

from synodx.orchestration.projects.project_needs_me_inbox import INBOX_SCHEMA


def _role(**overrides: object) -> dict:
    profile = {"role_id": "executor", "summary": "实现跨项目切片",
               "allowed_modes": ["ask", "work"]}
    profile.update(overrides)
    return profile


def _item(root: Path, **overrides: object) -> dict:
    item = {
        "project_root": str(root),
        "prompt": "实现分配切片",
        "mode": "ask",
        "assistant_role": _role(),
    }
    item.update(overrides)
    return item


def _proposal(items: list[dict], **overrides: object) -> dict:
    params = {
        "fanout_id": "fan-1", "revision": "rev-7",
        "summary_owner": "coordinator", "items": items, "now_ts": 1000.0,
    }
    params.update(overrides)
    return build_fanout_proposal(**params)


class FanoutServiceCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.alpha = self.base / "alpha"
        self.beta = self.base / "beta"
        self.alpha.mkdir()
        self.beta.mkdir()
        self.ledger = self.base / "state" / "fanout-ledger.json"

    def _cross_project(self, **overrides: object) -> dict:
        return _proposal(
            [
                _item(self.alpha, preferred_pool="pool-a"),
                _item(self.beta, frozen_model_id="model-x", frozen_effort="high"),
            ],
            **overrides,
        )

    def _submit(self, proposal: dict, **overrides: object) -> dict:
        params = {"ledger_path": self.ledger, "now_ts": 2000.0}
        params.update(overrides)
        return submit_fanout_to_scheduler_queue(proposal, **params)

    def _turns(self, root: Path) -> list[dict]:
        return mobile_task_turn_store.list_task_turns(root, limit=50)


class SubmitTests(FanoutServiceCase):
    def test_first_submit_queues_turns_per_project_and_writes_ledger(self) -> None:
        result = self._submit(self._cross_project())
        self.assertFalse(result["idempotent_replay"])
        self.assertEqual(result["fanout_id"], "fan-1")
        self.assertEqual(result["revision"], "rev-7")
        self.assertEqual([row["item_id"] for row in result["turn_mappings"]],
                         ["fan-1:0", "fan-1:1"])
        self.assertEqual(result["summary"]["status"], "queued")
        for mapping in result["turn_mappings"]:
            self.assertTrue(mapping["turn_id"].startswith("trn-"))
        alpha_turn = self._turns(self.alpha)[0]
        self.assertEqual(alpha_turn["status"], "queued")
        self.assertEqual(alpha_turn["fanout_id"], "fan-1")
        self.assertEqual(alpha_turn["revision"], "rev-7")
        self.assertEqual(alpha_turn["assistant_role"], "executor")
        self.assertEqual(alpha_turn["frozen_pool"], "pool-a")
        self.assertEqual(alpha_turn["actor_id"], "coordinator")
        beta_turn = self._turns(self.beta)[0]
        self.assertEqual(beta_turn["frozen_model_id"], "model-x")
        self.assertEqual(beta_turn["frozen_effort"], "high")
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(ledger["schema"], FANOUT_LEDGER_SCHEMA)
        self.assertEqual(ledger["fanouts"]["fan-1"]["revision"], "rev-7")
        self.assertEqual(len(ledger["fanouts"]["fan-1"]["turn_mappings"]), 2)

    def test_repeat_submit_is_idempotent_and_never_duplicates_turns(self) -> None:
        first = self._submit(self._cross_project())
        second = self._submit(self._cross_project())
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual([row["turn_id"] for row in second["turn_mappings"]],
                         [row["turn_id"] for row in first["turn_mappings"]])
        self.assertEqual(second["summary"]["status"], "queued")
        self.assertEqual(len(self._turns(self.alpha)), 1)
        self.assertEqual(len(self._turns(self.beta)), 1)

    def test_same_fanout_id_with_new_revision_conflicts(self) -> None:
        self._submit(self._cross_project())
        with self.assertRaises(FanoutCoordinatorError) as caught:
            self._submit(self._cross_project(revision="rev-8"))
        self.assertEqual(caught.exception.code, "fanout_revision_conflict")
        self.assertEqual(len(self._turns(self.alpha)), 1)

    def test_same_fanout_id_same_revision_with_changed_prompt_conflicts(self) -> None:
        self._submit(self._cross_project())
        changed = _proposal([
            _item(self.alpha, preferred_pool="pool-a", prompt="被替换的指令"),
            _item(self.beta, frozen_model_id="model-x", frozen_effort="high"),
        ])
        with self.assertRaises(FanoutCoordinatorError) as caught:
            self._submit(changed)
        self.assertEqual(caught.exception.code, "fanout_payload_conflict")
        self.assertEqual(len(self._turns(self.alpha)), 1)
        self.assertEqual(len(self._turns(self.beta)), 1)

    def test_concurrent_same_fanout_id_submit_creates_single_turn_per_project(self) -> None:
        proposal = self._cross_project()
        barrier = threading.Barrier(2)
        results: list[dict] = []
        errors: list[BaseException] = []

        def worker() -> None:
            barrier.wait(timeout=30)
            try:
                results.append(self._submit(proposal))
            except BaseException as error:  # noqa: BLE001 - 竞态失败必须显式暴露
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(sorted(row["idempotent_replay"] for row in results), [False, True])
        turn_ids = {row["turn_mappings"][0]["turn_id"] for row in results}
        self.assertEqual(len(turn_ids), 1)
        self.assertEqual(len(self._turns(self.alpha)), 1)
        self.assertEqual(len(self._turns(self.beta)), 1)
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["fanouts"]), 1)

    def test_create_turn_oserror_converges_to_partial_failed_with_ledger(self) -> None:
        original = mobile_task_turn_store.create_task_turn
        calls = {"count": 0}

        def flaky(root: Path, **kwargs: object) -> dict:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("disk full")
            return original(root, **kwargs)

        with mock.patch.object(mobile_task_turn_store, "create_task_turn",
                               side_effect=flaky):
            result = self._submit(self._cross_project())
        self.assertFalse(result["idempotent_replay"])
        self.assertEqual(result["summary"]["status"], "partial_failed")
        failed = result["turn_mappings"][1]
        self.assertIsNone(failed["turn_id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "turn_create_failed")
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["fanouts"]["fan-1"]["turn_mappings"]), 2)
        self.assertEqual(len(self._turns(self.alpha)), 1)
        self.assertEqual(self._turns(self.beta), [])
        replay = self._submit(self._cross_project())
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["summary"]["status"], "partial_failed")
        self.assertEqual(self._turns(self.beta), [])


class QueryInboxTests(FanoutServiceCase):
    def _make_turn(self, root: Path, *, status: str, stamp: float, **extra: object) -> dict:
        turn = mobile_task_turn_store.create_task_turn(
            root, prompt=f"任务 {status}", mode="ask", actor_id="owner",
            now_ts=stamp, **extra,
        )
        if status != "queued":
            mobile_task_turn_store.update_task_turn(
                root, turn["turn_id"], {"status": status}, now_ts=stamp
            )
        return turn

    def test_cross_project_inbox_aggregates_sorts_and_labels(self) -> None:
        self._make_turn(self.alpha, status="queued", stamp=10.0)
        self._make_turn(self.beta, status="running", stamp=20.0)
        failed = self._make_turn(self.alpha, status="failed", stamp=30.0)
        done = self._make_turn(self.beta, status="completed", stamp=40.0,
                               frozen_model_id="model-y")
        mobile_task_turn_store.update_task_turn(
            self.beta, done["turn_id"], {"observed_model_id": "model-x"}
        )
        inbox = query_project_inbox(
            [self.alpha, self.beta],
            help_requests=[{"help_id": "help-1", "status": "open", "updated_at": 5.0}],
            now_ts=9999.0,
        )
        self.assertEqual(inbox["schema"], INBOX_SCHEMA)
        self.assertEqual(inbox["generated_at"], 9999.0)
        self.assertEqual([item["bucket"] for item in inbox["items"]],
                         ["needs_me", "needs_me", "running", "queued", "done"])
        self.assertEqual(inbox["items"][0]["id"], failed["turn_id"])
        self.assertEqual(inbox["items"][1]["id"], "help-1")
        self.assertEqual(inbox["counts"]["total"], 5)
        roots = {str(self.alpha.resolve()), str(self.beta.resolve())}
        for item in inbox["items"]:
            if item["item_kind"] == "turn":
                self.assertIn(item["project_root"], roots)
        done_card = inbox["items"][-1]
        self.assertEqual(done_card["project_root"], str(self.beta.resolve()))
        self.assertEqual(done_card["observed_model_label"],
                         "observed_model: model-x (configured: model-y)")
        self.assertEqual(inbox["items"][3]["observed_model_label"],
                         "observed_model: unknown (configured: unknown)")


_RESULT_TOP = {
    "schema", "fanout_id", "proposal_digest", "confirmation",
    "confirmed_success", "items", "eligible_to_repreview",
}
_RESULT_ITEM = {
    "item_id", "status", "project_id", "turn_id", "compensation_status", "error_code",
}


class QueryFanoutResultTests(FanoutServiceCase):
    def setUp(self) -> None:
        super().setUp()
        self.ledger_dir = self.base / "state"
        self.digest = ""
        from synodx.orchestration.scheduler.fanout_confirmation_store import query_fanout_result
        self._query_fn = query_fanout_result

    def _live(self, _root: Path) -> str:
        return "rev-7"

    def _visible(self, canonical_root: object) -> dict | None:
        root = Path(str(canonical_root)).resolve()
        known = {self.alpha.resolve(): "alpha", self.beta.resolve(): "beta"}
        project_id = known.get(root)
        if project_id is None:
            return None
        return {"project_id": project_id, "project_root": str(root)}

    def _stage(self, items: list[dict] | None = None, **overrides: object) -> dict:
        record = stage_fanout_proposal(
            self.ledger_dir,
            _proposal(items or [
                _item(self.alpha, preferred_pool="pool-a"),
                _item(self.beta, frozen_model_id="model-x", frozen_effort="high"),
            ], **overrides),
            live_revision_fn=self._live, now_ts=1000.0, ttl_sec=100,
        )
        self.digest = str(record["proposal_digest"])
        return record

    def _confirm(self, record: dict, now_ts: float = 1001.0) -> dict:
        return confirm_and_submit_fanout(
            self.ledger_dir, fanout_id=record["fanout_id"], actor_id="owner-1",
            actor_role="owner", expected_digest=record["proposal_digest"],
            ledger_path=self.ledger, live_revision_fn=self._live, now_ts=now_ts)

    def _query(self, **overrides: object) -> dict:
        params = {
            "fanout_id": "fan-1", "expected_digest": self.digest, "actor_role": "owner",
            "resolve_visible_project": self._visible, "now_ts": 1000.0,
        }
        params.update(overrides)
        return self._query_fn(self.ledger_dir, **params)

    def _raise_query(self, code: str, **overrides: object) -> None:
        with self.assertRaises(FanoutCoordinatorError) as caught:
            self._query(**overrides)
        self.assertEqual(caught.exception.code, code)

    def _state_bytes(self) -> bytes | None:
        path = self.ledger_dir / "confirmations" / "state.json"
        return path.read_bytes() if path.exists() else None

    def _assert_whitelist(self, result: dict) -> None:
        self.assertEqual(result["schema"], "fanout-result/1")
        self.assertEqual(set(result), _RESULT_TOP)
        for item in result["items"]:
            self.assertIn("item_id", item)
            self.assertIn("status", item)
            self.assertTrue(set(item) <= _RESULT_ITEM)

    def test_non_owner_403_zero_disk_zero_resolver_even_if_invisible_and_digest_wrong(self) -> None:
        resolver = mock.Mock(return_value=None)
        with mock.patch.object(fanout_confirmation_store, "_load_state") as load, \
                mock.patch.object(fanout_confirmation_store, "_state_lock") as lock:
            self._raise_query(
                "owner_required", actor_role="viewer", expected_digest="wrong",
                resolve_visible_project=resolver, fanout_id="fan-1")
            load.assert_not_called()
            lock.assert_not_called()
            resolver.assert_not_called()

    def test_non_owner_precedes_invalid_format(self) -> None:
        self._raise_query("owner_required", actor_role="operator", fanout_id="",
                          expected_digest="")

    def test_invalid_fanout_id_400_zero_disk_even_if_invisible(self) -> None:
        resolver = mock.Mock(return_value=None)
        with mock.patch.object(fanout_confirmation_store, "_load_state") as load, \
                mock.patch.object(fanout_confirmation_store, "_state_lock") as lock:
            self._raise_query(
                "invalid_fanout_id", fanout_id="  ", expected_digest="abc",
                resolve_visible_project=resolver)
            load.assert_not_called()
            lock.assert_not_called()
            resolver.assert_not_called()

    def test_invalid_expected_digest_400_zero_disk_even_if_invisible(self) -> None:
        resolver = mock.Mock(return_value=None)
        with mock.patch.object(fanout_confirmation_store, "_load_state") as load, \
                mock.patch.object(fanout_confirmation_store, "_state_lock") as lock:
            self._raise_query(
                "invalid_expected_digest", fanout_id="fan-1", expected_digest="",
                resolve_visible_project=resolver)
            load.assert_not_called()
            lock.assert_not_called()
            resolver.assert_not_called()

    def test_invalid_fanout_id_precedes_invalid_digest(self) -> None:
        self._raise_query("invalid_fanout_id", fanout_id="", expected_digest="")

    def test_invisible_with_digest_mismatch_is_404_not_409(self) -> None:
        self._stage()
        resolver = mock.Mock(return_value=None)
        self._raise_query("fanout_staged_not_found", expected_digest="deadbeef" * 4,
                          resolve_visible_project=resolver)
        resolver.assert_called()

    def test_partial_invisible_is_404(self) -> None:
        self._stage()

        def only_alpha(canonical_root: object) -> dict | None:
            root = Path(str(canonical_root)).resolve()
            if root == self.alpha.resolve():
                return self._visible(canonical_root)
            return None

        self._raise_query("fanout_staged_not_found", resolve_visible_project=only_alpha)

    def test_ambiguous_project_normalized_to_404(self) -> None:
        self._stage()

        def ambiguous(_canonical_root: object) -> dict:
            raise FanoutCoordinatorError("fanout_project_ambiguous")

        self._raise_query("fanout_staged_not_found", resolve_visible_project=ambiguous)

    def test_missing_record_is_404(self) -> None:
        self._stage()
        self._raise_query("fanout_staged_not_found", fanout_id="missing")

    def test_digest_mismatch_when_fully_visible_is_409(self) -> None:
        self._stage()
        self._raise_query("fanout_digest_mismatch", expected_digest="deadbeef" * 4)

    def test_f01_awaiting_result_whitelist_and_empty_repreview(self) -> None:
        record = self._stage()
        result = self._query()
        self._assert_whitelist(result)
        self.assertEqual(result["fanout_id"], "fan-1")
        self.assertEqual(result["proposal_digest"], record["proposal_digest"])
        self.assertEqual(result["confirmation"], "awaiting_confirmation")
        self.assertFalse(result["confirmed_success"])
        self.assertEqual(result["eligible_to_repreview"], [])
        self.assertEqual([row["item_id"] for row in result["items"]], ["fan-1:0", "fan-1:1"])
        self.assertEqual([row["status"] for row in result["items"]], ["unknown", "unknown"])
        self.assertEqual([row.get("project_id") for row in result["items"]], ["alpha", "beta"])

    def test_f02_confirmed_all_success_true_empty_repreview(self) -> None:
        confirmed = self._confirm(self._stage())
        for mapping in confirmed["turn_mappings"]:
            mobile_task_turn_store.update_task_turn(
                Path(mapping["canonical_root"]), mapping["turn_id"],
                {"status": "completed"}, now_ts=1010.0)
        result = self._query(now_ts=1010.0)
        self._assert_whitelist(result)
        self.assertEqual(result["confirmation"], "confirmed")
        self.assertTrue(result["confirmed_success"])
        self.assertEqual(result["eligible_to_repreview"], [])
        self.assertEqual([row["status"] for row in result["items"]], ["completed", "completed"])

    def test_f02_confirmed_all_failed_lists_all_in_order(self) -> None:
        confirmed = self._confirm(self._stage())
        for mapping in confirmed["turn_mappings"]:
            mobile_task_turn_store.update_task_turn(
                Path(mapping["canonical_root"]), mapping["turn_id"],
                {"status": "failed", "error_code": "boom"}, now_ts=1010.0)
        result = self._query(now_ts=1010.0)
        self.assertFalse(result["confirmed_success"])
        self.assertEqual(result["eligible_to_repreview"], ["fan-1:0", "fan-1:1"])
        self.assertEqual([row["status"] for row in result["items"]], ["failed", "failed"])

    def test_f02_confirmed_mixed_lists_only_failed(self) -> None:
        gamma = self.base / "gamma"
        gamma.mkdir()
        confirmed = self._confirm(self._stage([
            _item(self.alpha, preferred_pool="pool-a"),
            _item(self.beta, frozen_model_id="model-x", frozen_effort="high"),
            _item(gamma, prompt="第三切片"),
        ]))

        def resolve(canonical_root: object) -> dict | None:
            root = Path(str(canonical_root)).resolve()
            names = {self.alpha.resolve(): "alpha", self.beta.resolve(): "beta",
                     gamma.resolve(): "gamma"}
            project_id = names.get(root)
            if project_id is None:
                return None
            return {"project_id": project_id, "project_root": str(root)}

        mappings = {row["item_id"]: row for row in confirmed["turn_mappings"]}
        mobile_task_turn_store.update_task_turn(
            Path(mappings["fan-1:0"]["canonical_root"]), mappings["fan-1:0"]["turn_id"],
            {"status": "completed"}, now_ts=1010.0)
        mobile_task_turn_store.update_task_turn(
            Path(mappings["fan-1:1"]["canonical_root"]), mappings["fan-1:1"]["turn_id"],
            {"status": "failed", "error_code": "boom"}, now_ts=1010.0)
        turn_path = mobile_task_turn_store.resolve_turn_store_dir(gamma) / (
            f"{mappings['fan-1:2']['turn_id']}.json")
        turn_path.write_text("{broken", encoding="utf-8")
        result = self._query(now_ts=1010.0, resolve_visible_project=resolve)
        self.assertEqual([row["status"] for row in result["items"]],
                         ["completed", "failed", "unknown"])
        self.assertEqual(result["eligible_to_repreview"], ["fan-1:1"])
        self.assertFalse(result["confirmed_success"])

    def test_f02_preserves_awaiting_approval(self) -> None:
        confirmed = self._confirm(self._stage())
        mapping = confirmed["turn_mappings"][0]
        mobile_task_turn_store.update_task_turn(
            Path(mapping["canonical_root"]), mapping["turn_id"],
            {"status": "awaiting_approval"}, now_ts=1010.0)
        result = self._query(now_ts=1010.0)
        self.assertEqual(result["items"][0]["status"], "awaiting_approval")
        self.assertEqual(result["eligible_to_repreview"], [])
        self.assertFalse(result["confirmed_success"])

    def test_f03_cancelled_empty_repreview(self) -> None:
        record = self._stage()
        cancel_staged_fanout(
            self.ledger_dir, fanout_id=record["fanout_id"], actor_id="owner-1",
            actor_role="owner", now_ts=1002.0)
        result = self._query(now_ts=1002.0)
        self._assert_whitelist(result)
        self.assertEqual(result["confirmation"], "cancelled")
        self.assertEqual(result["eligible_to_repreview"], [])
        self.assertFalse(result["confirmed_success"])

    def test_f03_expired_view_when_now_strictly_after_expires(self) -> None:
        self._stage()
        before = self._state_bytes()
        result = self._query(now_ts=1100.001)
        self.assertEqual(result["confirmation"], "expired")
        self.assertEqual(result["eligible_to_repreview"], [])
        self.assertEqual(self._state_bytes(), before)

    def test_f03_equal_expires_at_is_not_expired(self) -> None:
        self._stage()
        result = self._query(now_ts=1100.0)
        self.assertEqual(result["confirmation"], "awaiting_confirmation")

    def test_f03_confirmed_not_expired_after_ttl(self) -> None:
        self._confirm(self._stage())
        result = self._query(now_ts=9999.0)
        self.assertEqual(result["confirmation"], "confirmed")

    def test_f04_drift_keeps_compensation_and_empty_repreview(self) -> None:
        record = self._stage()
        path = self.ledger_dir / "confirmations" / "state.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        staged = payload["staged"]["fan-1"]
        staged["status"] = "aborted_drift_compensated"
        staged["compensation_outcomes"] = [
            {"item_id": "fan-1:0", "turn_id": "trn-a", "compensation_status": "cancelled"},
            {"item_id": "fan-1:1", "turn_id": "trn-b",
             "compensation_status": "already_terminal"},
        ]
        staged["turn_mappings"] = [
            {"item_id": "fan-1:0", "canonical_root": staged["proposal"]["items"][0]["canonical_root"],
             "turn_id": "trn-a"},
            {"item_id": "fan-1:1", "canonical_root": staged["proposal"]["items"][1]["canonical_root"],
             "turn_id": "trn-b"},
        ]
        path.write_text(json.dumps(payload), encoding="utf-8")
        result = self._query()
        self.assertEqual(result["confirmation"], "aborted_drift_compensated")
        self.assertEqual(result["eligible_to_repreview"], [])
        self.assertEqual([row.get("compensation_status") for row in result["items"]],
                         ["cancelled", "already_terminal"])
        self.assertEqual([row["status"] for row in result["items"]], ["unknown", "unknown"])

    def test_repeat_query_does_not_write_or_compensate_or_wake(self) -> None:
        self._confirm(self._stage())
        before = self._state_bytes()
        alpha_n = len(self._turns(self.alpha))
        beta_n = len(self._turns(self.beta))
        with mock.patch.object(
                fanout_confirmation_store.project_fanout_service,
                "compensate_fanout_turns") as compensate, mock.patch.object(
                fanout_confirmation_store.project_fanout_service,
                "submit_fanout_to_scheduler_queue") as submit:
            first = self._query(now_ts=1010.0)
            second = self._query(now_ts=1010.0)
        self.assertEqual(first, second)
        self.assertEqual(self._state_bytes(), before)
        self.assertEqual(len(self._turns(self.alpha)), alpha_n)
        self.assertEqual(len(self._turns(self.beta)), beta_n)
        compensate.assert_not_called()
        submit.assert_not_called()

    def test_turn_progress_between_reads_is_409_state_changed(self) -> None:
        confirmed = self._confirm(self._stage())
        mapping = confirmed["turn_mappings"][0]
        real = mobile_task_turn_store.get_task_turn
        seen = {"n": 0}

        def wrapped(root: Path, turn_id: str, **kwargs: object) -> dict | None:
            turn = real(root, turn_id, **kwargs)
            seen["n"] += 1
            if seen["n"] == 2:
                mobile_task_turn_store.update_task_turn(
                    Path(mapping["canonical_root"]), mapping["turn_id"],
                    {"status": "completed"}, now_ts=1020.0)
            return turn

        before = self._state_bytes()
        with mock.patch.object(mobile_task_turn_store, "get_task_turn", wrapped):
            self._raise_query("fanout_state_changed", now_ts=1010.0)
        self.assertEqual(self._state_bytes(), before)

    def test_visibility_change_between_reads_is_404(self) -> None:
        self._confirm(self._stage())
        seen = {"n": 0}

        def flipping(canonical_root: object) -> dict | None:
            seen["n"] += 1
            if seen["n"] > 2:
                return None
            return self._visible(canonical_root)

        before = self._state_bytes()
        self._raise_query("fanout_staged_not_found", now_ts=1010.0,
                          resolve_visible_project=flipping)
        self.assertEqual(self._state_bytes(), before)

    def test_illegal_confirmation_status_is_corrupt(self) -> None:
        self._stage()
        path = self.ledger_dir / "confirmations" / "state.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["staged"]["fan-1"]["status"] = "not-a-status"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(FanoutLedgerCorruptError) as caught:
            self._query()
        self.assertEqual(caught.exception.code, "fanout_ledger_corrupt")

    def test_corrupt_state_is_ledger_corrupt(self) -> None:
        path = self.ledger_dir / "confirmations" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{broken")
        self.digest = "abc"
        with self.assertRaises(FanoutLedgerCorruptError):
            self._query()

    def test_lock_failure_is_lock_error(self) -> None:
        self._stage()

        @contextlib.contextmanager
        def boom(*_args: object, **_kwargs: object):
            raise FanoutLedgerLockError()
            yield

        with mock.patch.object(fanout_confirmation_store, "_state_lock", boom):
            with self.assertRaises(FanoutLedgerLockError) as caught:
                self._query()
        self.assertEqual(caught.exception.code, "fanout_ledger_lock_failed")

    def test_unreadable_turn_is_unknown_item(self) -> None:
        confirmed = self._confirm(self._stage())
        mapping = confirmed["turn_mappings"][0]
        turn_path = mobile_task_turn_store.resolve_turn_store_dir(
            Path(mapping["canonical_root"])) / f"{mapping['turn_id']}.json"
        turn_path.write_text("{broken", encoding="utf-8")
        result = self._query(now_ts=1010.0)
        self.assertEqual(result["items"][0]["status"], "unknown")

    def test_service_does_not_import_confirmation_store(self) -> None:
        source = Path(fanout_confirmation_store.project_fanout_service.__file__).read_text(
            encoding="utf-8")
        self.assertNotIn("fanout_confirmation_store", source)


if __name__ == "__main__":
    unittest.main()
