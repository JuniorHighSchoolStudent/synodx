"""Real Git checkouts and owner-signed scopes. All model calls are isolated fixture callbacks."""
import json
from pathlib import Path
import unittest

from synodx.orchestration.plan_review import module_authorization as scope
from synodx.orchestration.plan_review.review_trigger import parent_anchor
from synodx.orchestration.pipeline.rolling_feature import compile_frontier
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from tests import test_wave_handoff as fixture
from tests.test_wave_dispatch_cli import _git


class ModuleAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.WaveInheritanceTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.root = self.case.root
        self.before = json.loads(self.case.original)
        self.spec = dict(plan_sha256=self.case.anchor["plan_sha256"], expected_head=self.head(),
                         previous_grant=None, revision_scope="linear", usage_scope="multiple_integrations",
                         modules=[dict(root="src", extensions=[".py"], permissions=["write"])])

    def head(self):
        return scope._head(self.root)

    def grant(self, **values):
        return scope.authorize_modules(self.root, "plan-a", dict(self.spec, **values))

    def test_new_file_and_next_commit_do_not_reopen_parent(self):
        denied, code = self.case.run_wave("fresh", dry=True)
        self.assertNotEqual(code, 0, denied)
        result = self.grant()
        self.assertEqual(self.grant(), result)
        fresh, code = self.case.run_wave("fresh")
        self.assertEqual(code, 0, fresh)
        _git(self.root, "add", "src/fresh.py")
        _git(self.root, "commit", "-m", "stage")
        next_wave, code = self.case.run_wave("next")
        self.assertEqual(code, 0, next_wave)
        self.assertEqual(self.case.calls, ["WP-fresh", "WP-next"])
        ledger = json.loads(self.case.ledger.read_bytes())
        self.assertEqual(ledger["receipts"], self.before["receipts"])
        for field in ("anchor", "r1_submissions", "r2_submissions"):
            self.assertEqual(ledger["plans"]["plan-a"][field], self.before["plans"]["plan-a"][field])
        self.assertEqual(len(ledger["plans"]["plan-a"]["module_authorizations"]), 1)

    def test_modules_validate_new_and_outside_paths(self):
        self.grant()
        grant = parent_anchor(self.root, "plan-a")["module_grant"]
        self.assertEqual(scope.check_paths(self.root, grant, ["src/new/entry.py"]), ("src/new/entry.py",))
        for name in ("src2/x.py", "src/../x.py", "src/.git/x.py", "src/x.sql", "SRC/a.py",
                     "src//test.py", "src/*.py", "src/a.py:bad", "/src/f.py", "src"):
            with self.assertRaises(ValueError, msg=name):
                scope.check_paths(self.root, grant, [name])
        with self.assertRaisesRegex(ValueError, "delete_forbidden"):
            scope.check_paths(self.root, grant, ["src/a.py"], deletes=["src/a.py"])

    def test_revocation_and_compare_and_swap(self):
        r = self.grant()
        with self.assertRaisesRegex(ValueError, "module_grant_changed"):
            self.grant(modules=[])
        self.grant(previous_grant=r["grant_digest"], modules=[])
        with self.assertRaisesRegex(ValueError, "revoked"):
            parent_anchor(self.root, "plan-a")

    def test_receipt_substitution_forbidden(self):
        self.grant()
        record = json.loads(self.case.ledger.read_bytes())["plans"]["plan-a"]
        record["module_authorizations"][0]["grant"]["modules"][0]["root"] = "other"
        with self.assertRaises(ValueError):
            scope.current_grant(self.root, record, self.case.cfg)

    def test_single_use_resists_new_slice_id(self):
        self.grant(usage_scope="single_integration")
        first, _ = self.case.run_wave("one")
        self.assertTrue(first["applied"], first)
        with self.assertRaises(DispatchProfileError):
            self.case.run_wave("two")
        self.assertEqual(self.case.calls, ["WP-one"])

    def test_revocation_before_harvest_never_writes(self):
        r = self.grant()
        def execute(args):
            outcome = self.case.execute(args)
            self.grant(previous_grant=r["grant_digest"], modules=[])
            return outcome
        try:
            result, code = self.case.run_wave("fresh", execute=execute)
        except (ValueError, DispatchProfileError):
            code = 1
        self.assertNotEqual(code, 0)
        self.assertFalse((self.root / "src/fresh.py").exists())

    def test_fixed_head_is_independent_of_count(self):
        self.grant(revision_scope="exact_head")
        one, code = self.case.run_wave("one")
        self.assertEqual(code, 0, one)
        two, code = self.case.run_wave("two")
        self.assertEqual(code, 0, two)
        _git(self.root,"add","src/one.py")
        _git(self.root,"commit","-m","stage")
        denied, code = self.case.run_wave("three", dry=True)
        self.assertNotEqual(code, 0, denied)

    def test_planner_proposes_paths_with_empty_inventory(self):
        req = dict(observation={"gaps":["need code"]}, round=1, slots=2, eligible_paths=[],
                   reserved_paths=["src/pending.py"], verifiers=["unit"], modules=self.spec["modules"],
                   plan_sha256=self.spec["plan_sha256"])
        items = [dict(gap=0, paths=[path], verifier_id="unit", task="test")
                 for path in ("src/new.py","src/pending.py")]
        packages, rejected = compile_frontier({"packages":items}, req)
        self.assertEqual([w["declared_write_set"] for w in packages], [["src/new.py"]])
        self.assertEqual(rejected, ["feature_path_ineligible"])

    def test_new_parent_has_no_frozen_file_list(self):
        from unittest.mock import patch
        from tests.test_plan_shortage import runner
        from synodx.orchestration.plan_review.review_trigger import parent_anchor

        original = runner.run_automated_plan_cross_review
        def without_files(*args, **kwargs):
            kwargs.pop("write_set")
            kwargs["acceptance_criteria"] = ["behavior verified"]
            return original(*args, **kwargs)

        second = fixture.WaveInheritanceTests()
        self.addCleanup(second.doCleanups)
        with patch.object(runner, "run_automated_plan_cross_review", side_effect=without_files):
            second.setUp()
        self.assertNotIn("write_set", second.anchor)
        spec = dict(self.spec, expected_head=scope._head(second.root), plan_sha256=second.anchor["plan_sha256"])
        before = json.loads(second.original)
        scope.authorize_modules(second.root, "plan-a", spec)
        current = parent_anchor(second.root, "plan-a")
        self.assertNotIn("write_set", current)
        receipt, status = second.run_wave("never-declared")
        self.assertEqual(status, 0, receipt)
        after = json.loads(second.ledger.read_bytes())
        self.assertEqual(before["receipts"], after["receipts"])

    def test_delete_denied_at_publication(self):
        def remove(args):
            outcome = self.case.execute(args)
            (Path(args.work_workspace) / args.write_set[0]).unlink()
            return outcome
        path = self.root / "src/existing.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text("original", encoding="utf8")
        self.grant()
        with self.assertRaisesRegex(DispatchProfileError, "module_delete_forbidden"):
            self.case.run_wave("existing", execute=remove)
        self.assertEqual(path.read_text(encoding="utf8"),"original")

    def test_invalid_root_and_scope_never_reach_model(self):
        for root in ["", ".", "../src", ".git", "src/*", "C:/src", "src/.git"]:
            with self.assertRaises(ValueError):
                self.grant(modules=[dict(root=root, extensions=[".py"], permissions=["write"])])
        self.assertEqual(self.original_bytes(), self.case.original)
        self.assertFalse(self.case.calls)

    def original_bytes(self):
        return self.case.ledger.read_bytes()

    def test_repaired_stage_needs_independent_current_milestone(self):
        from unittest.mock import Mock
        barrier = Mock(root=self.root, head=self.head())
        wp = dict(wp_id="only", declared_write_set=["src/item.py"])
        barrier._load.return_value = {"revision": 1, "anchor": {"head_commit": self.head()}}
        barrier._anchor.return_value = {"head_commit": self.head()}
        barrier._metadata.return_value = {"kind":"implementation","stage_id":"stage-one"}
        proof = self.ledger_path_for_test()
        barrier._path.return_value = proof
        self.assertFalse(scope.reconcile_reviewed_repair(barrier, wp, 1, "wave_wp_stop_unproven"))
        self.assertFalse(scope.reconcile_reviewed_repair(barrier, wp, 1, "feature_changes_requested"))
        proof.write_text('{"review_scope":"routine","status":"passed"}', encoding="utf8")
        self.assertFalse(scope.reconcile_reviewed_repair(barrier, wp, 1, "feature_changes_requested"))
        barrier._save.assert_not_called()

    def ledger_path_for_test(self):
        return self.case.ledger.parent / "attempt-resolution.json"

    def test_module_repairs_can_use_a_new_file_but_not_a_concurrent_edit(self):
        self.grant()
        anchor = parent_anchor(self.root, "plan-a")
        self.assertTrue(scope.clean_repair(self.root, anchor, ["src/new.py"], None))
        path = self.root / "src" / "new.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text("in flight", encoding="utf8")
        self.assertFalse(scope.clean_repair(self.root, anchor, ["src/new.py"], None))

    def test_rejects_similar_module_and_nested_repository(self):
        self.grant()
        grant = parent_anchor(self.root, "plan-a")["module_grant"]
        foreign = self.root / "src" / "nested"
        foreign.mkdir(parents=True)
        _git(foreign, "init", "-q")
        with self.assertRaisesRegex(ValueError,"nested_repository_forbidden"):
            scope.check_paths(self.root, grant, ["src/nested/x.py"])

    def test_multiple_grants_and_non_overlapping_paths(self):
        grant = self.grant()
        with self.assertRaisesRegex(ValueError, "overlapping_modules"):
            self.grant(previous_grant=grant["grant_digest"],
                       modules=self.spec["modules"] + [dict(root="src/sub", extensions=[".py"], permissions=["write"])])
        next_grant = self.grant(previous_grant=grant["grant_digest"], modules=[
            dict(root="output", extensions=[".html"], permissions=["write","delete"])])
        self.assertEqual(next_grant["version"], 2)
        current = parent_anchor(self.root, "plan-a")["module_grant"]
        self.assertTrue(scope.covers(current["modules"], "output/ui.html", "delete"))
        self.assertFalse(scope.covers(current["modules"], "src/a.py"))

    def test_compiled_request_distinguishes_permission_from_temporary_conflict(self):
        req = dict(observation={"gaps":["missing"]}, round=1, slots=2, eligible_paths=[],
                   reserved_paths=["src/a.py"], verifiers=["unit"], modules=self.spec["modules"],
                   plan_sha256=self.spec["plan_sha256"])
        items = [dict(gap=0, paths=[path], verifier_id="unit", task="test")
                 for path in ("elsewhere/new.py","src/a.py")]
        packages, rejected = compile_frontier({"packages":items}, req)
        self.assertFalse(packages)
        self.assertEqual(rejected, ["module_scope_exceeded", "feature_path_ineligible"])


    def test_ledger_rollback_cannot_restore_a_revoked_grant_or_legacy_paths(self):
        first = self.grant()
        snapshot = self.case.ledger.read_bytes()
        self.grant(previous_grant=first["grant_digest"], modules=[])
        for raw in (snapshot, self.case.original):
            self.case.ledger.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "module_grant_rollback"):
                parent_anchor(self.root, "plan-a")
            with self.assertRaisesRegex(ValueError, "module_grant_rollback"):
                self.grant()

    def test_reduced_permission_cannot_be_replayed_under_an_older_snapshot(self):
        first = self.grant()
        original = self.case.ledger.read_bytes()
        self.grant(previous_grant=first["grant_digest"],
                   modules=[dict(root="src/sub", extensions=[".py"], permissions=["write"])])
        self.case.ledger.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "module_grant_rollback"):
            self.case.run_wave("b", dry=True)
