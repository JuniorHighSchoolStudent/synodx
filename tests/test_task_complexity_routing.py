"""Offline contract tests for deterministic task-complexity routing."""

import unittest

from synodx.task_complexity_router import (
    COMPLEXITY_LEVELS,
    COMPLEXITY_TO_ROLE,
    ESCALATION_CHAINS,
    ComplexityRoutingError,
    classify_task_complexity,
    next_escalation_role,
    parse_allowed_write_set_paths,
    parse_declared_complexity,
    resolve_exec_role_plan,
)


def _write_set_prompt(count):
    lines = ["## Allowed Write Set"]
    lines.extend(f"- `synodx/mod_{index}.py` (new file)" for index in range(count))
    return "\n".join(lines)


class ParseAllowedWriteSetPathsTests(unittest.TestCase):
    def test_backticked_bullets_with_notes(self):
        text = (
            "## Allowed Write Set\n"
            "- `synodx/foo.py` (new file)\n"
            "- `tests/test_foo.py` (new file)\n"
        )
        self.assertEqual(
            parse_allowed_write_set_paths(text),
            ["synodx/foo.py", "tests/test_foo.py"],
        )

    def test_plain_bullets_and_unique_order(self):
        text = (
            "# Allowed Write Set\n"
            "- synodx/foo.py (new file)\n"
            "- tests/test_foo.py\n"
            "- synodx/foo.py (duplicate)\n"
        )
        self.assertEqual(
            parse_allowed_write_set_paths(text),
            ["synodx/foo.py", "tests/test_foo.py"],
        )

    def test_stops_at_next_heading_and_collects_multiple_sections(self):
        text = (
            "## Allowed Write Set\n"
            "- `a/one.py` (new file)\n"
            "## Other Section\n"
            "- `ignored.py`\n"
            "### Allowed Write Set ###\n"
            "- b/two.py\n"
        )
        self.assertEqual(
            parse_allowed_write_set_paths(text), ["a/one.py", "b/two.py"]
        )

    def test_empty_and_missing_section(self):
        self.assertEqual(parse_allowed_write_set_paths(""), [])
        self.assertEqual(
            parse_allowed_write_set_paths("## Notes\n- `some/path.py`\n"), []
        )


class ParseDeclaredComplexityTests(unittest.TestCase):
    def test_case_insensitive_whole_line_values(self):
        self.assertEqual(parse_declared_complexity("complexity: simple"), "simple")
        self.assertEqual(parse_declared_complexity("Complexity: COMPLEX"), "complex")
        self.assertEqual(parse_declared_complexity("  COMPLEXITY : medium  "), "medium")
        self.assertEqual(parse_declared_complexity('complexity: "simple"'), "simple")

    def test_invalid_or_trailing_text_returns_none(self):
        self.assertIsNone(parse_declared_complexity("complexity: urgent"))
        self.assertIsNone(parse_declared_complexity("complexity: simple # note"))
        self.assertIsNone(parse_declared_complexity("# complexity: simple"))
        self.assertIsNone(parse_declared_complexity(""))


class ClassifyTaskComplexityTests(unittest.TestCase):
    def test_constants_shape(self):
        self.assertEqual(COMPLEXITY_LEVELS, ("simple", "medium", "complex"))
        self.assertEqual(
            COMPLEXITY_TO_ROLE,
            {"simple": "EXEC-E3", "medium": "EXEC-E2", "complex": "EXEC-E1"},
        )

    def test_explicit_override_wins_and_sets_source(self):
        info = classify_task_complexity(
            _write_set_prompt(9), explicit_complexity="simple"
        )
        self.assertEqual(info["complexity"], "simple")
        self.assertEqual(info["recommended_exec_role"], "EXEC-E3")
        self.assertEqual(info["source"], "explicit")
        self.assertEqual(info["escalation_chain"], list(ESCALATION_CHAINS["EXEC-E3"]))
        self.assertEqual(info["metrics"]["write_set_count"], 9)

    def test_invalid_explicit_complexity_raises_coded_error(self):
        with self.assertRaises(ComplexityRoutingError) as caught:
            classify_task_complexity("task", explicit_complexity="urgent")
        self.assertEqual(caught.exception.code, "invalid_complexity")

    def test_auto_explicit_falls_through_to_declaration(self):
        info = classify_task_complexity(
            "complexity: medium\n\nbody", explicit_complexity="auto"
        )
        self.assertEqual(info["source"], "prompt_declaration")
        self.assertEqual(info["complexity"], "medium")
        self.assertEqual(info["recommended_exec_role"], "EXEC-E2")

    def test_prompt_declaration_outranks_heuristic(self):
        info = classify_task_complexity(_write_set_prompt(8) + "\nComplexity: complex")
        self.assertEqual(info["source"], "prompt_declaration")
        self.assertEqual(info["complexity"], "complex")

    def test_simple_two_paths_maps_to_exec_e3(self):
        info = classify_task_complexity(_write_set_prompt(2))
        self.assertEqual(info["source"], "heuristic")
        self.assertEqual(info["complexity"], "simple")
        self.assertEqual(info["recommended_exec_role"], "EXEC-E3")
        self.assertEqual(info["escalation_chain"], ["EXEC-E3", "EXEC-E2", "EXEC-E1"])
        self.assertTrue(info["reasons"])

    def test_medium_three_to_five_paths_maps_to_exec_e2(self):
        for count in (3, 5):
            with self.subTest(count=count):
                info = classify_task_complexity(_write_set_prompt(count))
                self.assertEqual(info["complexity"], "medium")
                self.assertEqual(info["recommended_exec_role"], "EXEC-E2")
                self.assertEqual(info["escalation_chain"], ["EXEC-E2", "EXEC-E1"])

    def test_complex_six_paths_maps_to_exec_e1(self):
        info = classify_task_complexity(_write_set_prompt(6))
        self.assertEqual(info["complexity"], "complex")
        self.assertEqual(info["recommended_exec_role"], "EXEC-E1")
        self.assertEqual(info["escalation_chain"], ["EXEC-E1"])

    def test_complex_and_medium_signal_detection(self):
        complex_info = classify_task_complexity("Plan an architecture redesign.")
        self.assertEqual(complex_info["complexity"], "complex")
        self.assertIn("architecture redesign", complex_info["metrics"]["complex_signals"])
        medium_info = classify_task_complexity("Add an api route and dashboard ui.")
        self.assertEqual(medium_info["complexity"], "medium")
        self.assertEqual(len(medium_info["metrics"]["medium_signals"]), 2)

    def test_prompt_length_thresholds(self):
        self.assertEqual(classify_task_complexity("x" * 2199)["complexity"], "simple")
        self.assertEqual(classify_task_complexity("x" * 2200)["complexity"], "medium")
        self.assertEqual(classify_task_complexity("x" * 6000)["complexity"], "complex")

    def test_explicit_allowed_write_set_overrides_prompt_section(self):
        info = classify_task_complexity(
            _write_set_prompt(9), allowed_write_set=["one.py"]
        )
        self.assertEqual(info["metrics"]["write_set_count"], 1)
        self.assertEqual(info["complexity"], "simple")

    def test_metrics_match_prompt_text(self):
        info = classify_task_complexity("短任务")
        self.assertEqual(info["metrics"], {
            "prompt_chars": 3,
            "write_set_count": 0,
            "complex_signals": [],
            "medium_signals": [],
        })


