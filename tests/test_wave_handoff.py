"""Authoritative parent receipts across two real Git wave integrations with test executors."""
from dataclasses import replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.plan_review.review_trigger import route_work
from tests import test_plan_shortage as fixture, test_wave_dispatch_cli as wave
from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config


class WaveInheritanceTests(unittest.TestCase):
    def setUp(self):
        t = fixture.PlanShortageTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        bind_testcase_owner_key(t, t.ledger.parent)
        self.root, self.ledger = t.root, t.ledger
        cfg = json.loads((t.ledger.parent / "project-config.json").read_bytes())
        cfg.update(require_plan_review=True, routine_package_review_policy=dict(
            enabled=True, milestone_enabled=True, min_formal_seats=1, milestone_min_formal_seats=1,
            routine_code_review_mode="formal", plan_cross_review_mode="on_disagreement"))
        write_active_test_config(self.root, cfg)
        current = fixture._fake_quorum(self.root)
        self.cfg = current["effective"]
        for key in ("effective", "config_view", "policy_digest"):
            t.quorum[key] = current[key]
        t.quorum["shortage_decision"] = replace(t.quorum["shortage_decision"], policy_digest=current["policy_digest"])
        with patch.object(fixture.runner, "allocate_plan_review_quorum", return_value=t.quorum):
            result = fixture.runner.run_automated_plan_cross_review(
                self.root, author_family="author", plan_id="plan-a",
                plan_markdown=fixture._sample_grounded_plan_markdown(),
                acceptance_criteria=["synodx:parent-scope/disjoint-linear-v1"],
                cross_review_mode="always", write_set=["src/a.py", "src/b.py", "src/c.py"], now_ts=1000,
                receipt_output=t.receipt, executor_runner=t.execute)
        self.assertTrue(result["approved"])
        self.original = self.ledger.read_bytes()
        self.anchor = json.loads(self.original)["plans"]["plan-a"]["anchor"]
        self.calls = []

    def execute(self, args):
        self.calls.append(args.wp_id)
        sb = Path(args.work_workspace)
        target = sb / args.write_set[0]
        target.parent.mkdir(exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")
        return dict(status="dispatched", dispatch_id="test-" + args.wp_id,
                    execution=dict(exit_code=0, semantic_state="ok", qualified_stop_proven=True),
                    verification=wave._valid_verification(sb, args.verify_cmd)), 0

    def run_wave(self, name, *, dry=False, execute=None):
        args = wave._manifest_args(self.root, self.root / "manifest.json", dry_run=dry)
        args.slice_id = "stage-" + name
        manifest = dict(schema=wave.WAVE_DISPATCH_MANIFEST_SCHEMA, plan_id="plan-a",
                        plan_anchor_digest=self.anchor["plan_sha256"], work_packages=[
                            dict(wp_id="WP-" + name, declared_write_set=["src/" + name + ".py"],
                                 task_markdown="Edit one file", verify_cmd="python -V")])
        return wave.run_wave_manifest_dispatch(args, manifest_override=manifest, dispatch_fn=execute or self.execute)

    def test_same_parent_new_execution_head_and_fresh_scope(self):
        initial, code = self.run_wave("b", dry=True)
        self.assertEqual(code, 0, initial)
        first, code = self.run_wave("a")
        self.assertTrue(first["applied"], first)
        wave._git(self.root, "add", "src/a.py")
        wave._git(self.root, "commit", "-m", "first independent package")
        second, code = self.run_wave("b")
        self.assertTrue(second["applied"], second)
        before = initial["work_packages"][0]["review_route"]
        route = second["work_packages"][0]["review_route"]
        self.assertEqual(route["review_metadata"]["base_commit"], self.anchor["base_commit"])
        self.assertNotEqual(before["execution_head"], route["execution_head"])
        self.assertNotEqual(before["routing_digest"], route["routing_digest"])
        self.assertEqual(route["parent_receipt_digest"], before["parent_receipt_digest"])
        self.assertEqual(route["review_level"], "L1")
        self.assertEqual(self.calls, ["WP-a", "WP-b"])
        self.assertEqual(self.original, self.ledger.read_bytes())
        hold, code = self.run_wave("a", dry=True)
        self.assertNotEqual(code, 0, hold)
        audit = dict(route["review_metadata"], kind="milestone")
        self.assertEqual(route_work(self.root, self.cfg, audit, ["src/a.py"])["review_level"], "L2")

    def test_no_duplicate_invocation(self):
        first, code = self.run_wave("c")
        self.assertTrue(first["applied"], first)
        with self.assertRaises(DispatchProfileError):
            self.run_wave("c")
        self.assertEqual(self.calls, ["WP-c"])

    def test_head_drift_before_publish_blocks_even_disjoint_write(self):
        def concurrent_change(args):
            result = self.execute(args)
            f = self.root / "other.txt"
            f.write_text("outside", encoding="utf-8")
            wave._git(self.root, "add", "other.txt")
            wave._git(self.root, "commit", "-m", "parallel change")
            return result
        try:
            result, code = self.run_wave("c", execute=concurrent_change)
        except DispatchProfileError:
            pass
        else:
            self.assertNotEqual(code, 0, result)
            self.assertFalse(result["applied"])
        self.assertFalse((self.root / "src/c.py").exists())
        self.assertEqual(self.calls, ["WP-c"])
