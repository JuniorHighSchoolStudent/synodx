"""Check stage routing against an isolated ledger, without any real model calls."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from synodx.interfaces.cli.dispatch_review_metadata import preflight_wave
from synodx.interfaces.remote.desktop_plan_hook_runner import evaluate_desktop_plan_hook
from synodx.interfaces.remote.mcp_plan_review_tools import tool_review_plan
from synodx.orchestration.plan_review import automated_plan_review_runner as runner
from synodx.orchestration.plan_review.review_trigger import route_work
from synodx.policy.config.layered_config_manager import load_effective_config
from tests import test_plan_shortage as fixture


class ReviewTriggerTests(unittest.TestCase):
    def setUp(self):
        t = fixture.PlanShortageTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.root = t.root
        cfg = t.ledger.parent / "project-config.json"
        data = json.loads(cfg.read_bytes())
        data["require_plan_review"] = True
        data["routine_package_review_policy"] = dict(
            enabled=True, milestone_enabled=True, min_formal_seats=1, milestone_min_formal_seats=1,
            routine_code_review_mode="formal", plan_cross_review_mode="on_disagreement")
        cfg.write_text(json.dumps(data), encoding="utf-8")
        self.cfg = load_effective_config(t.root)["effective"]
        from dataclasses import replace
        current = fixture._fake_quorum(t.root)
        for key in ("effective", "config_view", "policy_digest"):
            t.quorum[key] = current[key]
        t.quorum["shortage_decision"] = replace(
            t.quorum["shortage_decision"], policy_digest=current["policy_digest"])
        self.assertTrue(t.review()["approved"])
        self.ledger = t.ledger
        self.original = t.ledger.read_bytes()
        a = json.loads(self.original)["plans"]["plan-a"]["anchor"]
        self.ws = ["src/app.py"]
        self.meta = dict(kind="implementation", wp_id="w", task_id="t", stage_id="s",
                         parent_plan_id="plan-a", parent_plan_sha256=a["plan_sha256"], base_commit=a["base_commit"])
        block = patch.object(runner, "allocate_plan_review_quorum", side_effect=AssertionError("unexpected review"))
        block.start()
        self.addCleanup(block.stop)

    def tearDown(self):
        self.assertEqual(self.ledger.read_bytes(), self.original)

    def test_parent_once_then_stage_routing(self):
        for kind, level, action in (("implementation", "L1", "dispatch"), ("milestone", "L2", "review_milestone"),
                                    ("final_lookback", "L3", "final_lookback")):
            result = tool_review_plan(self.root, None, None, dict(
                author_family="author", write_set=self.ws, review_metadata=dict(self.meta, kind=kind)))
            self.assertTrue(result["ok"], result)
            self.assertEqual((result["deterministic_gate"], result["review_level"], result["action"]),
                             ("L0", level, action))
            self.assertFalse(result["approved"] or result["new_plan_review"])
            if level != "L3":
                self.assertEqual(result["formal_seat_floor"], 1)
                self.assertEqual(result["role_min_tiers"]["REVIEW"], "tier_s2")
            self.assertTrue(result["parent_receipt_digest"])

    def test_missing_metadata_never_defaults_to_new_major(self):
        for scope in ({}, {"review_scope": "major"}):
            result = tool_review_plan(self.root, None, None, dict(author_family="author", **scope))
            self.assertEqual(result["code"], "review_metadata_required")

    def test_invalid_bindings_and_risk_do_not_start_plan(self):
        for fields in ({"kind": "unknown"}, {"risk_flags": ["protocol"]}, {"risk_flags": "none"},
                       {"base_commit": "0"*40}, {"parent_plan_sha256": "0"*64}, {"parent_plan_id": "other"}):
            result = route_work(self.root, self.cfg, dict(self.meta, **fields), self.ws)
            self.assertEqual(result["state"], "hold", fields)
        outside = route_work(self.root, self.cfg, self.meta, ["src/other.py"])
        self.assertEqual(outside["reason"], "write_set_outside_approved_plan")
        for opts in ({"task_trait": "governance"}, {"requested_scope": "major"}, {"wp_id": "other"}):
            self.assertFalse(route_work(self.root, self.cfg, self.meta, self.ws, **opts)["ok"])

    def test_wave_inherits_parent_binding_and_rejects_mixed_identity(self):
        spec = dict(plan_id="plan-a", plan_anchor_digest=self.meta["parent_plan_sha256"],
                    plan_approval_receipt=None, work_packages=[dict(wp_id="w", declared_write_set=self.ws)])
        args = SimpleNamespace(slice_id="S")
        self.assertIsNone(preflight_wave(self.root, args, spec, self.cfg))
        wp = spec["work_packages"][0]
        self.assertEqual(wp["review_metadata"]["stage_id"], "S")
        self.assertEqual(wp["review_route"]["review_level"], "L1")
        wp["review_metadata"] = dict(self.meta, wp_id="different")
        self.assertEqual(preflight_wave(self.root, args, spec, self.cfg)["code"], "metadata_binding_mismatch")

    def test_code_review_auto_matches_scope_without_overriding_explicit_major(self):
        from synodx.interfaces.cli.dispatch_review_metadata import bind_tree_policy, bind_package_policy
        from argparse import ArgumentParser
        from synodx.interfaces.cli.cli_dispatch_parser import register_dispatch_subcommand
        parser = ArgumentParser()
        register_dispatch_subcommand(parser.add_subparsers())
        args = parser.parse_args(["dispatch", "--task-file", "brief.md"])
        bind_tree_policy(self.root, args, self.cfg, self.ws)
        self.assertEqual(args.review_scope, "routine")
        args = SimpleNamespace(review_scope="major", _review_scope_explicit=True)
        bind_tree_policy(self.root, args, self.cfg, self.ws)
        self.assertEqual(args.review_scope, "major")
        receipt = {}
        route = route_work(self.root, self.cfg, self.meta, self.ws)
        view, seats, quorum = bind_package_policy(
            SimpleNamespace(), receipt, route, self.cfg, self.ws, {"selection_policy": {}})
        self.assertEqual(seats, ("REVIEW-1",))
        self.assertEqual(quorum["supervisors"], 0)
        self.assertEqual(view["selection_policy"]["audit_role_min_tiers"]["REVIEW"], "tier_s2")

    def test_desktop_plan_mode_does_not_override_implementation(self):
        for host in ("codex", "antigravity", "claude"):
            payload = dict(cwd=str(self.root), permission_mode="plan", prompt="按方案继续执行",
                           hook_event_name="PreInvocation" if host == "antigravity" else "UserPromptSubmit",
                           conversationId="fixture", review_metadata=self.meta)
            result = str(evaluate_desktop_plan_hook(host, payload))
            self.assertIn("coop_dispatch_wave", result, host)
            self.assertNotIn("coop_review_plan", result)


class ParentTaskBindingTests(unittest.TestCase):
    def test_bound_goal_and_wave_body_cannot_be_replaced(self):
        from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
        from tests import test_wave_handoff as fixture
        from tests import test_wave_dispatch_cli as wave

        t = fixture.WaveInheritanceTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        args = wave._manifest_args(t.root, t.root / "manifest.json")
        args.slice_id = "stage-c"
        meta = dict(kind="implementation", wp_id="WP-c", task_id="different-goal", stage_id=args.slice_id,
                    parent_plan_id="plan-a", parent_plan_sha256=t.anchor["plan_sha256"],
                    base_commit=t.anchor["base_commit"])
        manifest = dict(schema=wave.WAVE_DISPATCH_MANIFEST_SCHEMA, plan_id="plan-a",
                        plan_anchor_digest=t.anchor["plan_sha256"], work_packages=[dict(
                            wp_id="WP-c", declared_write_set=["src/c.py"], review_metadata=meta,
                            task_markdown="Different goal on the same files", verify_cmd="python -V")])
        reject, rc = wave.run_wave_manifest_dispatch(args, manifest_override=manifest, dispatch_fn=t.execute)
        self.assertNotEqual(rc, 0)
        self.assertEqual(reject["code"], "parent_task_mismatch")
        self.assertEqual(t.calls, [])
        first, rc = t.run_wave("c")
        self.assertTrue(first["applied"], first)
        meta["task_id"] = "plan-a"
        with self.assertRaisesRegex(DispatchProfileError, "wave_handoff_payload_digest_conflict"):
            wave.run_wave_manifest_dispatch(args, manifest_override=manifest, dispatch_fn=t.execute)
        self.assertEqual(t.calls, ["WP-c"])
