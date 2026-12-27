import json
import tempfile
import unittest
from pathlib import Path

from synodx.project_fanout_coordinator import (
    ASSISTANT_ROLE_SCHEMA,
    FANOUT_PROPOSAL_SCHEMA,
    FANOUT_SUMMARY_SCHEMA,
    FanoutCoordinatorError,
    build_fanout_proposal,
    summarize_fanout_status,
    validate_assistant_role,
)


def _role(**overrides):
    profile = {
        "role_id": "executor",
        "summary": "实现单项目切片",
        "allowed_modes": ["ask", "work"],
    }
    profile.update(overrides)
    return profile


def _work_item(root, *, scope=None, **overrides):
    item = {
        "project_root": str(root),
        "prompt": "实现分配切片",
        "mode": "work",
        "assistant_role": _role(),
    }
    if scope is not None:
        item["write_scope"] = scope
    item.update(overrides)
    return item


def _write_project_config(root, payload):
    dest = Path(root) / "coordination" / "project-config.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload), encoding="utf-8")


class FanoutCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.alpha = self.base / "alpha"
        self.beta = self.base / "beta"
        self.alpha.mkdir()
        self.beta.mkdir()

    def _proposal(self, items, **overrides):
        params = {
            "fanout_id": "fan-1",
            "revision": "rev-7",
            "summary_owner": "coordinator",
            "items": items,
            "now_ts": 1000.0,
        }
        params.update(overrides)
        return build_fanout_proposal(**params)

    def _assert_proposal_code(self, code, items, **overrides):
        with self.assertRaises(FanoutCoordinatorError) as caught:
            self._proposal(items, **overrides)
        self.assertEqual(caught.exception.code, code)

    def test_valid_cross_project_proposal_is_normalized(self):
        items = [
            _work_item(self.alpha, scope=["pkg/a"]),
            _work_item(self.beta, mode="ask", frozen_model_id="model-x",
                       frozen_effort="high"),
        ]
        proposal = self._proposal(items)
        self.assertEqual(proposal["schema"], FANOUT_PROPOSAL_SCHEMA)
        self.assertEqual(proposal["created_at"], 1000.0)
        self.assertEqual([item["item_id"] for item in proposal["items"]],
                         ["fan-1:0", "fan-1:1"])
        alpha, beta = proposal["items"]
        self.assertEqual(alpha["canonical_root"], self.alpha.resolve().as_posix())
        self.assertEqual(alpha["assistant_role"]["schema"], ASSISTANT_ROLE_SCHEMA)
        self.assertEqual(beta["frozen_model_id"], "model-x")
        self.assertEqual(beta["frozen_effort"], "high")
        self.assertEqual(beta["mode"], "ask")

    def test_missing_identity_rejected(self):
        cases = (("fanout_id", "invalid_fanout_id"),
                 ("revision", "invalid_revision"),
                 ("summary_owner", "invalid_summary_owner"))
        for field, code in cases:
            self._assert_proposal_code(code, [_work_item(self.alpha, scope=["a"])],
                                       **{field: " "})

    def test_empty_items_rejected(self):
        self._assert_proposal_code("invalid_items", [])

    def test_identical_write_scope_in_same_repo_rejected(self):
        items = [
            _work_item(self.alpha, scope=["pkg/shared"]),
            _work_item(self.alpha, scope=["pkg/shared"]),
        ]
        self._assert_proposal_code("overlapping_write_scope", items)

    def test_parent_child_write_scope_in_same_repo_rejected(self):
        items = [
            _work_item(self.alpha, scope=["pkg"]),
            _work_item(self.alpha, scope=["pkg/nested"]),
        ]
        self._assert_proposal_code("overlapping_write_scope", items)

    def test_same_repo_work_items_require_write_scope(self):
        items = [_work_item(self.alpha), _work_item(self.alpha)]
        self._assert_proposal_code("missing_write_scope", items)

    def test_same_repo_disjoint_write_scope_allowed(self):
        items = [
            _work_item(self.alpha, scope=["pkg/a"]),
            _work_item(self.alpha, scope=["pkg/b"]),
            _work_item(self.alpha, mode="ask"),
        ]
        proposal = self._proposal(items)
        self.assertEqual(len(proposal["items"]), 3)
        self.assertEqual(proposal["items"][0]["canonical_root"],
                         proposal["items"][1]["canonical_root"])

    def test_role_write_scope_is_inherited_and_normalized(self):
        role = _role(write_scope=["pkg/b//x", "pkg/a", "pkg/a"])
        item = _work_item(self.alpha, assistant_role=role)
        item.pop("write_scope", None)
        proposal = self._proposal([item])
        self.assertEqual(proposal["items"][0]["write_scope"], ["pkg/a", "pkg/b/x"])

    def test_disabled_pool_is_blocked_by_gate(self):
        policy = {"pool_gates": {"pool-paused": {"enabled": False, "reason": "sprint"}}}
        items = [_work_item(self.alpha, scope=["a"], preferred_pool="pool-paused")]
        self._assert_proposal_code("pool_disabled_by_gate", items, policy=policy)

    def test_partial_failure_converges_to_partial_failed(self):
        proposal = self._proposal([
            _work_item(self.alpha, scope=["a"]),
            _work_item(self.beta, scope=["b"]),
        ])
        outcomes = [
            {"item_id": "fan-1:0", "status": "completed"},
            {"item_id": "fan-1:1", "status": "failed"},
        ]
        summary = summarize_fanout_status(proposal, outcomes)
        self.assertEqual(summary["schema"], FANOUT_SUMMARY_SCHEMA)
        self.assertEqual(summary["status"], "partial_failed")
        self.assertEqual(summary["counts"]["completed"], 1)
        self.assertEqual(summary["counts"]["failed"], 1)

    def test_blocked_with_running_converges_to_partial_failed(self):
        proposal = self._proposal([
            _work_item(self.alpha, scope=["a"]),
            _work_item(self.beta, scope=["b"]),
        ])
        outcomes = [
            {"item_id": "fan-1:0", "status": "blocked"},
            {"item_id": "fan-1:1", "status": "running"},
        ]
        self.assertEqual(summarize_fanout_status(proposal, outcomes)["status"],
                         "partial_failed")

    def test_all_completed_converges_to_completed(self):
        proposal = self._proposal([
            _work_item(self.alpha, scope=["a"]),
            _work_item(self.beta, scope=["b"]),
        ])
        outcomes = [
            {"item_id": "fan-1:0", "status": "completed"},
            {"item_id": "fan-1:1", "status": "completed"},
        ]
        summary = summarize_fanout_status(proposal, outcomes)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["total"], 2)

    def test_all_failed_converges_to_failed(self):
        proposal = self._proposal([
            _work_item(self.alpha, scope=["a"]),
            _work_item(self.beta, scope=["b"]),
        ])
        outcomes = [
            {"item_id": "fan-1:0", "status": "failed"},
            {"item_id": "fan-1:1", "status": "failed"},
        ]
        self.assertEqual(summarize_fanout_status(proposal, outcomes)["status"], "failed")

    def test_missing_outcome_never_reports_completed(self):
        proposal = self._proposal([
            _work_item(self.alpha, scope=["a"]),
            _work_item(self.beta, scope=["b"]),
        ])
        outcomes = [{"item_id": "fan-1:0", "status": "completed"}]
        summary = summarize_fanout_status(proposal, outcomes)
        self.assertNotEqual(summary["status"], "completed")
        self.assertEqual(summary["status"], "partial_failed")
        self.assertEqual(summary["counts"]["unknown"], 1)
        self.assertEqual(summary["items"][1]["status"], "unknown")

    def test_all_queued_converges_to_queued(self):
        proposal = self._proposal([
            _work_item(self.alpha, scope=["a"]),
            _work_item(self.beta, scope=["b"]),
        ])
        outcomes = [
            {"item_id": "fan-1:0", "status": "queued"},
            {"item_id": "fan-1:1", "status": "queued"},
        ]
        self.assertEqual(summarize_fanout_status(proposal, outcomes)["status"], "queued")

    def test_assistant_role_rejects_multiline_summary_and_bad_modes(self):
        with self.assertRaises(FanoutCoordinatorError) as caught:
            validate_assistant_role(_role(summary="第一行\n第二行"))
        self.assertEqual(caught.exception.code, "invalid_assistant_summary")
        with self.assertRaises(FanoutCoordinatorError) as caught:
            validate_assistant_role(_role(allowed_modes=["work", "review"]))
        self.assertEqual(caught.exception.code, "invalid_allowed_modes")

    def test_omitted_policy_auto_loads_project_gate_policy(self):
        _write_project_config(self.alpha, {
            "schema": "project-coop-config/1",
            "pool_gates": {"pool-paused": {"enabled": False, "reason": "sprint"}},
        })
        blocked = [_work_item(self.alpha, scope=["a"], preferred_pool="pool-paused")]
        self._assert_proposal_code("pool_disabled_by_gate", blocked)
        allowed = [_work_item(self.alpha, scope=["a"], preferred_pool="pool-open")]
        self.assertEqual(self._proposal(allowed)["items"][0]["preferred_pool"], "pool-open")

    def test_unloadable_gate_policy_fails_closed(self):
        config = self.alpha / "coordination" / "project-config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("{not json", encoding="utf-8")
        items = [_work_item(self.alpha, scope=["a"], preferred_pool="pool-open")]
        self._assert_proposal_code("pool_gate_policy_unavailable", items)

    def test_write_scope_overlap_is_case_insensitive(self):
        items = [
            _work_item(self.alpha, scope=["src/Auth"]),
            _work_item(self.alpha, scope=["SRC/auth"]),
        ]
        self._assert_proposal_code("overlapping_write_scope", items)

    def test_assistant_role_rejects_unsafe_write_scope(self):
        for scope in (["/abs/path"], ["../escape"], ["C:/abs"], ["a\\b"]):
            with self.assertRaises(FanoutCoordinatorError) as caught:
                validate_assistant_role(_role(write_scope=scope))
            self.assertEqual(caught.exception.code, "invalid_write_scope")


if __name__ == "__main__":
    unittest.main()
