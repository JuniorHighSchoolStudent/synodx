"""Tests for the deterministic Layer 4 semantic checkpoint producer."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.orchestration.mobile.mobile_task_bridge_attempts import finish_turn_attempt
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, get_task_turn, update_task_turn
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.policy.lifecycle.semantic_checkpoint_policy import normalize_semantic_checkpoint
from synodx.orchestration.sessions.semantic_checkpoint_producer import maybe_record_turn_checkpoint
from synodx.storage.store.store import resolve_project_store
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_semantic_checkpoints import freeze_execution_anchor, list_semantic_checkpoints, read_execution_anchor, record_semantic_checkpoint
from synodx.storage.ledgers.store_session_thread_ledger import empty_session_ledger, load_session_ledger, save_session_ledger

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40
GOAL_DIGEST = "goal-1"


def _git(root: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, check=True)
    return proc.stdout


def _init_repo(base: Path, name: str = "repo") -> Path:
    repo = base / name
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "author@example.invalid")
    (repo / "README.md").write_bytes(b"base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base commit")
    return repo


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _enable_rotation_policy(root: Path, enabled: bool = True) -> None:
    _write_json(root / "coordination" / "project-config.json", {
        "schema": "project-coop-config/1",
        "project_id": "project-1",
        "session_rotation_policy": {"enabled": enabled},
    })


class _Bridge:
    def __init__(self, root: Path):
        self._root = Path(root)
        self._state_dir = None
        self._project_id = "project-1"
        self._config_paths = {
            "global_config_path": str(self._root / "no-global.json"),
            "project_config_path": str(
                self._root / "coordination" / "project-config.json"),
        }
        self._guard = threading.RLock()
        self._processed = 0
        self._active_id = None
        self.events: list[tuple[str, dict]] = []

    def _emit(self, event: str, payload: dict) -> None:
        self.events.append((event, dict(payload)))

    def _clear(self, turn_id: str) -> None:
        if self._active_id == turn_id:
            self._active_id = None

    def _pause_successors(self, turn_id: str) -> None:
        return None


def _anchor_data(anchor_id: str = "ea-1", plan_anchor_digest: str = "d" * 64,
                 project_id: str = "project-1") -> dict:
    return {
        "anchor_id": anchor_id, "project_id": project_id, "plan_id": "plan-1",
        "plan_sha256": PLAN_SHA, "base_commit": BASE_COMMIT,
        "goal_digest": GOAL_DIGEST,
        "plan_anchor_digest": plan_anchor_digest,
        "plan_receipt_digest": "r" * 64,
        "write_set": ["synodx/x.py"],
        "execution_roster_intent": {
            "declared_by": "owner", "preferred_profiles": ["p1"],
            "cost_preference": None, "notes": None,
        },
        "superseded_by": None,
    }


def _write_session(root: Path, *, session_id: str = "sess-1",
                   anchor_id: str | None = "ea-1",
                   project_id: str = "project-1") -> None:
    path = resolve_project_runtime_dir(root) / "session-ledger.json"
    ledger = load_session_ledger(path) if path.is_file() else empty_session_ledger()
    record = {
        "session_id": session_id, "project_id": project_id, "pool": "pool-a",
        "model": "model-a", "permission_set": "full_write", "revision": "rev-1",
    }
    if anchor_id is not None:
        record["anchor_id"] = anchor_id
    ledger["sessions"][session_id] = record
    save_session_ledger(path, ledger)


def _write_plan_ledger(root: Path, criteria: list[str], *,
                       plan_id: str = "plan-1") -> str:
    plan_anchor = {
        "schema": "semantic-anchor/1", "plan_id": plan_id,
        "plan_sha256": PLAN_SHA, "base_commit": BASE_COMMIT,
        "goal_digest": GOAL_DIGEST, "acceptance_criteria": criteria,
        "non_goals": [],
    }
    digest = canonical_digest(plan_anchor)
    payload = {
        "schema": "plan-cross-review-ledger/1",
        "plans": {plan_id: {"plan_id": plan_id, "anchor": plan_anchor,
                            "state": "frozen"}},
        "receipts": {},
    }
    _write_json(
        resolve_project_runtime_dir(root) / "plan-cross-review-ledger.json",
        payload)
    return digest


def _setup(base: Path, *, plan_criteria=None, enabled: bool = True,
           repo_name: str = "repo") -> tuple[Path, _Bridge]:
    repo = _init_repo(base, repo_name)
    _enable_rotation_policy(repo, enabled)
    digest = _write_plan_ledger(repo, plan_criteria) if plan_criteria else "d" * 64
    freeze_execution_anchor(repo, _anchor_data(plan_anchor_digest=digest))
    _write_session(repo)
    return repo, _Bridge(repo)


def _turn(**overrides: object) -> dict:
    raw = {
        "session_id": "sess-1", "turn_id": "turn-1", "attempt_id": "att-1",
        "status": "completed", "finished_at": 1234.9, "updated_at": 1200.0,
    }
    raw.update(overrides)
    return raw


def _manual_checkpoint(anchor: dict, root: Path, *, checkpoint_id: str,
                       **overrides: object) -> dict:
    head = _git(root, "rev-parse", "HEAD").decode("utf-8").strip()
    raw = {
        "checkpoint_id": checkpoint_id, "anchor_id": anchor["anchor_id"],
        "execution_anchor_digest": anchor["execution_anchor_digest"],
        "session_id": "sess-1", "workspace_head": head, "verified_at": 10,
        "satisfied_criteria": [], "open_gaps": [], "open_findings": [],
        "failed_fingerprints": [], "next_recommended_action": None,
        "roster_utilization": {}, "supersedes_checkpoint_id": None,
    }
    raw.update(overrides)
    return normalize_semantic_checkpoint(raw)


class SemanticCheckpointProducerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_records_completed_turn_checkpoint_with_pinned_timestamp(self):
        repo, bridge = _setup(self.base, plan_criteria=["c1", "c2"])
        head = _git(repo, "rev-parse", "HEAD").decode("utf-8").strip()
        result = maybe_record_turn_checkpoint(bridge, _turn())
        self.assertIsNotNone(result)
        self.assertEqual(result["anchor_id"], "ea-1")
        self.assertEqual(result["session_id"], "sess-1")
        self.assertEqual(result["workspace_head"], head)
        self.assertEqual(result["verified_at"], 1234)
        self.assertEqual(result["satisfied_criteria"], [])
        self.assertEqual(result["open_gaps"], ["c1", "c2"])
        self.assertEqual(result["open_findings"], [])
        self.assertEqual(result["failed_fingerprints"], [])
        self.assertEqual(list_semantic_checkpoints(repo), [result])
        self.assertFalse(any(
            event == "checkpoint_record_failed" for event, _ in bridge.events))

    def test_idempotent_early_lookup_after_head_and_manual_checkpoint(self):
        repo, bridge = _setup(self.base, plan_criteria=["c1"])
        first = maybe_record_turn_checkpoint(bridge, _turn())
        self.assertIsNotNone(first)
        (repo / "NEXT.txt").write_text("next\n", encoding="utf-8")
        _git(repo, "add", "NEXT.txt")
        _git(repo, "commit", "-m", "advance head")
        new_head = _git(repo, "rev-parse", "HEAD").decode("utf-8").strip()
        self.assertNotEqual(new_head, first["workspace_head"])
        anchor = read_execution_anchor(repo, "ea-1")
        manual = _manual_checkpoint(
            anchor, repo, checkpoint_id="cp-manual", open_gaps=["c1"])
        record_semantic_checkpoint(repo, manual)
        store = resolve_project_store(repo)
        rev = store.read()["revision"]
        bridge.events.clear()
        second = maybe_record_turn_checkpoint(bridge, _turn())
        self.assertEqual(second, first)
        self.assertEqual(store.read()["revision"], rev)
        self.assertEqual(len(list_semantic_checkpoints(repo)), 2)
        self.assertFalse(any(
            event == "checkpoint_record_failed" for event, _ in bridge.events))

    def test_entry_guards_skip_safely_without_type_errors(self):
        repo, bridge = _setup(self.base, plan_criteria=["c1"])
        store = resolve_project_store(repo)
        rev = store.read()["revision"]
        self.assertIsNone(maybe_record_turn_checkpoint(bridge, None))
        self.assertIsNone(maybe_record_turn_checkpoint(bridge, {}))
        self.assertIsNone(maybe_record_turn_checkpoint(
            bridge, _turn(status="running")))
        self.assertIsNone(maybe_record_turn_checkpoint(
            bridge, _turn(finished_at=None, updated_at=None)))
        self.assertIsNone(maybe_record_turn_checkpoint(
            bridge, _turn(session_id=" ")))
        _write_session(repo, anchor_id=None)
        self.assertIsNone(maybe_record_turn_checkpoint(bridge, _turn()))
        self.assertEqual(list_semantic_checkpoints(repo), [])
        self.assertEqual(store.read()["revision"], rev)
        fallback = maybe_record_turn_checkpoint(
            bridge, _turn(finished_at=None, updated_at="77", anchor_id="ea-1"))
        self.assertEqual(fallback["verified_at"], 77)
        _enable_rotation_policy(repo, False)
        self.assertIsNone(maybe_record_turn_checkpoint(
            bridge, _turn(turn_id="turn-off", finished_at=88,
                          anchor_id="ea-1")))
        self.assertEqual(len(list_semantic_checkpoints(repo)), 1)

    def test_plan_ledger_degradation_inherits_predecessor_open_gaps(self):
        repo, bridge = _setup(self.base)
        first = maybe_record_turn_checkpoint(
            bridge, _turn(turn_id="turn-1", attempt_id="att-1"))
        self.assertEqual(first["open_gaps"], ["plan_criteria_unverified"])
        anchor = read_execution_anchor(repo, "ea-1")
        custom = _manual_checkpoint(
            anchor, repo, checkpoint_id="cp-custom", open_gaps=["custom-gap"])
        record_semantic_checkpoint(repo, custom)
        path = resolve_project_runtime_dir(repo) / "plan-cross-review-ledger.json"
        path.write_text("{broken json", encoding="utf-8")
        second = maybe_record_turn_checkpoint(
            bridge, _turn(turn_id="turn-2", attempt_id="att-2"))
        self.assertEqual(second["open_gaps"], ["custom-gap"])
        _write_plan_ledger(repo, ["c1"])
        third = maybe_record_turn_checkpoint(
            bridge, _turn(turn_id="turn-3", attempt_id="att-3"))
        self.assertEqual(third["open_gaps"], ["custom-gap"])

    def test_default_fail_inherits_satisfied_criteria_without_promotion(self):
        repo, bridge = _setup(self.base, plan_criteria=["c1", "c2"])
        anchor = read_execution_anchor(repo, "ea-1")
        predecessor = _manual_checkpoint(
            anchor, repo, checkpoint_id="cp-prev",
            satisfied_criteria=[
                {"criterion": "c1", "evidence_ref": "evidence-1"}],
            open_gaps=["c2"])
        record_semantic_checkpoint(repo, predecessor)
        result = maybe_record_turn_checkpoint(
            bridge, _turn(turn_id="turn-2", attempt_id="att-2"))
        self.assertEqual(result["satisfied_criteria"], [
            {"criterion": "c1", "evidence_ref": "evidence-1"}])
        self.assertEqual(result["open_gaps"], ["c2"])
        self.assertNotIn(
            "c2", [item["criterion"] for item in result["satisfied_criteria"]])

    def test_failed_turn_fingerprints_only_current_turn(self):
        repo, bridge = _setup(self.base, plan_criteria=["c1"])
        anchor = read_execution_anchor(repo, "ea-1")
        predecessor = _manual_checkpoint(
            anchor, repo, checkpoint_id="cp-old-failure",
            failed_fingerprints=["old-fp"], open_gaps=["c1"])
        record_semantic_checkpoint(repo, predecessor)
        completed = maybe_record_turn_checkpoint(
            bridge, _turn(turn_id="turn-ok", attempt_id="att-ok"))
        self.assertEqual(completed["failed_fingerprints"], [])
        failed = maybe_record_turn_checkpoint(
            bridge, _turn(turn_id="turn-fail", attempt_id="att-fail",
                          status="failed", error_code="executor_timeout"))
        self.assertEqual(failed["failed_fingerprints"],
                         ["failed:executor_timeout"])
        self.assertNotIn("old-fp", failed["failed_fingerprints"])

    def test_write_failure_emits_diagnostic_event(self):
        repo, bridge = _setup(self.base, plan_criteria=["c1"])
        with mock.patch(
                "synodx.orchestration.sessions.semantic_checkpoint_producer."
                "record_semantic_checkpoint",
                side_effect=RuntimeError("boom")):
            result = maybe_record_turn_checkpoint(bridge, _turn())
        self.assertIsNone(result)
        events = [payload for event, payload in bridge.events
                  if event == "checkpoint_record_failed"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["turn_id"], "turn-1")
        self.assertEqual(events[0]["session_id"], "sess-1")
        self.assertEqual(events[0]["error_code"], "RuntimeError")
        self.assertEqual(list_semantic_checkpoints(repo), [])

    def test_finish_turn_attempt_records_and_early_path_is_idempotent(self):
        repo, bridge = _setup(self.base, plan_criteria=["c1"])
        create_task_turn(
            repo, prompt="finish me", mode="ask", turn_id="turn-fin",
            extra_fields={"session_id": "sess-1", "attempt_id": "att-fin"})
        update_task_turn(repo, "turn-fin", {"status": "running"})
        finish_turn_attempt(
            bridge, "turn-fin",
            outcome={"ok": True, "reply_text": "done", "exit_code": 0})
        saved = get_task_turn(repo, "turn-fin")
        self.assertEqual(saved["status"], "completed")
        checkpoints = list_semantic_checkpoints(repo)
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(checkpoints[0]["session_id"], "sess-1")
        store = resolve_project_store(repo)
        rev = store.read()["revision"]
        finish_turn_attempt(bridge, "turn-fin", outcome={"ok": True})
        self.assertEqual(len(list_semantic_checkpoints(repo)), 1)
        self.assertEqual(store.read()["revision"], rev)

    def test_arch_layer_catalog_places_producer_in_layer4(self):
        root = Path(__file__).resolve().parent.parent
        result = audit_architecture_catalog_and_imports(root)
        self.assertTrue(result["aligned"], result)
        layers = {layer["layer_id"]: layer for layer in result["layers"]}
        layer = layers["4_pipeline_dag_and_execution"]
        self.assertIn("synodx/orchestration/sessions/semantic_checkpoint_producer.py",
                      layer["modules"])
        source = (root / "synodx" / "orchestration" / "sessions" / "semantic_checkpoint_producer.py"
                  ).read_text(encoding="utf-8")
        for forbidden in ("process_tree_stop_proof", "trace_lane_registry",
                          "unified_scheduler_hub", "dashboard_server"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
