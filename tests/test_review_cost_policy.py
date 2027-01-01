"""Review scheduling, cost ceilings and checkpoint integrity. No external executors."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import patch

from synodx.interfaces.cli import dispatch_review_metadata as meta
from synodx.interfaces.cli.dispatch_working_tree_scope import filter_routine_s1_spillover_models
from synodx.orchestration.dispatch.working_tree_audit import canonical_working_tree_run_dir
from synodx.orchestration.pipeline import frontier_review as frontier
from synodx.orchestration.pipeline.stage_state import run_feature_steps
from synodx.policy.plan_review.routine_review_scope_policy import resolve_effective_review_scope
from synodx.storage.ledgers.store_locked_json import canonical_digest


def guarded():
    return dict(enabled=True, milestone_enabled=True, prevent_routine_s1_spillover=True,
                max_write_set_files=8, milestone_max_write_set_files=24,
                min_formal_seats=1, milestone_min_formal_seats=1,
                audit_role_min_tiers={"REVIEW": "tier_s2", "SUP": "tier_s2"})


def wp(name, stage="phase"):
    return dict(wp_id=name, stage_id=stage, declared_write_set=[name + ".py"], needs=[],
                task_markdown="implement " + name, verifier_id="unit")


class CostPolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        from synodx.policy.config.layered_config_manager import load_effective_config
        defaults = load_effective_config(self.root, global_config_path=self.root / "empty.json")["effective"]
        self.cfg = dict(defaults, routine_package_review_policy=guarded(), project_id="scope",
                        audit_quorum_shortage_strategy="advisory_plus_1r1s", tier_taxonomy_version=2)

    def test_unbound_label_cannot_promote_ordinary_or_hide_core(self):
        for path, expected in [("lib.py", "ordinary"), ("docs/guide.md", "local_docs"),
                               ("synodx/interfaces/cli/dispatch_working_tree_runner.py", "integration_required")]:
            args = SimpleNamespace(review_scope="milestone", _review_scope_explicit=True)
            meta.bind_tree_policy(self.root, args, self.cfg, [path])
            scope = resolve_effective_review_scope(self.cfg, requested_scope=args.review_scope,
                                                   raw_write_set=[path], core_gate_files=meta.CORE_GATE_FILES)
            self.assertEqual(meta.audit_disposition(args, self.cfg, [path], scope, None), expected)
            if expected != "integration_required":
                self.assertEqual(scope["effective_scope"], "routine")
        args = SimpleNamespace(review_scope="milestone", task_trait="architecture")
        meta.bind_tree_policy(self.root, args, self.cfg, ["docs/guide.md"])
        self.assertEqual(args.review_scope, "major")

    def test_free_and_paid_s1_excluded_by_guard(self):
        models = [dict(pool="demo", model_id=name, capability_tier=tier, tier_taxonomy_version=2)
                  for name, tier in (("free", "tier_s1"), ("paid", "tier_s1"), ("other", "tier_s2"))]
        self.cfg["model_credit_multipliers"] = {"free": 0, "paid": 1}
        self.assertEqual(filter_routine_s1_spillover_models(models, {}, self.cfg), models[2:])

    def call(self, callback, prompt="test", author="writer", key="task"):
        args = SimpleNamespace(wp_id=key, slice_id="slice")
        scope = dict(effective_scope="routine")
        anchor = dict(working_tree_sha256="d" * 64, write_set=["a.py"])
        return meta.run_budgeted_review(self.root, args, self.cfg, [author], anchor,
                                        scope, None, prompt, lambda: callback(args, anchor))

    def test_parallel_duplicates_and_cold_start_recovery(self):
        entered, release = threading.Event(), threading.Event()

        def before_dispatch(args, anchor):
            entered.set()
            release.wait(15)
            raise ValueError("preflight")

        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.call, before_dispatch)
            try:
                self.assertTrue(entered.wait(10))
                held, code = self.call(lambda *_: self.fail("duplicate dispatch"))
                self.assertEqual((code, held["code"]), (1, "review_in_progress"))
            finally:
                release.set()
            with self.assertRaisesRegex(ValueError, "preflight"):
                job.result()
        result, _ = self.call(lambda *_: ({"seats": [{"process_spawned": False}]}, 1))
        self.assertEqual(result["seats"], [{"process_spawned": False}])

    def test_started_but_incomplete_is_never_relaunched(self):
        def crash(args, anchor):
            path = canonical_working_tree_run_dir(self.root, args.wp_id, run_id=args._reserved_run_id)
            path.mkdir(parents=True)
            raise RuntimeError("worker stopped")
        with self.assertRaisesRegex(RuntimeError, "worker stopped"):
            self.call(crash)
        held, code = self.call(lambda *_: self.fail("unsafe replay"))
        self.assertEqual((code, held["code"]), (1, "review_interrupted"))

    def test_same_anchor_reuses_only_verified_identical_receipt(self):
        def run(args, anchor):
            return dict(status="passed", formal_quorum_satisfied=True, working_tree_drifted=False,
                        all_passed=True, working_tree_anchor=anchor, run_id=args._reserved_run_id,
                        seats=[{"process_spawned": True}]), 0
        def duplicate(*args):
            self.fail("duplicate dispatch")
        first, _ = self.call(run)
        with patch("synodx.orchestration.sessions.handshake_evidence_verifier.verify_review_receipt_file",
                   return_value={"all_passed": True}) as verify:
            same, code = self.call(duplicate)
            self.assertEqual((same, code), (first, 0))
            verify.assert_called_once()
            for changed in (dict(author="another"), dict(key="renamed"), dict(prompt="other")):
                self.assertEqual(self.call(duplicate, **changed)[1], 1)
        self.assertNotEqual(self.call(duplicate)[1], 0)

    def test_groups_respect_stage_risk_and_transport(self):
        items = [(wp("a"), 0), (wp("b"), 0), (wp("c"), 0), (wp("d", "next"), 0)]
        sizes = {"a": 30, "b": 30, "c": 70, "d": 10}
        groups = list(frontier.partition_reviews(items, guarded(), sizes, max_bytes=100))
        self.assertEqual([len(g) for g in groups], [2, 1, 1])
        groups = list(frontier.partition_reviews(items[:2], guarded(), sizes, major={"b"}))
        self.assertEqual([len(g) for g in groups], [1, 1])

    def test_batch_only_reexecutes_named_repair_and_preserves_siblings(self):
        calls, groups = [], []
        def invoke(item, action, revision):
            calls.append((item["wp_id"], action, revision))
            return {"status": "verified"}
        def review(items):
            groups.append({item["wp_id"]: rev for item, rev in items})
            if len(groups) == 1:
                return {"a": {"status": "repair"}}
            return {item["wp_id"]: {"status": "accepted"} for item, _ in items}
        args = dict(path=self.root / "steps.json", identity=canonical_digest("i"), max_repairs=1,
                    max_workers=2, invoke=invoke, can_start=lambda: True, review_batch=review)
        tasks = [wp("a"), wp("b")]
        result = run_feature_steps(tasks, **args)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(groups, [{"a": 0, "b": 0}, {"a": 1, "b": 0}])
        self.assertCountEqual(calls, [("a","execute",0),("b","execute",0),("a","execute",1)])
        self.assertEqual(run_feature_steps(tasks, **args), result)
        self.assertEqual(len(groups), 2)
