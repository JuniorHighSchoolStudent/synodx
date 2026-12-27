"""S5 调度路由策略：配置校验、源池三态、门禁五类、observe 授权与分层隔离。"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

import synodx.interfaces.governance.arch_layer_catalog as catalog
from synodx.policy.routing import scheduler_routing_policy as policy


def _gate(enforce=True, default=True, gates=None) -> dict:
    return {"enforce_pool_gates": enforce, "default_pool_enabled": default,
            "pool_gates": gates or {}}


def _rank(module: str):
    layer = catalog.classify_module_name(module)
    for row in catalog.ARCHITECTURE_LAYERS:
        if row["layer_id"] == layer:
            return row["rank"]
    return None


class SchedulerRoutingValidationTests(unittest.TestCase):
    def test_defaults_and_valid_custom_values(self):
        self.assertEqual(policy.normalize_scheduler_routing(None), {
            "default_route": "direct_turn", "default_preferred_pool": None,
            "allow_auto_failover": True, "max_concurrent_projects": 2})
        partial = policy.normalize_scheduler_routing({"default_route": "approval_gated"})
        self.assertEqual((partial["default_route"], partial["max_concurrent_projects"]),
                         ("approval_gated", 2))
        full = policy.normalize_scheduler_routing({
            "default_route": "direct_turn", "default_preferred_pool": "pool-a",
            "allow_auto_failover": False, "max_concurrent_projects": 8})
        self.assertEqual((full["default_preferred_pool"], full["allow_auto_failover"]), ("pool-a", False))

    def test_fail_closed_rejections(self):
        cases = (
            ({"bogus": 1}, "scheduler_routing_unknown_field"),
            ({"default_route": "fanout"}, "scheduler_route_invalid"),
            ({"default_preferred_pool": "unknown"}, "default_preferred_pool_invalid"),
            ({"default_preferred_pool": "__follow_default__"}, "default_preferred_pool_invalid"),
            ({"default_preferred_pool": "  "}, "default_preferred_pool_invalid"),
            ({"allow_auto_failover": 1}, "allow_auto_failover_invalid"),
            ({"max_concurrent_projects": True}, "max_concurrent_projects_invalid"),
            ({"max_concurrent_projects": 0}, "max_concurrent_projects_invalid"),
            ({"max_concurrent_projects": 9}, "max_concurrent_projects_invalid"),
        )
        for patch, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(policy.SchedulerRoutingError) as caught:
                    policy.normalize_scheduler_routing(patch)
                self.assertEqual(caught.exception.code, code)
        with self.assertRaises(policy.SchedulerRoutingError):
            policy.normalize_scheduler_routing([])


class RequestedPoolTests(unittest.TestCase):
    def test_three_state_normalization(self):
        self.assertEqual(policy.normalize_requested_pool(default_preferred_pool="pool-a"), ("pool-a", False))
        self.assertEqual(policy.normalize_requested_pool(policy.FOLLOW_DEFAULT_POOL,
                                                         default_preferred_pool="pool-a"), ("pool-a", False))
        self.assertEqual(policy.normalize_requested_pool("auto", default_preferred_pool="pool-a"), (None, False))
        self.assertEqual(policy.normalize_requested_pool("pool-b"), ("pool-b", True))
        self.assertEqual(policy.normalize_requested_pool(None, "pool-c"), ("pool-c", True))

    def test_invalid_pool_ids_are_rejected(self):
        for bad in ("", "  ", "unknown", " pool-a ", 7):
            with self.subTest(bad=bad):
                with self.assertRaises(policy.SchedulerRoutingError) as caught:
                    policy.normalize_requested_pool(bad)
                self.assertEqual(caught.exception.code, "invalid_pool_id")


class PoolGateDispatchTests(unittest.TestCase):
    def test_invalid_names_blocked_even_gate_disabled(self):
        config = _gate(enforce=False)
        for bad in (None, "", "unknown"):
            with self.subTest(bad=bad):
                with self.assertRaises(policy.SchedulerRoutingError) as caught:
                    policy.check_pool_gate_for_dispatch(bad, config)
                self.assertEqual(caught.exception.code, "invalid_pool_id")

    def test_remaining_four_behaviours_match_pool_gate_policy(self):
        disabled = policy.check_pool_gate_for_dispatch(
            "p", _gate(gates={"p": {"enabled": False, "reason": "off"}}))
        self.assertFalse(disabled["allowed"])
        default_off = policy.check_pool_gate_for_dispatch("q", _gate(default=False))
        self.assertFalse(default_off["allowed"])
        default_on = policy.check_pool_gate_for_dispatch("q", _gate(default=True))
        self.assertTrue(default_on["allowed"])
        bypass = policy.check_pool_gate_for_dispatch(
            "p", _gate(enforce=False, gates={"p": {"enabled": False, "reason": "off"}}))
        self.assertTrue(bypass["allowed"])


class AuthorizeDispatchTests(unittest.TestCase):
    def test_viewer_observe_and_route_rules(self):
        with self.assertRaises(policy.SchedulerRoutingError) as viewer:
            policy.authorize_project_dispatch(actor_role="viewer", project_mode="active",
                                              route="direct_turn", turn_mode="ask",
                                              executor_ready_summary={})
        self.assertEqual(viewer.exception.status_code, 403)
        with self.assertRaises(policy.SchedulerRoutingError) as observe:
            policy.authorize_project_dispatch(actor_role="owner", project_mode="observe",
                                              route="approval_gated", turn_mode="work")
        self.assertEqual((observe.exception.code, observe.exception.status_code),
                         ("project_observe_only", 403))
        ask = policy.authorize_project_dispatch(actor_role="operator", project_mode="observe",
                                                route="approval_gated", turn_mode="ask")
        self.assertEqual((ask["require_readonly"], ask["required_permission"],
                          ask["approval_required"]), (True, "readonly", True))
        work = policy.authorize_project_dispatch(actor_role="owner", project_mode="active",
                                                 route="approval_gated", turn_mode="work")
        self.assertEqual((work["require_readonly"], work["required_permission"]), (False, "worktree_write"))
        with self.assertRaises(policy.SchedulerRoutingError) as not_ready:
            policy.authorize_project_dispatch(actor_role="owner", project_mode="active",
                                              route="direct_turn", turn_mode="ask")
        self.assertEqual(not_ready.exception.code, "executor_not_ready")


class LayeringTests(unittest.TestCase):
    def test_zero_layer_ge_three_imports(self):
        path = Path(policy.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        siblings = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.level == 1:
                    siblings.add(node.module)
                elif node.level == 0 and node.module.startswith("synodx."):
                    siblings.add(node.module.rsplit(".", 1)[-1])
            elif isinstance(node, ast.Import):
                siblings.update(alias.name.rsplit(".", 1)[-1] for alias in node.names
                                if alias.name.startswith("synodx."))
        self.assertEqual(siblings, {"pool_gate_policy"})
        self.assertEqual(_rank("pool_gate_policy"), 2)


if __name__ == "__main__":
    unittest.main()