class NextEscalationRoleTests(unittest.TestCase):
    def test_default_chain_walks_to_top(self):
        self.assertEqual(next_escalation_role("EXEC-E3"), "EXEC-E2")
        self.assertEqual(next_escalation_role("EXEC-E2"), "EXEC-E1")
        self.assertIsNone(next_escalation_role("EXEC-E1"))

    def test_custom_chain_and_unknown_role(self):
        self.assertEqual(next_escalation_role("A", ("A", "B", "C")), "B")
        self.assertIsNone(next_escalation_role("C", ("A", "B", "C")))
        self.assertIsNone(next_escalation_role("unknown"))


class ResolveExecRolePlanTests(unittest.TestCase):
    def test_auto_default_enables_escalation(self):
        plan = resolve_exec_role_plan("auto", _write_set_prompt(2))
        self.assertEqual(plan["mode"], "auto")
        self.assertEqual(plan["initial_roles"], ["EXEC-E3"])
        self.assertEqual(plan["escalation_chain"], ["EXEC-E3", "EXEC-E2", "EXEC-E1"])
        self.assertTrue(plan["auto_escalate"])
        self.assertEqual(plan["classification"]["source"], "heuristic")

    def test_auto_with_escalation_disabled(self):
        plan = resolve_exec_role_plan(" auto ", "task", auto_escalate=False)
        self.assertEqual(plan["escalation_chain"], ["EXEC-E3"])
        self.assertFalse(plan["auto_escalate"])

    def test_auto_honors_explicit_complexity(self):
        plan = resolve_exec_role_plan(
            "auto", "task", explicit_complexity="complex", auto_escalate=False
        )
        self.assertEqual(plan["initial_roles"], ["EXEC-E1"])
        self.assertEqual(plan["escalation_chain"], ["EXEC-E1"])

    def test_explicit_role_defaults_to_no_escalation(self):
        plan = resolve_exec_role_plan("EXEC-E3", "task")
        self.assertEqual(plan["mode"], "explicit")
        self.assertEqual(plan["initial_roles"], ["EXEC-E3"])
        self.assertEqual(plan["escalation_chain"], ["EXEC-E3"])
        self.assertFalse(plan["auto_escalate"])
        self.assertIsNone(plan["classification"])

    def test_explicit_role_with_auto_escalate(self):
        plan = resolve_exec_role_plan("EXEC-E3", "task", auto_escalate=True)
        self.assertEqual(plan["escalation_chain"], ["EXEC-E3", "EXEC-E2", "EXEC-E1"])
        plan = resolve_exec_role_plan("EXEC-E2", "task", auto_escalate=True)
        self.assertEqual(plan["escalation_chain"], ["EXEC-E2", "EXEC-E1"])

    def test_explicit_multi_role_with_and_without_escalation(self):
        plan = resolve_exec_role_plan(
            "EXEC-E3, EXEC-E2", "task", auto_escalate=True
        )
        self.assertEqual(plan["escalation_chain"], ["EXEC-E3", "EXEC-E2"])
        plan = resolve_exec_role_plan("EXEC-E3, EXEC-E2", "task")
        self.assertEqual(plan["escalation_chain"], ["EXEC-E3", "EXEC-E2"])


if __name__ == "__main__":
    unittest.main()
