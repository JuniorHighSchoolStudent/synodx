"""Tests for zero-intrusion project Store, execution anchors and checkpoints."""

from __future__ import annotations

import concurrent.futures
import copy
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from synodx.policy.quorum.authority_guard import ConfigError
from synodx.interfaces.views.current_view import build_projection
from synodx.orchestration.plan_review.plan_cross_review_engine import freeze_plan_candidate
from synodx.policy.plan_review.plan_cross_review_policy import PlanCrossReviewPolicyError, normalize_semantic_anchor
from synodx.policy.lifecycle.semantic_checkpoint_policy import MAX_HANDOFF_ENVELOPE_BYTES, SemanticCheckpointPolicyError, build_checkpoint_handoff_envelope, evaluate_convergence, normalize_execution_anchor, normalize_semantic_checkpoint
from synodx.storage.store.store import Store, ensure_project_store_initialized, resolve_project_store
from synodx.storage.ledgers.store_locked_json import canonical_digest
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError, advance_rotation_intent_stage, commit_rotation_intent, freeze_execution_anchor, list_execution_anchors, list_pending_rotation_intents, list_semantic_checkpoints, read_execution_anchor, read_latest_semantic_checkpoint, read_rotation_activation, read_rotation_intent, record_semantic_checkpoint, sync_rotation_activation

PLAN_SHA = "a" * 64
BASE_COMMIT = "b" * 40
GOAL_DIGEST = "goal-1"
WS_HEAD = "c" * 40


def _git(root: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _init_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "author@example.invalid")
    (repo / "README.md").write_bytes(b"base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base commit")
    return repo


def _receipt(anchor_digest: str, *, plan_id: str = "plan-1",
             **overrides: object) -> dict:
    body = {
        "schema": "plan-approval-receipt/1",
        "plan_id": plan_id,
        "plan_sha256": PLAN_SHA,
        "base_commit": BASE_COMMIT,
        "anchor_digest": anchor_digest,
        "status": "approved",
        "open_blocker_ids": [],
        "finalized_at": 100,
    }
    body.update(overrides)
    body.pop("receipt_digest", None)
    body["receipt_digest"] = canonical_digest(body)
    return body


def _plan_anchor_digest(plan_id: str = "plan-1") -> str:
    return canonical_digest({"plan_id": plan_id, "plan_sha256": PLAN_SHA})


def _anchor_data(anchor_id: str = "ea-1", plan_id: str = "plan-1",
                 receipt: dict | None = None, **overrides: object) -> dict:
    anchor_digest = (receipt["anchor_digest"] if receipt is not None
                     else _plan_anchor_digest(plan_id))
    receipt_digest = (receipt["receipt_digest"] if receipt is not None
                      else "r" * 64)
    raw = {
        "anchor_id": anchor_id,
        "project_id": "project-1",
        "plan_id": plan_id,
        "plan_sha256": PLAN_SHA,
        "base_commit": BASE_COMMIT,
        "goal_digest": GOAL_DIGEST,
        "plan_anchor_digest": anchor_digest,
        "plan_receipt_digest": receipt_digest,
        "write_set": ["synodx/storage/store/store.py"],
        "execution_roster_intent": {
            "declared_by": "owner",
            "preferred_profiles": ["exec-profile"],
            "cost_preference": "low",
            "notes": "prefer local",
        },
        "superseded_by": None,
    }
    raw.update(overrides)
    return raw


def _checkpoint_data(anchor: dict, checkpoint_id: str = "cp-1",
                     **overrides: object) -> dict:
    raw = {
        "checkpoint_id": checkpoint_id,
        "anchor_id": anchor["anchor_id"],
        "execution_anchor_digest": anchor["execution_anchor_digest"],
        "session_id": "session-1",
        "workspace_head": WS_HEAD,
        "verified_at": 1000,
        "satisfied_criteria": [
            {"criterion": "tests pass", "evidence_ref": "run-1"}
        ],
        "open_gaps": [],
        "open_findings": [],
        "failed_fingerprints": [],
        "next_recommended_action": "continue implementation",
        "roster_utilization": {"EXEC-1": 1},
        "supersedes_checkpoint_id": None,
    }
    raw.update(overrides)
    return raw


class ReadOnlyZeroCreateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()

    def test_read_queries_on_uninitialized_project_create_zero_files(self):
        self.assertIsNone(read_execution_anchor(self.root, "ea-1"))
        self.assertEqual(list_execution_anchors(self.root), [])
        self.assertIsNone(read_latest_semantic_checkpoint(self.root))
        self.assertEqual(list_semantic_checkpoints(self.root), [])
        self.assertIsNone(read_rotation_intent(self.root, "r-1"))
        self.assertEqual(list_pending_rotation_intents(self.root), [])
        self.assertEqual(list(self.root.rglob("*")), [])
        self.assertFalse((self.root / ".synodx").exists())
        self.assertFalse((self.root / ".runtime").exists())

    def test_corrupt_db_maps_to_project_store_corrupt(self):
        runtime = self.root / ".synodx"
        runtime.mkdir()
        (runtime / "state.sqlite").write_bytes(b"not a sqlite database")
        with self.assertRaises(ProjectSemanticStoreError) as caught:
            list_execution_anchors(self.root)
        self.assertEqual(caught.exception.code, "project_store_corrupt")


class ProjectStoreBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_default_store_backward_compatible(self):
        root = self.base / "sample"
        (root / ".runtime").mkdir(parents=True)
        store = Store(root)
        self.assertEqual(store.runtime_dir, root / ".runtime")
        self.assertEqual(store.publish_dir, root)
        self.assertEqual(store.db_path, root / ".runtime" / "state.sqlite")
        state = store.initialize({"policy": "sample"}, ["implement"])
        self.assertEqual(state["data"], {})
        self.assertEqual(store.read()["config"], {"policy": "sample"})
        self.assertTrue((root / "state.json").is_file())
        self.assertTrue((root / "STATUS").is_file())

    def test_resolve_project_store_shares_git_common_db_with_zero_pollution(self):
        repo = _init_repo(self.base)
        worktree = self.base / "linked-wt"
        _git(repo, "worktree", "add", str(worktree), "-b", "linked-branch")
        main_store = resolve_project_store(repo)
        wt_store = resolve_project_store(worktree)
        self.assertEqual(main_store.db_path.resolve(),
                         wt_store.db_path.resolve())
        expected = repo / ".git" / "synodx" / "state.sqlite"
        self.assertEqual(main_store.db_path.resolve(), expected.resolve())
        state = ensure_project_store_initialized(main_store)
        self.assertEqual(state["config"]["schema"],
                         "project-semantic-store-bootstrap/1")
        self.assertEqual(state["config"]["mode"],
                         "semantic_checkpoint_only")
        self.assertIs(state["config"]["capacity_records_consumed_by_scheduler"],
                      False)
        self.assertTrue(expected.is_file())
        receipt = _receipt(_plan_anchor_digest())
        freeze_execution_anchor(
            worktree, _anchor_data(receipt=receipt),
            approval_receipt=receipt)
        self.assertIsNotNone(read_execution_anchor(repo, "ea-1"))
        main_store.publish()
        for root in (repo, worktree):
            self.assertFalse((root / "state.json").exists())
            self.assertFalse((root / "STATUS").exists())
            self.assertFalse((root / "state.publication.json").exists())
            self.assertEqual(_git(root, "status", "--porcelain"), b"")
        self.assertTrue((repo / ".git" / "synodx" / "state.json").is_file())

    def test_concurrent_first_init_race_handled_cleanly(self):
        repo = _init_repo(self.base)
        barrier = threading.Barrier(4)
        results = []

        def worker():
            store = resolve_project_store(repo)
            barrier.wait(timeout=10)
            return ensure_project_store_initialized(store)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(worker) for _ in range(4)]
            for future in futures:
                results.append(future.result())
        self.assertEqual(len(results), 4)
        for state in results:
            self.assertEqual(state["config"]["schema"],
                             "project-semantic-store-bootstrap/1")
            self.assertEqual(state["data"], {})
        self.assertEqual(Store(repo, runtime_dir=resolve_project_store(repo).runtime_dir,
                               publish_dir=resolve_project_store(repo).publish_dir)
                         .read()["config"]["schema"],
                         "project-semantic-store-bootstrap/1")

    def test_ensure_returns_existing_state_after_initialization(self):
        repo = _init_repo(self.base)
        store = resolve_project_store(repo)
        first = ensure_project_store_initialized(store)
        second = ensure_project_store_initialized(resolve_project_store(repo))
        self.assertEqual(first["revision"], second["revision"])
        self.assertEqual(first["config"], second["config"])


class ManagedBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "store"
        self.store = Store(self.root)
        self.store.initialize({}, ["implement"])

    def test_update_and_finish_reject_managed_keys_and_schemas(self):
        for key in ("execution_anchors", "semantic_checkpoints",
                    "rotation_intents"):
            with self.assertRaises(ConfigError):
                self.store.update(data={key: []})
        schemas = (
            "execution-anchor/1", "semantic-checkpoint/1",
            "rotation-intent/1", "execution-anchor-request/1",
            "semantic-checkpoint-request/1", "rotation-intent-request/1",
        )
        for schema in schemas:
            with self.assertRaises(ConfigError):
                self.store.update(data={"nested": {"schema": schema}})
            with self.assertRaises(ConfigError):
                self.store.update(data={"nested": [{"schema": schema}]})
        self.store.begin("implement")
        for payload in (
            {"execution_anchors": []}, {"semantic_checkpoints": []},
            {"rotation_intents": []},
            {"x": {"schema": "execution-anchor/1"}},
        ):
            with self.assertRaises(ConfigError):
                self.store.finish("implement", payload)


class PlanAnchorExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_normalize_semantic_anchor_accepts_optional_fields(self):
        raw = {
            "schema": "semantic-anchor/1",
            "plan_id": "plan-1",
            "plan_sha256": PLAN_SHA,
            "base_commit": BASE_COMMIT,
            "goal_digest": GOAL_DIGEST,
            "acceptance_criteria": ["criterion"],
            "non_goals": [],
            "write_set": ["a.py", " b.py "],
            "execution_roster_intent": {
                "declared_by": "operator",
                "preferred_profiles": ["p1"],
                "cost_preference": None,
                "notes": "n",
            },
        }
        normalized = normalize_semantic_anchor(raw)
        self.assertEqual(normalized["write_set"], ["a.py", "b.py"])
        self.assertEqual(normalized["execution_roster_intent"]["declared_by"],
                         "operator")
        legacy = normalize_semantic_anchor({
            key: value for key, value in raw.items()
            if key not in ("write_set", "execution_roster_intent")
        })
        self.assertNotIn("write_set", legacy)
        for bad in (
            {"write_set": [""]},
            {"execution_roster_intent": {"declared_by": "agent"}},
            {"execution_roster_intent": {"declared_by": "owner",
                                         "preferred_profiles": "p1"}},
        ):
            invalid = copy.deepcopy(raw)
            invalid.update(bad)
            with self.assertRaises(PlanCrossReviewPolicyError):
                normalize_semantic_anchor(invalid)

    def test_engine_freeze_forwards_write_set_and_roster(self):
        ledger = self.base / "ledger.json"
        frozen = freeze_plan_candidate(
            ledger,
            plan_id="plan-1",
            plan_sha256=PLAN_SHA,
            base_commit=BASE_COMMIT,
            goal_digest=GOAL_DIGEST,
            acceptance_criteria=["c1"],
            required_seats=["REV-1", "REV-2"],
            tainted_families=["author-family"],
            write_set=["synodx/x.py"],
            execution_roster_intent={
                "declared_by": "system",
                "preferred_profiles": ["exec"],
                "cost_preference": "cheap",
                "notes": None,
            },
            now_ts=100,
        )
        self.assertEqual(frozen["anchor"]["write_set"],
                         ["synodx/x.py"])
        self.assertEqual(
            frozen["anchor"]["execution_roster_intent"]["declared_by"],
            "system")


