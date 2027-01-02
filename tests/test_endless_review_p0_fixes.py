"""Regression coverage for endless-review P0/P1 fixes."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.dispatch_working_tree_scope import resolve_working_tree_audit_scope
from synodx.interfaces.remote.desktop_hook_directives import (
    execution_directive,
    is_stop_review_or_cleanup_prompt,
)
from synodx.interfaces.remote.desktop_plan_hook_runner import (
    _is_plan_discussion_signal,
    evaluate_desktop_plan_hook,
)
from synodx.orchestration.sessions.desktop_session_registration import (
    resolve_project_plan_review_policy,
)
from synodx.policy.config.layered_config_manager import PROJECT_COOP_CONFIG_SCHEMA
from synodx.policy.plan_review.plan_review_stall import (
    evaluate_plan_review_stall,
    evaluate_plan_stall_blocked,
    format_stall_escalation_message,
)
from synodx.policy.plan_review.routine_review_scope_policy import (
    default_routine_package_review_policy,
)


def _plan(state, *, status=None, supersedes=None, resume=False):
    rec = {"state": state}
    if supersedes:
        rec["supersedes"] = supersedes
    if status:
        rec["convergence"] = {"converged_status": status, "open_blocker_ids": []}
    if resume:
        rec["owner_stall_resumes"] = [{"actor_id": "owner", "reason": "resume"}]
    return rec


def _eff(**policy_over):
    policy = default_routine_package_review_policy()
    policy.update(policy_over)
    return {
        "protected_paths": ["AGENTS.md"],
        "plan_cross_review_mode": "on_disagreement",
        "audit_quorum_shortage_strategy": "advisory_plus_1r1s",
        "routine_package_review_policy": policy,
    }


class HookSuppressionTests(unittest.TestCase):
    def test_stop_and_cleanup_patterns_do_not_signal_plan_review(self) -> None:
        stops = [
            "不要再反复双审",
            "别再重审了",
            "停止循环",
            "无休止审核",
            "请清理残留 worktree",
            "还在反复审核",
        ]
        for text in stops:
            self.assertTrue(is_stop_review_or_cleanup_prompt(text), text)
            self.assertFalse(_is_plan_discussion_signal({"prompt": text}), text)
        self.assertFalse(is_stop_review_or_cleanup_prompt("不要再双审，请 /plan 重新设计"))
        self.assertTrue(_is_plan_discussion_signal({"prompt": "不要再双审，请 /plan 重新设计"}))

    def test_fix_route_reuses_parent_and_stop_prompt_is_not_injected(self) -> None:
        self.assertIn("复用已批准父方案", execution_directive({}, "请落地根治这个问题"))
        self.assertIn("L0", execution_directive({}, "按最新架构修正并并行推进"))
        self.assertIn("L0", execution_directive({}, "落地修复新方案里的 bug"))
        self.assertEqual(execution_directive({}, "新架构讨论"), "")
        self.assertEqual(execution_directive({}, "并行推进新架构讨论"), "")
        policy = {
            "trigger_for_architecture_discussion": True,
            "require_plan_review": True,
            "plan_cross_review_mode": "always",
            "s1_review_mode": "dual_s1_or_mixed",
            "required_prior_sources": ("community",),
        }
        with mock.patch(
            "synodx.interfaces.remote.desktop_plan_hook_runner.detect_onboarded_project_from_path",
            return_value=(Path("."), Path("cfg.json")),
        ), mock.patch(
            "synodx.interfaces.remote.desktop_plan_hook_runner.load_effective_config",
            return_value={"effective": {"project_id": "p"}},
        ), mock.patch(
            "synodx.interfaces.remote.desktop_plan_hook_runner.resolve_project_plan_review_policy",
            return_value=policy,
        ):
            stopped = evaluate_desktop_plan_hook("codex", {
                "hook_event_name": "UserPromptSubmit", "cwd": ".", "prompt": "不要再反复双审",
            })
            kept = evaluate_desktop_plan_hook("codex", {
                "hook_event_name": "UserPromptSubmit", "cwd": ".",
                "prompt": "为什么所有session的任务都这么慢？synodx 有实现了拆小包，并发处理的能力？",
            })
            fixed = evaluate_desktop_plan_hook("codex", {
                "hook_event_name": "UserPromptSubmit", "cwd": ".", "prompt": "执行安全清理后并行推进",
            })
        self.assertEqual(stopped, {})
        self.assertIn("coop_review_plan", kept["hookSpecificOutput"]["additionalContext"])
        self.assertIn("复用已批准父方案", fixed["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("coop_review_plan", fixed["hookSpecificOutput"]["additionalContext"])


class PlanReviewModeTests(unittest.TestCase):
    def test_explicit_on_disagreement_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "project.json"
            cfg.write_text(json.dumps({
                "schema": PROJECT_COOP_CONFIG_SCHEMA,
                "plan_cross_review_mode": "on_disagreement",
                "require_plan_review": True,
            }), encoding="utf-8")
            kept = resolve_project_plan_review_policy(
                root, {"require_plan_review": True, "plan_cross_review_mode": "on_disagreement"},
                project_config_path=cfg,
            )
            self.assertEqual(kept["plan_cross_review_mode"], "on_disagreement")
            self.assertEqual(kept["default_rounds"], 1)
            forced = resolve_project_plan_review_policy(
                root, {"require_plan_review": True, "plan_cross_review_mode": "always"},
                project_config_path=cfg,
            )
            self.assertEqual(forced["plan_cross_review_mode"], "always")
            cfg.write_text(json.dumps({
                "schema": PROJECT_COOP_CONFIG_SCHEMA, "require_plan_review": True,
            }), encoding="utf-8")
            defaulted = resolve_project_plan_review_policy(
                root, {"require_plan_review": True, "plan_cross_review_mode": "on_disagreement"},
                project_config_path=cfg,
            )
            self.assertEqual(defaulted["plan_cross_review_mode"], "always")
            with mock.patch(
                "synodx.orchestration.sessions.desktop_session_registration.read_project_layer_config",
                side_effect=OSError("unreadable"),
            ):
                fallback = resolve_project_plan_review_policy(
                    root, {"require_plan_review": True, "plan_cross_review_mode": "on_disagreement"},
                    project_config_path=cfg,
                )
            self.assertEqual(fallback["plan_cross_review_mode"], "always")


class StallCircuitTests(unittest.TestCase):
    def test_one_interrupted_head_stays_replaceable_at_threshold_two(self) -> None:
        plans = {
            "i2": _plan("frozen", supersedes="i1"),
            "i1": _plan("changes_requested", status="changes_requested"),
        }
        ev = evaluate_plan_review_stall(plans, "i2", max_review_stall_rounds=2)
        self.assertEqual(ev["consecutive_stall_rounds"], 1)
        self.assertEqual(ev["consecutive_non_converged_rounds"], 1)
        self.assertFalse(ev["non_converged_stalled"])
        gate = evaluate_plan_stall_blocked(plans, "i2", bound_rounds=2)
        self.assertFalse(gate["blocked"])
        self.assertTrue(gate["interrupted_head"])

    def test_three_non_converged_heads_block_supersede_until_owner_resume(self) -> None:
        plans = {
            "n3": _plan("frozen", supersedes="n2"),
            "n2": _plan("superseded", supersedes="n1"),
            "n1": _plan("r2_cross"),
        }
        ev = evaluate_plan_review_stall(plans, "n3", max_review_stall_rounds=3)
        self.assertEqual(ev["consecutive_stall_rounds"], 0)
        self.assertEqual(ev["consecutive_non_converged_rounds"], 3)
        self.assertTrue(ev["convergence_stalled"])
        self.assertTrue(ev["escalation_required"])
        gate = evaluate_plan_stall_blocked(plans, "n3", bound_rounds=3)
        self.assertTrue(gate["blocked"])
        self.assertTrue(gate["interrupted_head"])
        sup = evaluate_plan_stall_blocked(plans, "n2", bound_rounds=3)
        self.assertFalse(sup["blocked"])
        plans["n3"]["owner_stall_resumes"] = [{"actor_id": "owner", "reason": "go"}]
        resumed = evaluate_plan_stall_blocked(plans, "n3", bound_rounds=3)
        self.assertFalse(resumed["blocked"])
        self.assertTrue(resumed["resumed"])
        self.assertIn("non-converged/interrupted rounds", format_stall_escalation_message("n3", gate))

    def test_changes_requested_counter_is_unchanged(self) -> None:
        plans = {
            "c2": _plan("changes_requested", status="changes_requested", supersedes="c1"),
            "c1": _plan("changes_requested", status="changes_requested"),
        }
        ev = evaluate_plan_review_stall(plans, "c2", max_review_stall_rounds=2)
        self.assertEqual(ev["consecutive_stall_rounds"], 2)
        self.assertEqual(ev["consecutive_non_converged_rounds"], 0)
        self.assertTrue(ev["convergence_stalled"])
        self.assertFalse(ev["non_converged_stalled"])


class WorkingTreeScopeTests(unittest.TestCase):
    def _scope(self, args, write_set, eff=None):
        _args, _view, scope = resolve_working_tree_audit_scope(
            args, {"effective": eff or _eff(), "selection_policy": {}},
            write_set=write_set, project_root=None,
        )
        return scope

    def test_omitted_review_scope_grades_routine_then_milestone(self) -> None:
        implicit = SimpleNamespace(review_scope="major", _review_scope_explicit=False)
        small = self._scope(implicit, ["src/a.py"])
        self.assertEqual(small["effective_scope"], "routine")
        wide = [f"src/f{i}.py" for i in range(9)]
        milestone = self._scope(implicit, wide, _eff(milestone_enabled=True, milestone_min_formal_seats=1))
        self.assertEqual(milestone["effective_scope"], "milestone")
        capped = self._scope(implicit, wide, _eff(milestone_enabled=False))
        self.assertEqual(capped["effective_scope"], "major")
        self.assertEqual(capped["escalation_reason"], "write_set_exceeds_routine_limit")

    def test_fail_closed_upgrades_and_explicit_major_stay(self) -> None:
        implicit = SimpleNamespace(review_scope="major", _review_scope_explicit=False)
        protected = self._scope(implicit, ["AGENTS.md"])
        self.assertEqual(protected["escalation_reason"], "touches_protected_path")
        core = self._scope(implicit, ["synodx/interfaces/governance/verification.py"])
        self.assertEqual(core["escalation_reason"], "touches_core_gate_file")
        directory = self._scope(implicit, ["src/"])
        self.assertEqual(directory["effective_scope"], "major")
        self.assertEqual(directory["escalation_reason"], "directory_write_set_requires_major")
        constructed = self._scope(SimpleNamespace(review_scope="major"), ["src/a.py"])
        self.assertEqual(constructed["effective_scope"], "major")
        explicit = self._scope(
            SimpleNamespace(review_scope="major", _review_scope_explicit=True), ["src/a.py"],
        )
        self.assertEqual(explicit["effective_scope"], "major")
        risky = self._scope(
            SimpleNamespace(review_scope="major", _review_scope_explicit=False, task_trait="security"),
            ["src/a.py"],
        )
        self.assertEqual(risky["effective_scope"], "major")


if __name__ == "__main__":
    unittest.main()
