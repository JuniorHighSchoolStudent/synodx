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

    def test_ordinary_package_does_not_call_a_model(self):
        import subprocess
        from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
        for command in (["init", "-q"], ["-c", "user.name=test", "-c", "user.email=test@example.org",
                                        "commit", "--allow-empty", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.root), *command], capture_output=True, check=True)
        path = self.root / "a.py"
        scope = resolve_effective_review_scope(self.cfg, requested_scope="routine", raw_write_set=["a.py"])
        for text, code in [("x = 1", "stage_review_pending"), ("x =", "package_local_check_failed")]:
            path.write_text(text)
            result, rc = meta.run_budgeted_review(
                self.root, SimpleNamespace(), self.cfg, ["owner"], compute_working_tree_anchor(self.root, ["a.py"]),
                scope, None, "ordinary", lambda: self.fail("model launch"))
            self.assertEqual((result["code"], rc, result["formal_quorum_satisfied"]), (code, 1, False))

            if code == "stage_review_pending":
                self.assertFalse(result["dependencies_verified"])
                self.assertEqual(result["status"], "hold")
        stale = compute_working_tree_anchor(self.root, ["a.py"])
        path.write_text("x = 2")
        result, rc = meta._local_package(self.root, stale)
        self.assertEqual((result["code"], rc), ("package_anchor_drift", 1))
        self.assertFalse(result["ok"])

    def test_task_owned_group_is_stable_across_repairs_only(self):
        items = [(wp("same"), 0)]
        group = frontier._group_package(items, "alpha")
        revised = frontier._group_package([(wp("same"), 1)], "alpha")
        self.assertEqual(group["wp_id"], revised["wp_id"])
        self.assertNotEqual(group["members"], revised["members"])
        self.assertNotEqual(group["wp_id"], frontier._group_package(items, "beta")["wp_id"])

    def test_independent_tasks_same_anchor_and_slice_resume_their_own_receipt(self):
        calls = []
        def request(task):
            args = SimpleNamespace(wp_id="same", slice_id="same")
            scope = dict(effective_scope="routine")
            anchor = dict(working_tree_sha256="d"*64, write_set=["a.py"])
            route = dict(review_metadata=dict(kind="milestone", task_id=task, stage_id="same", wp_id="same"))
            def launch():
                calls.append(task)
                return dict(status="passed", all_passed=True, working_tree_anchor=anchor, task=task,
                            run_id=args._reserved_run_id, seats=[{"process_spawned": True}]), 0
            return meta.run_budgeted_review(self.root, args, self.cfg, ["writer"], anchor, scope, route, "x", launch)
        with patch("synodx.orchestration.sessions.handshake_evidence_verifier.verify_review_receipt_file",
                   return_value={"all_passed": True}):
            for task in ("A", "B", "B", "A"):
                self.assertEqual(request(task)[0]["task"], task)
        self.assertEqual(calls, ["A", "B"])

    def test_crash_after_batch_receipt_resumes_without_a_second_launch(self):
        calls = []
        def execute(item, action, revision):
            calls.append(action)
            return {"status": "verified"}
        def crash(items):
            calls.append("review")
            raise SystemExit(23)
        def recover(items):
            calls.append("recover")
            return {"a": dict(status="accepted")}
        kw = dict(path=self.root / "steps.json", identity=canonical_digest("a"), max_workers=1, max_repairs=1,
                  can_start=lambda: True, invoke=execute, review_batch=crash, resume_batch=recover)
        with self.assertRaises(SystemExit):
            run_feature_steps([wp("a")], **kw)
        self.assertEqual(run_feature_steps([wp("a")], **kw)["status"], "accepted")
        self.assertEqual(calls, ["execute", "review", "recover"])

    def test_unresolved_route_and_indivisible_oversize_never_launch(self):
        result, rc = meta.run_budgeted_review(
            self.root, SimpleNamespace(), self.cfg, ["owner"], dict(write_set=["a.py"]),
            dict(effective_scope="routine"), {"ok": True}, "x", lambda: self.fail("launch"))
        self.assertEqual((result["code"], rc), ("review_metadata_required", 1))
        owner = SimpleNamespace(root=self.root, cfg=self.cfg)
        with patch("synodx.orchestration.dispatch.working_tree_diff.build_working_tree_packaged_context",
                   return_value=dict(ok=False, overflow=True)), self.assertRaisesRegex(ValueError, "transport_limit"):
            frontier._plan_groups(owner, [(wp("a"), 0)])

    def test_stage_dependencies_checked_before_review(self):
        from synodx.orchestration.dispatch import business_dag_helpers as dag
        task = wp("a")
        task["metadata"] = dict(schema="package-checkpoint/1", verifier_id="unit", read_set=[],
                                read_digest=canonical_digest([]), task_digest=canonical_digest(task["task_markdown"]),
                                depends_on={"parent": "original"})
        owner = SimpleNamespace(grant=True, root=self.root)
        with patch.object(dag, "_file_rows", return_value={}), patch.object(dag, "valid_packages") as valid:
            valid.return_value = [{"id": "parent", "snapshot": "original"}]
            dag.verify_pending_inputs(owner, [task])
            valid.return_value = [{"id": "parent", "snapshot": "changed"}]
            with self.assertRaisesRegex(ValueError, "pending_package_inputs_changed"):
                dag.verify_pending_inputs(owner, [task])

    def test_free_and_paid_s1_excluded_by_guard(self):
        models = [dict(pool="demo", model_id=name, capability_tier=tier, tier_taxonomy_version=2)
                  for name, tier in (("free", "tier_s1"), ("paid", "tier_s1"), ("other", "tier_s2"))]
        self.cfg["model_credit_multipliers"] = {"free": 0, "paid": 1}
        self.assertEqual(filter_routine_s1_spillover_models(models, {}, self.cfg), models[2:])

    def test_l1_l2_tier_policies_allow_paid_and_pure_review_single_seat(self):
        from synodx.policy.plan_review.working_tree_quorum_rules import is_single_reviewer_scope_eligible

        models = [
            dict(pool="gem-web", model_id="carbon", capability_tier="tier_s1", tier_taxonomy_version=2),
            dict(pool="codex", model_id="gpt-6.3", capability_tier="tier_s1", tier_taxonomy_version=2),
            dict(pool="mystery", model_id="unknown-s1", capability_tier="tier_s1", tier_taxonomy_version=2),
            dict(pool="grok", model_id="grok-4.7", capability_tier="tier_s2", tier_taxonomy_version=2),
            dict(pool="mystery", model_id="unknown-s2", capability_tier="tier_s2", tier_taxonomy_version=2),
        ]
        mults = {"gem-web:*": 0.0, "gpt-6.3": 0.8, "grok-4.7": 0.6}
        for scope, tp_key, paid_key in (("routine", "l1_tier_policy", "l1_allow_paid"),
                                        ("milestone", "l2_tier_policy", "l2_allow_paid")):
            cfg_first = dict(self.cfg, model_credit_multipliers=mults, routine_package_review_policy={
                **guarded(), tp_key: "free_s1_first", paid_key: True})
            self.assertEqual(
                [m["model_id"] for m in filter_routine_s1_spillover_models(models, {}, cfg_first, scope=scope)],
                ["carbon", "grok-4.7", "unknown-s2"],
            )
            cfg_free_only = dict(self.cfg, model_credit_multipliers=mults, routine_package_review_policy={
                **guarded(), tp_key: "free_s1_first", paid_key: False})
            self.assertEqual(
                [m["model_id"] for m in filter_routine_s1_spillover_models(models, {}, cfg_free_only, scope=scope)],
                ["carbon"],
            )
            cfg_s1_only = dict(self.cfg, model_credit_multipliers=mults, routine_package_review_policy={
                **guarded(), tp_key: "free_s1_only", paid_key: True})
            self.assertEqual(
                [m["model_id"] for m in filter_routine_s1_spillover_models(models, {}, cfg_s1_only, scope=scope)],
                ["carbon"],
            )
            pure_cfg = dict(cfg_first, s1_review_mode="dual_s1_or_mixed", audit_quorum_shortage_strategy="strict_hold")
            sr = resolve_effective_review_scope(pure_cfg, requested_scope=scope, raw_write_set=["a.py"])
            self.assertEqual(sr["min_formal_seats"], 1)
            self.assertTrue(is_single_reviewer_scope_eligible(pure_cfg, sr))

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

    def test_stage_compacts_complete_diff_without_relaxing_limit(self):
        import subprocess
        from synodx.orchestration.dispatch.working_tree_diff import build_working_tree_packaged_context
        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, check=True)
        git("init", "-q")
        paths = ["a.py", "b.py"]
        for path in paths:
            (self.root / path).write_text("# line\n" * 18000)
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
        for path in paths:
            with (self.root / path).open("a") as f:
                f.write("# new " + path + "\n")
        package = build_working_tree_packaged_context(self.root, write_set=paths, stage_review=True)
        self.assertTrue(package["ok"])
        self.assertLess(package["summary"]["total_bytes"], 196608)
        for path in paths:
            self.assertIn("+# new " + path, package["blocks"][0][1])
        size = package["summary"]["total_bytes"]
        for cap, expected in [(size, True), (size - 1, False)]:
            actual = build_working_tree_packaged_context(self.root, write_set=paths, stage_review=True, max_bytes=cap)
            self.assertEqual(actual["ok"], expected)
        delta = dict(target=package["summary"]["code_anchor"], changed=["a.py"],
                     removed=["moved.py"], feedback=["fix a"])
        revision = build_working_tree_packaged_context(self.root, write_set=paths, review_delta=delta)
        self.assertEqual(json.loads(revision["blocks"][-1][1])["revision"], delta)
        self.assertEqual(revision["summary"]["deleted_paths"], [])
        compact = build_working_tree_packaged_context(self.root, write_set=paths, review_delta=delta, max_bytes=4000)
        self.assertTrue(compact["ok"])
        self.assertEqual(compact["summary"]["removed_from_scope"], ["moved.py"])
        self.assertEqual(compact["summary"]["deleted_paths"], [])
        self.assertEqual(compact["summary"]["total_bytes"], sum(len(t.encode()) for _, t in compact["blocks"]))
        for cap, expected in [(0, True), (-1, False)]:
            actual = build_working_tree_packaged_context(
                self.root, write_set=paths, review_delta=delta, max_bytes=compact["summary"]["total_bytes"] + cap)
            self.assertEqual(actual["ok"], expected)
        from synodx.interfaces.cli.dispatch_cmd_advisory_bridge import _prepare_audit_prompt
        args = SimpleNamespace(write_set=paths, _review_delta=delta)
        fields = dict(working_tree=True, code_anchor=delta["target"])
        req = dict(effective_context_mode="packaged_repo")
        cfg = dict(self.cfg, audit_capability_policy={"packaged_context_max_bytes": 8192})
        prompt, _, _, err, *_ = _prepare_audit_prompt(self.root, args, fields, req, {}, cfg, "review", [])
        self.assertIsNone(err)
        self.assertIn("fix a", prompt)
        self.assertIn("+# new a.py", prompt)
        self.assertNotIn("+# new b.py", prompt)
        from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
        (self.root / "a.py").unlink()
        delta["target"] = compute_working_tree_anchor(self.root, paths)["code_anchor"]
        removal = build_working_tree_packaged_context(self.root, write_set=paths, review_delta=delta)
        self.assertEqual(removal["summary"]["deleted_paths"], ["a.py"])
        self.assertEqual(removal["summary"]["removed_from_scope"], ["moved.py"])
        delta["removed"] = ["a.py"]
        self.assertFalse(build_working_tree_packaged_context(self.root, write_set=paths, review_delta=delta)["ok"])
        delta["removed"] = ["moved.py"]
        self.assertFalse(build_working_tree_packaged_context(
            self.root, write_set=paths, stage_review=True, max_bytes=30)["ok"])

    def test_unsupported_group_is_never_split_into_paid_reviews(self):
        owner = SimpleNamespace(root=self.root, cfg=self.cfg)
        unsupported = dict(ok=False, overflow=False, reason="packaged_context_unsupported_object")
        with patch("synodx.orchestration.dispatch.working_tree_diff.build_working_tree_packaged_context",
                   return_value=unsupported), self.assertRaisesRegex(ValueError, unsupported["reason"]):
            list(frontier._plan_groups(owner, [(wp("a"), 0), (wp("b"), 0)]))

    def test_incremental_includes_changes_and_reports_scope_moves(self):
        def anchor(names):
            return dict(head_commit="a"*40, files=[dict(path=p, sha256=h) for p,h in names])
        before = anchor([("same","1"),("change","2"),("gone","3")])
        after = anchor([("same","1"),("change","4"),("new","5")])
        delta = frontier.review_delta(before, after)
        self.assertEqual(delta, dict(changed=["change","new"], removed=["gone"], unchanged=["same"]))
        self.assertIsNone(frontier.review_delta(before, dict(after,head_commit="other")))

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


class SliceACostRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        from synodx.policy.config.layered_config_manager import load_effective_config
        defaults = load_effective_config(self.root, global_config_path=self.root / "empty.json")["effective"]
        self.cfg = dict(defaults, routine_package_review_policy=guarded(), project_id="scope",
                        audit_quorum_shortage_strategy="advisory_plus_1r1s", tier_taxonomy_version=2,
                        ranking_preference="capability_first", cost_balance_mode="weighted_then_cost")

    def test_milestone_package_tree_and_plan_snapshot_use_cost_first(self):
        from synodx.interfaces.cli.dispatch_working_tree_scope import resolve_working_tree_audit_scope
        from synodx.orchestration.plan_review.plan_review_primitives import build_plan_review_allocation_snapshot
        from synodx.policy.config.config_governance_digest import compute_effective_governance_policy_digest
        from synodx.policy.config.layered_config_manager import load_effective_config
        from synodx.policy.plan_review.routine_review_scope_policy import compute_review_scope_binding_digest

        receipt = {"quorum": {"origin": "stage_policy", "roles": ["REVIEW-1", "SUP-1"],
                              "reviewers": 1, "supervisors": 1}}
        view, _roles, _quorum = meta.bind_package_policy(
            SimpleNamespace(), receipt, {"review_scope": "milestone"}, self.cfg, ["src/a.py"],
            {"selection_policy": {"ranking_preference": "capability_first",
                                  "cost_balance_mode": "weighted_then_cost"}})
        self.assertEqual(view["selection_policy"]["ranking_preference"], "cost_first")
        self.assertEqual(view["selection_policy"]["cost_balance_mode"], "cost_first")

        _args, scoped, scope = resolve_working_tree_audit_scope(
            SimpleNamespace(review_scope="milestone"),
            {"effective": dict(self.cfg), "selection_policy": {
                "ranking_preference": "capability_first", "cost_balance_mode": "weighted_then_cost"}},
            write_set=["src/a.py"], project_root=self.root)
        self.assertEqual(scope["effective_scope"], "milestone")
        self.assertEqual(scoped["selection_policy"]["ranking_preference"], "cost_first")
        self.assertEqual(scoped["selection_policy"]["cost_balance_mode"], "cost_first")
        self.assertEqual(scoped["effective"]["ranking_preference"], "cost_first")
        self.assertEqual(scoped["effective"]["cost_balance_mode"], "cost_first")

        cfg_path = self.root / "project.json"
        cfg_path.write_text(json.dumps({
            "schema": "project-coop-config/1", "tier_taxonomy_version": 2,
            "ranking_preference": "capability_first", "cost_balance_mode": "weighted_then_cost",
            "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
            "routine_package_review_policy": guarded(),
        }), encoding="utf-8")
        loaded = load_effective_config(
            self.root, global_config_path=self.root / "empty.json", project_config_path=cfg_path)
        before = compute_effective_governance_policy_digest(loaded["effective"])
        binding = compute_review_scope_binding_digest(loaded["effective"], governance_digest=before)
        snap = build_plan_review_allocation_snapshot(
            self.root, review_scope="milestone", raw_write_set=["src/a.py"],
            global_config_path=self.root / "empty.json", project_config_path=cfg_path)
        self.assertEqual(snap["scope_resolution"]["effective_scope"], "milestone")
        self.assertEqual(snap["scoped_selection_policy"]["ranking_preference"], "cost_first")
        self.assertEqual(snap["scoped_selection_policy"]["cost_balance_mode"], "cost_first")
        self.assertEqual(snap["effective"]["ranking_preference"], "cost_first")
        self.assertEqual(snap["effective"]["cost_balance_mode"], "cost_first")
        self.assertEqual(snap["policy_digest"], before)
        self.assertEqual(snap["scope_binding_digest"], binding)

    def test_audit_credit_resolution_uses_canonical_tier_override_or_s1(self):
        from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import _audit_credit_resolution
        table = {"tier_s1": 0.8, "tier_s2": 0.6}
        effective = {"model_credit_multipliers": table, "model_tier_overrides": {
            "grok-4.7": "tier_s2", "kimi-code:k3.1-pro": "tier_s2", "Qwen 4 Max": "S2"}}
        fields = lambda **extra: {"model": "grok-4.7", "pool": "grok", **extra}

        self.assertEqual(_audit_credit_resolution(effective, fields(tier="tier_s2")), (0.6, "config_tier"))
        self.assertEqual(_audit_credit_resolution(effective, fields(tier="  tier_s  ")), (0.6, "config_tier"))
        self.assertEqual(_audit_credit_resolution(effective, fields(tier="tier_s1")), (0.8, "config_tier"))
        self.assertEqual(_audit_credit_resolution(effective, fields(tier="S2")), (0.6, "config_tier"))
        self.assertEqual(_audit_credit_resolution(effective, fields(tier="")), (0.6, "config_tier"))
        self.assertEqual(_audit_credit_resolution(effective, fields(tier=None)), (0.6, "config_tier"))
        self.assertEqual(_audit_credit_resolution(
            {"model_credit_multipliers": table}, fields(tier="S2")), (0.8, "config_tier"))
        self.assertEqual(_audit_credit_resolution(
            {"model_credit_multipliers": table}, fields(tier="")), (0.8, "config_tier"))
        self.assertEqual(_audit_credit_resolution(
            {"model_credit_multipliers": table}, fields(model="unknown", tier=None)), (0.8, "config_tier"))
        pooled = _audit_credit_resolution(effective, {"model": "k3.1-pro", "pool": "kimi-code", "tier": None})
        self.assertEqual(pooled, (0.6, "config_tier"))
        broken = _audit_credit_resolution(
            {"model_credit_multipliers": table, "model_tier_overrides": {"grok-4.7": "not-a-tier"}},
            fields(tier=""))
        self.assertEqual(broken, (0.8, "config_tier"))

    def test_telemetry_persists_explicit_and_projected_cost_balance_mode(self):
        from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import _audit_emit_telemetry
        from synodx.interfaces.cli.dispatch_cmd_holds import _record_attempt_post
        from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, record_dispatch_telemetry

        def row(dispatch_id, **kwargs):
            record_dispatch_telemetry(
                self.root, pool="p", model="m", role="REVIEW-1", ok=True,
                dispatch_id=dispatch_id, now_ts=20, **kwargs)
            rows, corrupt = load_dispatch_telemetry(self.root, now_ts=20)
            self.assertEqual(corrupt, 0)
            return next(item for item in rows if item["dispatch_id"] == dispatch_id)

        explicit = row("explicit", cost_balance_mode=" cost_first ",
                       scheduling_decision={"cost_balance_mode": "weighted_then_cost"})
        self.assertEqual(explicit["cost_balance_mode"], "cost_first")
        projected = row("projected", scheduling_decision={"cost_balance_mode": " cost_first "})
        self.assertEqual(projected["cost_balance_mode"], "cost_first")
        nested = row("nested", scheduling_decision={
            "cost_balance_mode": "  ", "cost_tolerance_band": {"mode": " weighted_then_cost "}})
        self.assertEqual(nested["cost_balance_mode"], "weighted_then_cost")
        blank = row("blank", scheduling_decision={"cost_balance_mode": 1, "cost_tolerance_band": {"mode": ""}})
        self.assertNotIn("cost_balance_mode", blank)

        args = SimpleNamespace(no_record_usage=False, review_scope=" milestone ", task_file=None,
                               task_title=None, wp_title=None, slice_title=None, anchor_id=None, slice_id="s",
                               config_view={"selection_policy": {"cost_balance_mode": " cost_first "},
                                            "effective": {"cost_balance_mode": "weighted_then_cost"}})
        _audit_emit_telemetry(
            args, self.root, {"pool": "p", "model": "m", "role": "REVIEW-1", "slice_id": "s", "wp_id": "w"},
            "xai-grok", "digest", 20, ok=True, semantic_state="ok", error_code=None, timed_out=False,
            duration_ms=1, audit_verdict="PASS", token_usage=None, cost_estimate=None, credit_multiplier=0.6,
            dispatch_id="audit-forward", config_view=args.config_view)
        _record_attempt_post(
            args, self.root, {"pool": "p", "model": "m", "family": "xai-grok"},
            {"semantic_state": "ok", "duration_ms": 1}, current_role="EXEC-E1",
            plan={"classification": {}, "initial_roles": ["EXEC-E1"]},
            dispatch_id="hold-forward", attempt_index=1, finish_ts=20)
        rows, _corrupt = load_dispatch_telemetry(self.root, now_ts=20)
        audit = next(item for item in rows if item["dispatch_id"] == "audit-forward")
        hold = next(item for item in rows if item["dispatch_id"] == "hold-forward")
        self.assertEqual(audit["cost_balance_mode"], "cost_first")
        self.assertEqual(audit["review_scope"], "milestone")
        self.assertEqual(hold["cost_balance_mode"], "cost_first")
