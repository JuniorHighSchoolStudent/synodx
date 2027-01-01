"""Rolling execution with a real temporary repository and isolated, deterministic seats."""
import hashlib
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from synodx.interfaces.cli.feature_planning import project_observation
from synodx.orchestration.dispatch.work_dispatch_registration import run_approved_feature
from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
from synodx.orchestration.pipeline import rolling_feature as rf
from synodx.orchestration.scheduler.feature_lifecycle import apply_feature_command
from synodx.runtime.paths import resolve_project_runtime_dir, win_long_path


def evidence(*gaps, fact="start", blocked=()):
    return dict(schema="feature-observation/1", facts=[fact], gaps=list(gaps),
                blocked=list(blocked), satisfied=not (gaps or blocked))


def task(path, gap=0):
    return dict(gap=gap, task="implement " + path, paths=[path], verifier_id="unit")


class RollingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        self.git("-c", "user.name=tester", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "fixture", "--allow-empty")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.runtime = resolve_project_runtime_dir(self.root)
        frozen = self.runtime / "plan-reviews" / "feature" / "frozen-plan.md"
        frozen.parent.mkdir(parents=True)
        frozen.write_bytes(b"support the format actually produced")
        self.plan = dict(schema=rf.ROLLING_SCHEMA, plan_id="feature",
                         plan_sha256=hashlib.sha256(frozen.read_bytes()).hexdigest(),
                         author_family=["owner"], max_workers=2, max_repairs=1, max_rounds=4,
                         acceptance_verifier_id="project")
        self.scope = ["producer", "red", "blue", "parallel"]
        self.anchor = dict(write_set=self.scope, plan_sha256=self.plan["plan_sha256"], base_commit=self.head)
        self.cfg = dict(mode="active", project_id="local", approved_verifiers={"unit": "test"})
        self.directory = self.runtime / "feature-runs" / rf.canonical_digest("feature") / "rolling"
        # TemporaryDirectory cannot unlink unprefixed paths beyond MAX_PATH on Windows.
        self.addCleanup(self.cleanup_receipts)
        self.calls = []
        self.audit_calls = []
        self.stub(rf, "parent_anchor", self.anchor)
        self.stub(rf, "inherits_children", True)
        self.stub(rf, "load_effective_config", {"effective": self.cfg})
        self.stub(rf, "compute_effective_governance_policy_digest", "policy")
        self.stub(rf, "route_work", {"ok": True, "execution_head": self.head})
        self.stub(rf.FeatureWaveBarrier, "_authors", ["worker"])
        from synodx.orchestration.plan_review import review_trigger
        self.route = self.stub(review_trigger, "route_work", {"ok": True, "execution_head": self.head})

    def cleanup_receipts(self):
        if self.directory.is_dir():
            folder = Path(win_long_path(self.directory, always_prefix=True))
            for path in folder.rglob("*.json"):
                path.unlink()

    def stub(self, module, name, value):
        obj = patch.object(module, name, return_value=value)
        self.addCleanup(obj.stop)
        return obj.start()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], text=True)

    def execute(self, args):
        wp, = args["work_packages"]
        path, = wp["declared_write_set"]
        self.calls.append(path)
        (self.root / path).write_text(getattr(self, "color", "red"), encoding="utf8")
        return dict(ok=True, applied=True, exit_code=0, head_commit=self.head,
                    work_packages=[dict(wp_id=wp["wp_id"], qualified_stop_proven=True, ok=True,
                                        review_route=dict(review_metadata=wp["review_metadata"]))])

    def audit(self, args):
        self.audit_calls.append(args["wp_id"])
        return dict(working_tree_anchor=compute_working_tree_anchor(self.root, args["write_set"]),
                    working_tree_drifted=False, formal_quorum_satisfied=True, all_passed=True,
                    review_route=dict(review_metadata=args["review_metadata"]), exit_code=0, status="passed")

    def drive(self, observe, propose, **options):
        return run_approved_feature(self.root, self.plan, options.pop("execute", self.execute),
                                    options.pop("audit", self.audit), observe=observe, propose=propose, **options)

    def branch(self, color):
        self.color = color
        requests = []

        def observe(context):
            if not (self.root / "producer").exists():
                return evidence("generate format")
            actual = (self.root / "producer").read_text(encoding="utf8")
            if not (self.root / actual).exists():
                return evidence("consume generated format", fact=actual)
            return evidence(fact="validated output")

        def propose(request):
            requests.append(request)
            targets = request["observation"]["facts"]
            if targets == ["start"]:
                self.assertFalse(request["accepted"])
                return {"packages": [task("producer")]}
            self.assertEqual(len(self.audit_calls), 1)
            self.assertEqual(request["accepted"][0]["paths"], ["producer"])
            self.assertNotIn("producer", request["eligible_paths"])
            return {"packages": [task(targets[0])]}

        result = self.drive(observe, propose)
        self.assertEqual(result["status"], "accepted")
        self.assertFalse(result["business_accepted"])
        self.assertEqual(self.calls, ["producer", color])
        self.assertEqual(len(requests), 2)
        self.assertEqual(self.drive(observe, propose), result)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.audit_calls), 2)

    def test_red_artifact_selects_red_next(self):
        self.branch("red")

    def test_same_goal_blue_artifact_selects_blue_next(self):
        self.branch("blue")

    def test_parallel_and_bounded_repair(self):
        sync = threading.Barrier(2, timeout=5)
        arrivals = []
        def execute(args):
            result = self.execute(args)
            if len(self.calls) <= 2:
                sync.wait()
            return result

        def check(wp):
            arrivals.append(wp["wp_id"])
            if wp["declared_write_set"] == ["red"] and arrivals.count(wp["wp_id"]) == 1:
                return "repair red"
            return None

        proposal = Mock(return_value={"packages": [task("red"), task("blue")]})
        result = self.drive(lambda r: evidence() if r["accepted"] else evidence("implement"),
                            proposal, execute=execute, check=check)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.calls.count("blue"), 1)
        self.assertEqual(self.calls.count("red"), 2)
        self.assertEqual(proposal.call_count, 1)

    def test_no_progress_stops_even_with_passing_package(self):
        result = self.drive(lambda _: evidence("still missing"), lambda _: {"packages":[task("red")]})
        self.assertEqual(result["code"], "feature_no_progress")
        self.assertEqual(self.calls, ["red"])

    def test_unresolved_goal_is_not_finished_at_budget_limit(self):
        self.plan["max_rounds"] = 1
        result = self.drive(lambda r: evidence("needs work", fact=str(r["round"])),
                            lambda _: {"packages":[task("red")]})
        self.assertEqual(result["code"], "feature_round_limit")

    def test_blocked_never_spends_on_plan(self):
        propose = Mock()
        result = self.drive(lambda _: evidence(blocked=["owner approval"]), propose)
        self.assertEqual(result["code"], "feature_external_blockers")
        propose.assert_not_called()

    def test_planner_cannot_supply_commands_or_self_accept(self):
        result = self.drive(lambda _: evidence("issue"),
                            lambda _: {"packages":[dict(task("red"), verify_cmd="exit 0")]})
        self.assertEqual(result["status"], "hold")
        self.assertEqual(self.calls, [])
        with self.assertRaises(ValueError):
            rf.validate_observation(dict(evidence("gap"), satisfied=True))
        with self.assertRaises(ValueError):
            rf.validate_observation(dict(evidence(), facts=[]))

    def test_ineligible_path_is_not_dispatched_and_does_not_block_sibling(self):
        result = self.drive(lambda r: evidence("issue") if not r["accepted"] else evidence(blocked=["scope"]),
                            lambda _: {"packages":[task("../outside"), task("red")]})
        self.assertEqual(self.calls, ["red"])
        self.assertEqual(result["status"], "hold")

    def test_invalid_verifier_and_unknown_gap(self):
        with self.assertRaises(ValueError):
            rf.compile_frontier({"packages":[task("red", 2)]},
                                dict(observation=evidence("issue"), slots=1, round=1))
        result = self.drive(lambda _: evidence("issue"),
                            lambda _: {"packages":[dict(task("red"),verifier_id="not-registered")]})
        self.assertEqual(result["status"], "hold")
        self.assertFalse(self.calls)

    def test_denied_parent_never_calls_probe_or_model(self):
        rf.route_work.return_value = dict(ok=False, reason="not_authorized")
        probe, plan = Mock(), Mock()
        with self.assertRaisesRegex(ValueError,"not_authorized"):
            self.drive(probe, plan)
        probe.assert_not_called()
        plan.assert_not_called()

    def test_preplanned_packages_not_allowed(self):
        self.plan["stages"] = []
        with self.assertRaises(ValueError):
            self.drive(Mock(), Mock())

    def test_pause_after_planning_resumes_same_frontier(self):
        def propose(request):
            result = apply_feature_command(self.root, task_id="feature", command_id="pause", expected_revision=2,
                                           action="pause", payload={})
            self.assertTrue(result["ok"])
            return dict(packages=[task("blue")])

        first = self.drive(lambda _: evidence("need"), propose)
        self.assertEqual(first["status"], "paused")
        self.assertFalse(self.calls)
        apply_feature_command(self.root, task_id="feature", command_id="resume", expected_revision=3,
                              action="resume", payload={})
        forbidden = Mock(side_effect=AssertionError)
        second = self.drive(lambda _: evidence(), forbidden)
        self.assertEqual(second["status"], "accepted")
        forbidden.assert_not_called()
        self.assertEqual(self.calls, ["blue"])

    def test_crash_while_planning_cannot_reissue_call(self):
        with self.assertRaises(KeyboardInterrupt):
            self.drive(lambda _: evidence("need"), Mock(side_effect=KeyboardInterrupt))
        planner = Mock()
        result = self.drive(Mock(), planner)
        self.assertEqual(result["code"], "feature_planner_interrupted")
        planner.assert_not_called()

    def test_approved_command_requires_evidence_not_exit_zero(self):
        from synodx.interfaces.cli import feature_planning as cli
        self.stub(cli, "load_effective_config", {"effective":self.cfg})
        self.stub(cli, "_run_explicit_verify", (0, 0, 1, "OK", False, True))
        with self.assertRaises(ValueError):
            project_observation(self.root, {"verifier_id":"unit"})

    def test_unpublished_output_can_only_be_repaired_with_stop_and_diagnosis(self):
        def rejected(args):
            wp, = args["work_packages"]
            if self.calls:
                return self.execute(args)
            self.calls.append("rejected")
            code = "ephemeral_worktree_writeset_violation"
            info = dict(wp_id=wp["wp_id"], qualified_stop_proven=True, ok=False, code=code,
                        write_set=wp["declared_write_set"], applied_paths=[], deleted_paths=[],
                        review_route=dict(review_metadata=wp["review_metadata"]))
            return dict(status="failed", ok=False, applied=False, head_commit=self.head, code=code,
                        applied_paths=[], deleted_paths=[], work_packages=[info])
        observe = lambda req: evidence() if req["accepted"] else evidence("fix")
        proposal = Mock(return_value={"packages":[task("red")]})
        first = self.drive(observe, proposal, execute=rejected)
        self.assertEqual(first["status"], "hold")
        self.assertFalse((self.root / "red").exists())
        diagnose = Mock(return_value="Run verification with no side files")
        receipt, = self.directory.glob("*-execution-0.json")
        receipt = Path(win_long_path(receipt))
        raw = receipt.read_bytes()
        item = json.loads(raw)
        item["work_packages"][0]["qualified_stop_proven"] = False
        receipt.write_text(json.dumps(item), encoding="utf8")
        held = self.drive(observe, proposal, execute=rejected, assess_rejection=diagnose)
        self.assertEqual(held["status"], "hold")
        diagnose.assert_not_called()
        receipt.write_bytes(raw)
        final = self.drive(observe, proposal, execute=rejected, assess_rejection=diagnose)
        self.assertEqual(final["status"], "accepted")
        self.assertEqual(self.calls, ["rejected", "red"])
        self.assertEqual(proposal.call_count, 1)
        self.assertEqual(len(self.audit_calls), 1)
        self.assertEqual(receipt.read_bytes(), raw)

    def test_external_blocker_cleared_without_another_confirmation(self):
        proposal = Mock(return_value={"packages":[task("red")]})
        first = self.drive(lambda _: evidence(blocked=["external"]), proposal)
        self.assertEqual(first["status"], "hold")
        second = self.drive(lambda r: evidence() if r["accepted"] else evidence("ready"), proposal)
        self.assertEqual(second["status"], "accepted")
        self.assertEqual(self.calls, ["red"])

    def test_changed_source_during_planning_is_not_dispatched(self):
        def draft(request):
            (self.root / "red").write_text("concurrent owner", encoding="utf8")
            return {"packages": [task("red")]}
        result = self.drive(lambda _: evidence("issue"), draft)
        self.assertEqual(result["code"], "feature_proposal_stale")
        self.assertFalse(self.calls)

    def test_planner_says_done_but_evaluator_disagrees(self):
        result = self.drive(lambda _: evidence("issue"), lambda _: {"packages": []})
        self.assertEqual(result["code"], "feature_no_admissible_work")
        self.assertFalse(result["business_accepted"])

    def test_terminal_evidence_is_bound_to_unchanged_scope(self):
        result = self.drive(lambda _: evidence(), Mock())
        self.assertEqual(result["status"], "accepted")
        (self.root / "red").write_text("new", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "feature_completion_drift"):
            self.drive(lambda _: evidence(), Mock())

    def test_foreign_command_and_original_objective_drift(self):
        from synodx.interfaces.cli import feature_planning as cli
        self.stub(cli, "load_effective_config", {"effective":self.cfg})
        runner = self.stub(cli, "_run_explicit_verify", (0, 0, 1, "", False, True))
        with self.assertRaises(Exception) as caught:
            cli.project_observation(self.root, {"verifier_id":"unregistered"})
        self.assertIn("unknown_approved_verifier", str(caught.exception))
        runner.assert_not_called()
        frozen = self.runtime / "plan-reviews" / "feature" / "frozen-plan.md"
        frozen.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"feature_frozen_plan_drift"):
            self.drive(Mock(),Mock())

    def test_unrelated_failed_vote_cannot_complete_goal(self):
        def failed(args):
            return dict(self.audit(args), formal_quorum_satisfied=False)
        result = self.drive(lambda _: evidence("need"), lambda _: {"packages":[task("red")]}, audit=failed)
        self.assertEqual(result["status"], "hold")
        self.assertEqual(self.calls, ["red"])
        self.assertFalse(result["rounds"][0]["accepted"])

    def test_no_duplicate_after_inflight_crash(self):
        def crash(args):
            raise KeyboardInterrupt
        planner = Mock(return_value={"packages":[task("red")]})
        with self.assertRaises(KeyboardInterrupt):
            self.drive(lambda _: evidence("need"), planner, execute=crash)
        result = self.drive(lambda _: evidence("need"), planner)
        self.assertEqual(result["status"], "hold")
        self.assertEqual(planner.call_count, 1)
        self.assertFalse(self.calls)

    def test_late_stop_proof_requires_exact_attempt_and_new_clean_execution(self):
        stopped = {}
        def isolate(args):
            wp, = args["work_packages"]
            self.calls.append("isolated")
            row = dict(ok=False, wp_id=wp["wp_id"], write_set=wp["declared_write_set"],
                       stop_unproven=True, preserved_sandbox_path="private", applied_paths=[], deleted_paths=[])
            stopped.update(status="worktree_isolated", ok=False, applied=False, applied_paths=[],
                           deleted_paths=[], head_commit=self.head, code="wave_wp_stop_unproven",
                           isolated_lease_id="lease-1", work_packages=[row])
            return stopped
        observe = lambda r: evidence() if r["accepted"] else evidence("missing")
        propose = Mock(return_value={"packages":[task("red")]})
        self.assertEqual(self.drive(observe, propose, execute=isolate)["status"], "hold")
        self.assertEqual(self.drive(observe, propose)["status"], "hold")
        proof = dict(qualified_stop_proven=True, released_lease_id="other", worktree_path="private",
                     receipt=rf.canonical_digest(stopped), attempt_id="attempt")
        resolver = Mock(return_value=proof)
        self.assertEqual(self.drive(observe, propose, resolve_isolation=resolver)["status"], "hold")
        self.assertEqual(self.calls, ["isolated"])
        proof["released_lease_id"] = "lease-1"
        result = self.drive(observe, propose, resolve_isolation=resolver)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.calls, ["isolated", "red"])
        self.assertEqual(propose.call_count, 1)
        self.assertEqual(len(self.audit_calls), 1)


    def test_nested_workspace_keeps_full_receipt_names(self):
        from synodx.storage.ledgers.store_locked_json import canonical_digest
        directory = self.directory / ("n" * max(1, 211 - len(str(self.directory))))
        directory.mkdir(parents=True)
        barrier = rf.FeatureWaveBarrier(self.root, directory, self.plan, self.anchor, None, None)
        wp = dict(wp_id="test")
        label = "review-1-recheck"
        path = barrier._path(wp, label)
        self.assertGreater(len(str(path)), 260)
        self.assertEqual(path.name, canonical_digest("test") + "-review-1-recheck.json")
        barrier._save(wp, label, dict(revision=1))
        self.assertEqual(barrier._load(wp, label), dict(revision=1))

    def enable_modules(self):
        self.anchor["module_grant"] = dict(version=1, modules=[
            dict(root="lib", extensions=[".py"], permissions=["write"])])
        self.stub(rf.scope, "verify_active", None)
        (self.root / "lib").mkdir()
        (self.root / "lib/input.py").write_bytes(b"format = 1\n")
        self.commit_module()

    def commit_module(self):
        self.git("add", ".")
        self.git("-c", "user.name=tester", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "module change")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.route.return_value["execution_head"] = self.head

    @staticmethod
    def packet(name, reads=(), deps=()):
        return dict(task("lib/" + name + ".py"), metadata=dict(read_set=list(reads), depends_on=list(deps)))

    def accepted_branch(self):
        self.enable_modules()
        def observe(ctx):
            paths = {p for item in ctx["accepted"] for p in item["paths"]}
            if "lib/a.py" not in paths:
                return evidence("build")
            return evidence("consume") if "lib/c.py" not in paths else evidence()

        def propose(req):
            if not req["accepted"]:
                return {"packages": [self.packet("a", ["lib/input.py"]), self.packet("b")]}
            return {"packages": [self.packet("c", ["lib/a.py"])]}

        result = self.drive(observe, propose)
        self.assertEqual(result["status"], "accepted", result.get("code"))
        self.assertEqual(len(result["reusable"]), 3)
        self.commit_module()
        return result

    def test_restart_after_group_receipt_rechecks_evidence_without_redispatch(self):
        self.enable_modules()
        self.cfg["routine_package_review_policy"] = dict(enabled=True, prevent_routine_s1_spillover=True,
                                                         milestone_enabled=True)
        save = rf.FeatureWaveBarrier._save
        def crash_after_write(barrier, package, label, record):
            save(barrier, package, label, record)
            if label == "review-0":
                raise SystemExit(17)
        def audit(args):
            return dict(self.audit(args), wp_id=args["wp_id"])
        def observe(ctx):
            return evidence() if ctx["accepted"] else evidence("build")
        with patch.object(rf.FeatureWaveBarrier, "_save", crash_after_write), self.assertRaises(SystemExit):
            self.drive(observe, lambda req: {"packages": [self.packet("a")]}, audit=audit)
        with patch("synodx.orchestration.sessions.handshake_evidence_verifier.verify_review_receipt_file",
                   return_value={"all_passed": True}) as verify:
            result = self.drive(observe, Mock(), audit=audit)
            verify.assert_called_once()
        self.assertEqual(result["status"], "accepted", result)
        self.assertEqual((len(self.calls), len(self.audit_calls)), (1, 1))

    def test_interrupted_batch_without_receipt_is_not_resent(self):
        self.enable_modules()
        self.cfg["routine_package_review_policy"] = dict(enabled=True, prevent_routine_s1_spillover=True,
                                                         milestone_enabled=True)
        def crash(args):
            self.audit_calls.append(args["wp_id"])
            raise SystemExit(19)
        def observe(ctx):
            return evidence("build")
        with self.assertRaises(SystemExit):
            self.drive(observe, lambda req: {"packages": [self.packet("a")]}, audit=crash)
        result = self.drive(observe, Mock(), audit=crash)
        self.assertEqual(result["status"], "hold")
        self.assertEqual((len(self.calls), len(self.audit_calls)), (1, 1))

    def test_task_revision_rejects_other_task_receipt(self):
        from synodx.orchestration.pipeline import frontier_review as frontier
        from synodx.orchestration.plan_review import review_trigger
        self.stub(review_trigger, "parent_anchor", self.anchor)
        self.directory.mkdir(parents=True)
        barrier = rf.FeatureWaveBarrier(self.root, self.directory, self.plan, self.anchor, None, None)
        members = {"a": [1, "digest"]}
        group = dict(wp_id=frontier._group_id("feature", members), stage_id="phase")
        meta = barrier._metadata(group, 1)
        old = barrier._metadata(group, 0)
        record = dict(working_tree_anchor=self.anchor, wp_id=group["wp_id"], slice_id=old["stage_id"], author_families=["worker"],
                      review_route=dict(review_metadata=old))
        barrier._save(group, "candidate", dict(anchor=self.anchor, members=members, revision=1, stage_id="phase", authors=["worker"]))
        def save():
            barrier._save(group, "review-0", record)
            barrier._save(group, "feedback", dict(revision=0, members={"a": [0, "digest"]}, receipt=rf.canonical_digest(record)))
        save()
        with patch.object(frontier, "incremental_context", return_value={"changed": ["producer"]}) as load:
            def lookup():
                return frontier.task_revision_context(self.root, self.cfg, meta, self.anchor, ["worker"])
            self.assertEqual(lookup()["changed"], ["producer"])
            load.assert_called_once_with(self.root, self.cfg, barrier._path(group, "review-0"), self.anchor)
            barrier._save(group, "feedback", dict(revision=0, members={"b": [0, "digest"]}))
            with self.assertRaisesRegex(ValueError, "feature_group_membership_changed"):
                lookup()
            old["task_id"] = "other"
            save()
            with self.assertRaisesRegex(ValueError, "invalid_prior_review"):
                lookup()
            self.assertEqual(load.call_count, 1)

    def test_grouped_frontier_keeps_per_package_evidence(self):
        self.cfg["routine_package_review_policy"] = dict(enabled=True, prevent_routine_s1_spillover=True,
                                                         milestone_enabled=True, milestone_max_write_set_files=24)
        first = self.accepted_branch()
        self.assertEqual(len(self.audit_calls), 2)
        self.assertTrue(self.audit_calls[0].startswith("batch-"))
        self.assertEqual(self.drive(Mock(), Mock()), first)
        self.assertEqual(len(self.calls), 3)

    def test_grouped_checkpoint_rejects_changed_parent_proof(self):
        self.cfg["routine_package_review_policy"] = dict(enabled=True, prevent_routine_s1_spillover=True, milestone_enabled=True)
        self.accepted_branch()
        group_id = self.audit_calls[0]
        folder = Path(win_long_path(self.directory, always_prefix=True))
        path, = folder.rglob(rf.canonical_digest(group_id) + "-accepted.json")
        record = json.loads(path.read_bytes())
        record["package"]["members"].clear()
        path.write_text(json.dumps(record), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "feature_group_evidence_changed"):
            self.drive(Mock(), Mock())
        self.assertEqual(len(self.audit_calls), 2)

    def test_group_feedback_reexecutes_only_the_affected_package(self):
        self.enable_modules()
        self.cfg["routine_package_review_policy"] = dict(enabled=True, prevent_routine_s1_spillover=True, milestone_enabled=True)
        self.stub(rf.FeatureWaveBarrier, "_feedback", "repair lib/b.py")
        def audit(args):
            result = self.audit(args)
            if len(self.audit_calls) == 1:
                result.update(status="changes_requested", all_passed=False, formal_quorum_satisfied=False,
                              seats=[dict(verdict="CHANGES_REQUESTED", voting_weight=1)])
            return result
        result = self.drive(lambda ctx: evidence() if ctx["accepted"] else evidence("build"),
                            lambda req: {"packages": [self.packet("a"), self.packet("b")]}, audit=audit)
        self.assertEqual(result["status"], "accepted", result)
        self.assertCountEqual(self.calls, ["lib/a.py", "lib/b.py", "lib/b.py"])
        self.assertEqual(len(self.audit_calls), 2)

    def test_same_module_unrelated_commit_preserves_all_package_checkpoints(self):
        first = self.accepted_branch()
        (self.root / "lib/other.py").write_bytes(b"other = 1\n")
        (self.root / "notes.txt").write_bytes(b"unrelated\n")
        self.commit_module()
        self.assertEqual(self.drive(Mock(), Mock()), first)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len(self.audit_calls), 3)

    def test_changed_input_invalidates_only_reader_and_downstream(self):
        first = self.accepted_branch()
        a, b, c = first["reusable"]
        (self.root / "lib/input.py").write_bytes(b"format = 2\n")
        self.commit_module()
        observe = Mock(return_value=evidence(blocked=["missing input"]))
        held = self.drive(observe, Mock())
        self.assertEqual(held["code"], "feature_external_blockers")
        self.assertEqual(held["reusable"], [b])
        self.assertEqual(held["invalidated"][a]["reason"], "input_changed")
        self.assertEqual(held["invalidated"][c]["reason"], "dependency_changed")
        self.assertEqual(observe.call_args.args[0]["accepted"][0]["id"], b)
        final = self.drive(lambda ctx: evidence("build") if len(ctx["accepted"]) == 1 else evidence(),
                           lambda req: {"packages": [self.packet("a", ["lib/input.py"])]})
        self.assertEqual(final["status"], "accepted", final["code"])
        self.assertEqual(self.calls.count("lib/b.py"), 1)
        self.assertEqual(self.calls.count("lib/a.py"), 2)

    def test_dirty_result_cannot_be_overwritten(self):
        first = self.accepted_branch()
        (self.root / "lib/a.py").write_bytes(b"local = True\n")
        result = self.drive(lambda ctx: evidence("build"), lambda req: {"packages": [self.packet("a")]})
        self.assertEqual(result["code"], "feature_no_admissible_work")
        self.assertEqual(result["invalidated"][first["reusable"][0]]["reason"], "output_changed")
        self.assertEqual(len(self.calls), 3)

    def test_package_cannot_read_parallel_output(self):
        self.enable_modules()
        result = self.drive(lambda ctx: evidence("build"),
                            lambda req: {"packages": [self.packet("a", ["lib/b.py"]), self.packet("b")]})
        self.assertEqual(result["code"], "package_read_write_conflict")
        self.assertFalse(self.calls)

    def test_package_cannot_supply_checkpoint_evidence(self):
        self.enable_modules()
        item = self.packet("a")
        item["metadata"]["read_digest"] = "0" * 64
        result = self.drive(lambda ctx: evidence("build"), lambda req: {"packages": [item]})
        self.assertEqual(result["code"], "package_metadata_required")
        self.assertFalse(self.calls)

    def test_package_cannot_depend_on_missing_parent(self):
        self.enable_modules()
        result = self.drive(lambda ctx: evidence("build"),
                            lambda req: {"packages": [self.packet("a", deps=["unknown"])]})
        self.assertEqual(result["code"], "invalid_package_dependencies")
        self.assertFalse(self.calls)

    def test_tampered_package_review_is_not_reused(self):
        first = self.accepted_branch()
        filename = rf.canonical_digest(first["reusable"][0]) + "-review-0.json"
        path = Path(win_long_path(self.directory / "scope-1" / filename))
        review = json.loads(path.read_bytes())
        review["exit_code"] = 1
        path.write_text(json.dumps(review), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "feature_checkpoint_evidence_changed"):
            self.drive(Mock(), Mock())