class SemanticPolicyTests(unittest.TestCase):
    def test_normalize_execution_anchor_and_digest(self):
        anchor = normalize_execution_anchor(_anchor_data())
        body = {key: value for key, value in anchor.items()
                if key != "execution_anchor_digest"}
        self.assertEqual(anchor["execution_anchor_digest"],
                         canonical_digest(body))
        self.assertEqual(anchor["schema"], "execution-anchor/1")
        self.assertIsNone(anchor["superseded_by"])
        bad_values = [
            _anchor_data(plan_sha256="short"),
            _anchor_data(base_commit="short"),
            _anchor_data(write_set=[""]),
            _anchor_data(execution_roster_intent={"declared_by": "robot"}),
            _anchor_data(anchor_id=""),
        ]
        for raw in bad_values:
            with self.assertRaises(SemanticCheckpointPolicyError):
                normalize_execution_anchor(raw)

    def test_normalize_semantic_checkpoint_validation(self):
        anchor = normalize_execution_anchor(_anchor_data())
        checkpoint = normalize_semantic_checkpoint(_checkpoint_data(anchor))
        self.assertEqual(checkpoint["schema"], "semantic-checkpoint/1")
        self.assertEqual(checkpoint["satisfied_criteria"][0]["criterion"],
                         "tests pass")
        for bad in (
            {"satisfied_criteria": [{"criterion": "x"}]},
            {"satisfied_criteria": [{"evidence_ref": "y"}]},
            {"open_gaps": "not-list"},
            {"open_findings": 3},
            {"failed_fingerprints": [""]},
            {"verified_at": None},
        ):
            raw = _checkpoint_data(anchor)
            raw.update(bad)
            with self.assertRaises(SemanticCheckpointPolicyError):
                normalize_semantic_checkpoint(raw)

    def test_evaluate_convergence_drift_stall_and_progress(self):
        anchor = normalize_execution_anchor(_anchor_data())
        base = normalize_semantic_checkpoint(_checkpoint_data(anchor))
        progressing = [
            dict(base, open_gaps=["g1", "g2"]),
            dict(base, open_gaps=["g1"]),
        ]
        result = evaluate_convergence(
            progressing,
            expected_anchor_digest=base["execution_anchor_digest"])
        self.assertEqual(result["status"], "progressing")
        self.assertFalse(result["stalled"])
        self.assertFalse(result["semantic_drift_detected"])
        drift = evaluate_convergence(
            progressing,
            expected_anchor_digest="f" * 64)
        self.assertEqual(drift["status"], "semantic_drift_detected")
        self.assertTrue(drift["semantic_drift_detected"])
        stall_fp = evaluate_convergence([
            dict(base, failed_fingerprints=["fp-1"], open_gaps=["g1", "g2"]),
            dict(base, failed_fingerprints=["fp-1"], open_gaps=["g1"]),
        ])
        self.assertEqual(stall_fp["status"], "stalled")
        self.assertTrue(stall_fp["stalled"])
        stall_gaps = evaluate_convergence([
            dict(base, open_gaps=["g1"]),
            dict(base, open_gaps=["g1"]),
            dict(base, open_gaps=["g1"]),
        ])
        self.assertTrue(stall_gaps["stalled"])
        self.assertEqual(stall_gaps["status"], "stalled")

    def test_handoff_envelope_bounded_manifest_and_fail_closed(self):
        anchor = normalize_execution_anchor(_anchor_data())
        checkpoint = normalize_semantic_checkpoint(_checkpoint_data(
            anchor,
            open_findings=[{"finding_id": "F1", "detail": "small"}],
            open_gaps=["gap-1"],
        ))
        envelope = build_checkpoint_handoff_envelope(anchor, checkpoint)
        text = json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
        self.assertLessEqual(len(text.encode("utf-8")),
                             MAX_HANDOFF_ENVELOPE_BYTES)
        self.assertEqual(envelope["anchor_id"], anchor["anchor_id"])
        self.assertEqual(envelope["execution_anchor_digest"],
                         anchor["execution_anchor_digest"])
        self.assertEqual(envelope["plan_anchor_digest"],
                         anchor["plan_anchor_digest"])
        self.assertEqual(envelope["execution_roster_intent"],
                         anchor["execution_roster_intent"])
        self.assertEqual(envelope["open_finding_ids"], ["F1"])
        huge = [{"finding_id": f"F{i}", "detail": "x" * 200}
                for i in range(100)]
        bulky = normalize_semantic_checkpoint(
            _checkpoint_data(anchor, open_findings=huge))
        with self.assertRaises(SemanticCheckpointPolicyError) as caught:
            build_checkpoint_handoff_envelope(anchor, bulky)
        self.assertEqual(caught.exception.code,
                         "handoff_envelope_exceeds_limit")
        manifest_ref = {
            "ref": "manifests/checkpoint-1.json",
            "sha256": "d" * 64,
            "open_finding_ids": [item["finding_id"] for item in huge],
        }
        reduced = build_checkpoint_handoff_envelope(
            anchor, bulky, external_manifest_ref=manifest_ref)
        reduced_text = json.dumps(reduced, sort_keys=True,
                                  separators=(",", ":"), ensure_ascii=False)
        self.assertLessEqual(len(reduced_text.encode("utf-8")),
                             MAX_HANDOFF_ENVELOPE_BYTES)
        self.assertEqual(reduced["external_manifest_ref"], manifest_ref)
        self.assertEqual(reduced["execution_anchor_digest"],
                         anchor["execution_anchor_digest"])
        self.assertEqual(reduced["execution_roster_intent"],
                         anchor["execution_roster_intent"])
        self.assertEqual(reduced["open_finding_ids"],
                         manifest_ref["open_finding_ids"])
        with self.assertRaises(SemanticCheckpointPolicyError) as too_small:
            build_checkpoint_handoff_envelope(
                anchor, bulky, max_bytes=10,
                external_manifest_ref=manifest_ref)
        self.assertEqual(too_small.exception.code,
                         "handoff_envelope_exceeds_limit")

    def test_handoff_envelope_recent_failed_fingerprints_inline_and_manifest(self):
        anchor = normalize_execution_anchor(_anchor_data())
        long_fp = "x" * 80
        checkpoint = normalize_semantic_checkpoint(_checkpoint_data(
            anchor,
            failed_fingerprints=["fp-1", "fp-2", "fp-2", long_fp,
                                 "fp-4", "fp-5", "fp-6"],
            open_gaps=["gap-1"],
        ))
        envelope = build_checkpoint_handoff_envelope(anchor, checkpoint)
        self.assertEqual(envelope["failed_fingerprints"], [
            "fp-2", "x" * 64, "fp-4", "fp-5", "fp-6"])
        self.assertTrue(all(
            len(item) <= 64 for item in envelope["failed_fingerprints"]))
        override = build_checkpoint_handoff_envelope(
            anchor, checkpoint,
            recent_failed_fingerprints=["new-a", "new-b", "new-a"])
        self.assertEqual(override["failed_fingerprints"], ["new-b", "new-a"])
        self.assertEqual(override["open_gaps"], ["gap-1"])
        huge = [{"finding_id": f"F{i}", "detail": "y" * 300}
                for i in range(80)]
        bulky = normalize_semantic_checkpoint(_checkpoint_data(
            anchor, open_findings=huge, open_gaps=["gap-big"],
            failed_fingerprints=[f"fp-{i}" for i in range(10)]))
        manifest_ref = {
            "ref": "manifests/cp.json", "sha256": "d" * 64,
            "open_finding_ids": [item["finding_id"] for item in huge]}
        reduced = build_checkpoint_handoff_envelope(
            anchor, bulky, external_manifest_ref=manifest_ref,
            recent_failed_fingerprints=[f"recent-{i}" for i in range(8)])
        self.assertEqual(reduced["failed_fingerprints"], [
            "recent-3", "recent-4", "recent-5", "recent-6", "recent-7"])
        self.assertEqual(reduced["open_findings"], manifest_ref)
        self.assertEqual(reduced["open_gaps"], manifest_ref)
        text = json.dumps(reduced, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False)
        self.assertLessEqual(len(text.encode("utf-8")),
                             MAX_HANDOFF_ENVELOPE_BYTES)
        with self.assertRaises(SemanticCheckpointPolicyError) as missing:
            build_checkpoint_handoff_envelope(anchor, bulky)
        self.assertEqual(missing.exception.code,
                         "handoff_envelope_exceeds_limit")


class StoreSemanticPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()

    def test_freeze_anchor_verifies_receipt_and_rejects_invalid(self):
        receipt = _receipt(_plan_anchor_digest())
        stored = freeze_execution_anchor(
            self.root, _anchor_data(receipt=receipt),
            approval_receipt=receipt)
        self.assertEqual(stored["anchor_id"], "ea-1")
        self.assertEqual(read_execution_anchor(self.root, "ea-1"), stored)
        self.assertEqual(list_execution_anchors(self.root), [stored])
        self.assertFalse((self.root / "state.json").exists())
        self.assertFalse((self.root / ".synodx" / "state.json").exists())
        tampered = dict(receipt)
        tampered["receipt_digest"] = "0" * 64
        with self.assertRaises(ProjectSemanticStoreError) as bad_digest:
            freeze_execution_anchor(
                self.root, _anchor_data(anchor_id="ea-2", receipt=tampered),
                approval_receipt=tampered)
        self.assertEqual(bad_digest.exception.code, "plan_receipt_mismatch")
        wrong_anchor = _anchor_data(
            anchor_id="ea-3", receipt=receipt,
            plan_anchor_digest="9" * 64)
        with self.assertRaises(ProjectSemanticStoreError) as mismatch:
            freeze_execution_anchor(
                self.root, wrong_anchor, approval_receipt=receipt)
        self.assertEqual(mismatch.exception.code, "plan_receipt_mismatch")
        superseded_body = dict(receipt)
        superseded_body.pop("receipt_digest")
        superseded_body["superseded_by"] = "plan-2"
        superseded_body["receipt_digest"] = canonical_digest(superseded_body)
        with self.assertRaises(ProjectSemanticStoreError) as superseded:
            freeze_execution_anchor(
                self.root,
                _anchor_data(anchor_id="ea-4", receipt=superseded_body),
                approval_receipt=superseded_body)
        self.assertEqual(superseded.exception.code, "plan_receipt_mismatch")
        with self.assertRaises(SemanticCheckpointPolicyError):
            freeze_execution_anchor(
                self.root,
                _anchor_data(
                    anchor_id="ea-5",
                    execution_roster_intent={"declared_by": "invalid"}))
        with self.assertRaises(SemanticCheckpointPolicyError):
            freeze_execution_anchor(
                self.root, _anchor_data(anchor_id="ea-6"),
                owner_supplement_intent={"declared_by": "invalid"})

    def test_record_checkpoint_anchor_checks_superseding_and_projection(self):
        anchor = normalize_execution_anchor(_anchor_data())
        fresh = resolve_project_store(self.root)
        ensure_project_store_initialized(fresh)
        self.assertNotIn("semantic_anchors_count",
                         build_projection(fresh.read())["current"])
        freeze_execution_anchor(self.root, _anchor_data())
        checkpoint = record_semantic_checkpoint(
            self.root, _checkpoint_data(anchor))
        self.assertEqual(read_latest_semantic_checkpoint(self.root),
                         checkpoint)
        self.assertEqual(list_semantic_checkpoints(self.root, anchor_id="ea-1"),
                         [checkpoint])
        with self.assertRaises(ProjectSemanticStoreError) as missing:
            record_semantic_checkpoint(
                self.root,
                _checkpoint_data(anchor, checkpoint_id="cp-x",
                                 anchor_id="missing"))
        self.assertEqual(missing.exception.code, "execution_anchor_not_found")
        with self.assertRaises(ProjectSemanticStoreError) as digest:
            record_semantic_checkpoint(
                self.root,
                _checkpoint_data(anchor, checkpoint_id="cp-y",
                                 execution_anchor_digest="e" * 64))
        self.assertEqual(digest.exception.code, "plan_receipt_mismatch")
        second = normalize_execution_anchor(_anchor_data(anchor_id="ea-2"))
        freeze_execution_anchor(self.root, _anchor_data(anchor_id="ea-2"))
        self.assertEqual(
            read_execution_anchor(self.root, "ea-1")["superseded_by"], "ea-2")
        with self.assertRaises(ProjectSemanticStoreError) as superseded:
            record_semantic_checkpoint(
                self.root, _checkpoint_data(anchor, checkpoint_id="cp-z"))
        self.assertEqual(superseded.exception.code,
                         "execution_anchor_superseded")
        second_checkpoint = record_semantic_checkpoint(
            self.root, _checkpoint_data(second, checkpoint_id="cp-2"))
        store = resolve_project_store(self.root)
        projection = build_projection(store.read())["current"]
        self.assertEqual(projection["semantic_anchors_count"], 2)
        self.assertEqual(projection["latest_semantic_checkpoint_id"], "cp-2")
        self.assertEqual(projection["pending_rotation_intents_count"], 0)
        self.assertEqual(second_checkpoint["checkpoint_id"], "cp-2")

    def test_rotation_intent_stage_transitions_and_idempotency(self):
        with self.assertRaises(ProjectSemanticStoreError) as uninit:
            advance_rotation_intent_stage(self.root, "r-1", "ledger_marked")
        self.assertEqual(uninit.exception.code, "project_store_uninitialized")
        self.assertEqual(list(self.root.rglob("*")), [])
        intent = commit_rotation_intent(
            self.root, {"rotation_id": "r-1", "anchor_id": "ea-1"})
        self.assertEqual(intent["schema"], "rotation-intent/1")
        self.assertEqual(intent["stage"], "committed")
        store = resolve_project_store(self.root)
        rev = store.read()["revision"]
        replay = commit_rotation_intent(
            self.root, {"rotation_id": "r-1", "anchor_id": "ea-1"})
        self.assertEqual(replay, intent)
        self.assertEqual(store.read()["revision"], rev)
        pending = list_pending_rotation_intents(self.root)
        self.assertEqual([item["rotation_id"] for item in pending], ["r-1"])
        with self.assertRaises(ProjectSemanticStoreError) as invalid:
            advance_rotation_intent_stage(self.root, "r-1", "completed")
        self.assertEqual(invalid.exception.code, "invalid_rotation_transition")
        marked = advance_rotation_intent_stage(
            self.root, "r-1", "ledger_marked", metadata={"k": 1})
        self.assertEqual(marked["stage"], "ledger_marked")
        self.assertEqual(marked["metadata"], {"k": 1})
        rev = store.read()["revision"]
        same = advance_rotation_intent_stage(
            self.root, "r-1", "ledger_marked", metadata={"k": 1})
        self.assertEqual(same, marked)
        self.assertEqual(store.read()["revision"], rev)
        advance_rotation_intent_stage(self.root, "r-1", "turn_enqueued")
        completed = advance_rotation_intent_stage(self.root, "r-1", "completed")
        self.assertEqual(completed["stage"], "completed")
        self.assertEqual(list_pending_rotation_intents(self.root), [])
        self.assertEqual(read_rotation_intent(self.root, "r-1"), completed)
        commit_rotation_intent(self.root, {"rotation_id": "r-2"})
        aborted = advance_rotation_intent_stage(
            self.root, "r-2", "aborted_conflict")
        self.assertEqual(aborted["stage"], "aborted_conflict")
        commit_rotation_intent(self.root, {"rotation_id": "r-3"})
        with self.assertRaises(ProjectSemanticStoreError) as missing:
            advance_rotation_intent_stage(self.root, "missing", "ledger_marked")
        self.assertEqual(missing.exception.code, "invalid_rotation_transition")
        with self.assertRaises(ProjectSemanticStoreError) as bad_stage:
            advance_rotation_intent_stage(self.root, "r-3", "bogus")
        self.assertEqual(bad_stage.exception.code, "invalid_rotation_transition")

    def test_rotation_intent_conflict_uses_dedicated_code(self):
        commit_rotation_intent(
            self.root, {"rotation_id": "r-conflict", "anchor_id": "ea-1"})
        with self.assertRaises(ProjectSemanticStoreError) as conflict:
            commit_rotation_intent(
                self.root, {"rotation_id": "r-conflict", "anchor_id": "ea-2"})
        self.assertEqual(conflict.exception.code, "rotation_intent_conflict")
        self.assertEqual(str(conflict.exception), "rotation_intent_conflict")
        with self.assertRaises(ProjectSemanticStoreError) as stage_error:
            advance_rotation_intent_stage(
                self.root, "r-conflict", "completed")
        self.assertEqual(stage_error.exception.code,
                         "invalid_rotation_transition")

    def test_rotation_activation_zero_create_and_state_table(self):
        missing = self.root / "missing"
        missing.mkdir()
        disabled = sync_rotation_activation(
            missing, project_id="project-1", enabled=False)
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(list(missing.rglob("*")), [])
        ineligible = sync_rotation_activation(
            missing, project_id="project-1", enabled=True)
        self.assertEqual(ineligible["status"], "ineligible")
        self.assertEqual(ineligible["reason"], "store_uninitialized")
        self.assertEqual(list(missing.rglob("*")), [])
        store = resolve_project_store(self.root)
        ensure_project_store_initialized(store)
        rev = store.read()["revision"]
        first = sync_rotation_activation(
            self.root, project_id="project-1", enabled=False)
        self.assertEqual(first["status"], "disabled")
        self.assertEqual(store.read()["revision"], rev)
        self.assertIsNone(read_rotation_activation(self.root))
        enabled = sync_rotation_activation(
            self.root, project_id="project-1", enabled=True)
        self.assertEqual(enabled["status"], "ineligible")
        self.assertEqual(enabled["reason"], "activation_baseline_recorded")
        self.assertEqual(enabled["baseline_count"], 0)
        marker = read_rotation_activation(self.root)
        self.assertEqual(marker, {
            "enabled": True, "project_id": "project-1", "baseline_count": 0})
        rev_after_enable = store.read()["revision"]
        self.assertEqual(rev_after_enable, rev + 1)
        eligible = sync_rotation_activation(
            self.root, project_id="project-1", enabled=True)
        self.assertEqual(eligible["status"], "eligible")
        self.assertEqual(eligible["baseline_count"], 0)
        self.assertEqual(store.read()["revision"], rev_after_enable)
        turned_off = sync_rotation_activation(
            self.root, project_id="project-1", enabled=False)
        self.assertEqual(turned_off["status"], "disabled")
        self.assertIs(read_rotation_activation(self.root)["enabled"], False)
        self.assertEqual(store.read()["revision"], rev_after_enable + 1)
        again_off = sync_rotation_activation(
            self.root, project_id="project-1", enabled=False)
        self.assertEqual(again_off["status"], "disabled")
        self.assertEqual(store.read()["revision"], rev_after_enable + 1)

    def test_rotation_activation_baseline_counts_checkpoints_after_revive(self):
        anchor = freeze_execution_anchor(self.root, _anchor_data())
        record_semantic_checkpoint(
            self.root, _checkpoint_data(anchor, checkpoint_id="cp-baseline"))
        store = resolve_project_store(self.root)
        first = sync_rotation_activation(
            self.root, project_id="project-1", enabled=True)
        self.assertEqual(first["reason"], "activation_baseline_recorded")
        self.assertEqual(first["baseline_count"], 1)
        rev = store.read()["revision"]
        eligible = sync_rotation_activation(
            self.root, project_id="project-1", enabled=True)
        self.assertEqual(eligible["status"], "eligible")
        self.assertEqual(eligible["baseline_count"], 1)
        self.assertEqual(store.read()["revision"], rev)
        sync_rotation_activation(
            self.root, project_id="project-1", enabled=False)
        revived = sync_rotation_activation(
            self.root, project_id="project-1", enabled=True)
        self.assertEqual(revived["status"], "ineligible")
        self.assertEqual(revived["reason"], "activation_baseline_recorded")
        self.assertEqual(revived["baseline_count"], 1)

    def test_rotation_activation_corrupt_fails_closed_without_overwrite(self):
        store = resolve_project_store(self.root)
        ensure_project_store_initialized(store)
        corrupt_markers = [
            "not-a-dict",
            {"enabled": True, "project_id": "other-project",
             "baseline_count": 0},
            {"enabled": True, "project_id": "project-1",
             "baseline_count": 99},
            {"enabled": True, "project_id": "project-1",
             "baseline_count": -1},
            {"enabled": True, "project_id": "project-1",
             "baseline_count": True},
            {"enabled": "yes", "project_id": "project-1",
             "baseline_count": 0},
        ]
        for marker in corrupt_markers:
            with self.subTest(marker=marker):
                store.update(data={"rotation_activation": marker})
                rev = store.read()["revision"]
                for enabled in (True, False):
                    result = sync_rotation_activation(
                        self.root, project_id="project-1", enabled=enabled)
                    self.assertEqual(result["status"], "ineligible")
                    self.assertEqual(result["reason"], "activation_corrupt")
                self.assertEqual(store.read()["revision"], rev)
                if isinstance(marker, dict):
                    self.assertEqual(
                        read_rotation_activation(self.root), marker)
                else:
                    with self.assertRaises(ProjectSemanticStoreError) as bad:
                        read_rotation_activation(self.root)
                    self.assertEqual(bad.exception.code, "activation_corrupt")
        corrupt = self.root / "corrupt"
        (corrupt / ".synodx").mkdir(parents=True)
        db = corrupt / ".synodx" / "state.sqlite"
        db.write_bytes(b"not sqlite")
        result = sync_rotation_activation(
            corrupt, project_id="project-1", enabled=True)
        self.assertEqual(result["status"], "ineligible")
        self.assertEqual(result["reason"], "activation_corrupt")
        self.assertEqual(db.read_bytes(), b"not sqlite")

    def test_rotation_activation_explicit_null_fails_closed_without_overwrite(self):
        store = resolve_project_store(self.root)
        ensure_project_store_initialized(store)
        store.update(data={"rotation_activation": None})
        rev = store.read()["revision"]
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                result = sync_rotation_activation(
                    self.root, project_id="project-1", enabled=enabled)
                self.assertEqual(result["status"], "ineligible")
                self.assertEqual(result["reason"], "activation_corrupt")
                self.assertFalse(result["eligible"])
                self.assertEqual(store.read()["revision"], rev)
                data = store.read()["data"]
                self.assertIn("rotation_activation", data)
                self.assertIsNone(data["rotation_activation"])
        with self.assertRaises(ProjectSemanticStoreError) as corrupt:
            read_rotation_activation(self.root)
        self.assertEqual(corrupt.exception.code, "activation_corrupt")
        self.assertEqual(str(corrupt.exception), "activation_corrupt")


if __name__ == "__main__":
    unittest.main()
