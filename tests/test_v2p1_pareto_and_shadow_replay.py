"""WP-V2P1-2: Pareto calibration, HarnessTax, shadow replay, and analytics CLI."""

import argparse
import ast
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.governance import arch_layer_catalog
from synodx.interfaces.cli import cli
from synodx.storage.analytics.dispatch_analytics import resolve_dispatch_telemetry_path
from synodx.policy.routing import pareto_harness_tax as pht
from synodx.interfaces.governance.verification import KNOWN_CLI_SUBCOMMANDS

ROOT = Path(__file__).resolve().parent.parent


def _rec(ts, *, dispatch_id="d1", attempt_index=0, role="EXEC-E1",
         pool="pool-a", model="m1", task_trait="logic", dispatch_kind=None,
         ok=True, verification_ok=None, timed_out=False, fault_kind=None,
         duration_ms=1000, cost_source="pricing_table", cost_usd=0.1,
         input_tokens=100, output_tokens=10, project_id="proj"):
    row = {
        "ts": ts, "dispatch_id": dispatch_id, "attempt_index": attempt_index,
        "role": role, "pool": pool, "model": model,
        "ok": ok, "timed_out": timed_out, "duration_ms": duration_ms,
        "project_id": project_id,
    }
    if task_trait is not None:
        row["task_trait"] = task_trait
    if dispatch_kind is not None:
        row["dispatch_kind"] = dispatch_kind
    if verification_ok is not None:
        row["verification_ok"] = verification_ok
    if fault_kind is not None:
        row["fault_kind"] = fault_kind
    if cost_source is not None:
        row["cost_estimate"] = {"cost_source": cost_source, "cost_usd": cost_usd}
    if input_tokens is not None or output_tokens is not None:
        row["token_usage"] = {"input_tokens": input_tokens,
                              "output_tokens": output_tokens}
    return row


def _arm(payload, pool, model="m1"):
    for arm in payload["arms"]:
        if (arm["pool"], arm["model"]) == (pool, model):
            return arm
    raise AssertionError(f"arm not found: {pool}/{model}")


def _by_pool(rows, pool):
    return [row for row in rows if row["pool"] == pool]


class ParetoCalibrationTests(unittest.TestCase):
    def test_72h_weight_exact_halving(self):
        rows = [_rec(0, dispatch_id="old", verification_ok=True),
                _rec(259200, dispatch_id="new", verification_ok=False)]
        payload = pht.evaluate_pareto_calibration(
            rows, now_ts=259200, half_life_sec=259200.0)
        arm = _arm(payload, "pool-a")
        self.assertEqual(payload["schema"], "pareto-calibration/1")
        self.assertAlmostEqual(arm["weight_sum"], 1.5)
        self.assertAlmostEqual(arm["effective_pass_rate"], 1.0 / 3.0)
        self.assertAlmostEqual(arm["pass_rate_verified_weight_share"], 1.0)
        self.assertAlmostEqual(arm["p50_latency_sec"], 1.0)
        self.assertAlmostEqual(arm["p90_latency_sec"], 1.0)

    def test_all_failures_p_min_guards_zero_division(self):
        payload = pht.evaluate_pareto_calibration(
            [_rec(100, ok=False, verification_ok=False,
                  cost_source="pricing_table", cost_usd=0.1)],
            now_ts=100)
        arm = _arm(payload, "pool-a")
        self.assertEqual(arm["effective_pass_rate"], 0.0)
        self.assertEqual(arm["eff_lambda"], 0.0005)
        self.assertAlmostEqual(arm["expected_total_cost_j"], 3.01)

    def test_output_tokens_zero_falls_back_to_declared_prior(self):
        payload = pht.evaluate_pareto_calibration(
            [_rec(100, input_tokens=100, output_tokens=0)], now_ts=100)
        arm = _arm(payload, "pool-a")
        self.assertEqual(arm["token_ratio_sample_count"], 0)
        self.assertIsNone(arm["mean_in_out_ratio"])
        self.assertEqual(arm["harness_tax_source"], "declared_prior")
        self.assertEqual(arm["harness_tax_factor"], 1.0)
        bool_payload = pht.evaluate_pareto_calibration(
            [_rec(100, input_tokens=True, output_tokens=10)], now_ts=100)
        self.assertEqual(_arm(bool_payload, "pool-a")["harness_tax_source"],
                         "declared_prior")

    def test_cost_sources_and_no_double_tax(self):
        rows = [
            _rec(100, pool="priced", cost_source="pricing_table", cost_usd=0.20,
                 input_tokens=400, output_tokens=10),
            _rec(100, dispatch_id="d2", pool="free", cost_source="free_tier_policy",
                 cost_usd=9.9, input_tokens=400, output_tokens=10),
            _rec(100, dispatch_id="d3", pool="unit", cost_source="unit_estimate",
                 cost_usd=0.10, input_tokens=400, output_tokens=10),
            _rec(100, dispatch_id="d4", pool="mixed", cost_source="pricing_table",
                 cost_usd=0.20, input_tokens=400, output_tokens=10),
            _rec(100, dispatch_id="d4", attempt_index=1, pool="mixed",
                 cost_source="unit_estimate", cost_usd=0.10,
                 input_tokens=400, output_tokens=10),
        ]
        payload = pht.evaluate_pareto_calibration(rows, now_ts=100)
        priced, free, unit, mixed = (_arm(payload, name)
                                     for name in ("priced", "free", "unit", "mixed"))
        for arm in (priced, free, unit, mixed):
            self.assertEqual(arm["harness_tax_source"], "empirical")
            self.assertAlmostEqual(arm["mean_in_out_ratio"], 40.0)
            self.assertAlmostEqual(arm["harness_tax_factor"], 4.0)
        self.assertAlmostEqual(priced["mean_observed_cost_usd"], 0.20)
        self.assertAlmostEqual(priced["adjusted_cost_usd"], 0.20)
        self.assertAlmostEqual(free["mean_observed_cost_usd"], 0.0)
        self.assertAlmostEqual(free["adjusted_cost_usd"], 0.0)
        self.assertAlmostEqual(unit["mean_observed_cost_usd"], 0.10)
        self.assertAlmostEqual(unit["adjusted_cost_usd"], 0.40)
        self.assertAlmostEqual(mixed["mean_observed_cost_usd"], 0.15)
        self.assertAlmostEqual(mixed["adjusted_cost_usd"], 0.30)

    def test_timeout_threshold_step_030_vs_031(self):
        rows = []
        for pool, timeouts in (("p30", 30), ("p31", 31)):
            for index in range(100):
                rows.append(_rec(100, dispatch_id=f"{pool}-{index}", pool=pool,
                                 timed_out=index < timeouts,
                                 verification_ok=True, cost_usd=0.1))
        payload = pht.evaluate_pareto_calibration(rows, now_ts=100)
        a30, a31 = _arm(payload, "p30"), _arm(payload, "p31")
        self.assertAlmostEqual(a30["timeout_rate"], 0.30)
        self.assertAlmostEqual(a31["timeout_rate"], 0.31)
        self.assertEqual(a30["eff_lambda"], 0.0005)
        self.assertEqual(a31["eff_lambda"], 0.005)
        self.assertAlmostEqual(a30["expected_total_cost_j"], 0.1005)
        self.assertAlmostEqual(a31["expected_total_cost_j"], 0.105)

    def test_unknown_cost_incomparable_not_dominating(self):
        rows = [
            _rec(100, dispatch_id="d1", pool="expensive", cost_usd=0.5,
                 verification_ok=True),
            _rec(100, dispatch_id="d2", pool="cheap", cost_usd=0.1,
                 verification_ok=True),
            _rec(100, dispatch_id="d3", pool="unknown", cost_source="unknown",
                 cost_usd=None, duration_ms=100, verification_ok=True),
        ]
        payload = pht.evaluate_pareto_calibration(rows, now_ts=100)
        frontier = _by_pool(payload["frontier"], "cheap")
        dominated = _by_pool(payload["dominated_arms"], "expensive")
        incomparable = _by_pool(payload["incomparable_arms"], "unknown")
        self.assertEqual(len(frontier), 1)
        self.assertEqual(payload["frontier"], frontier)
        self.assertEqual(len(dominated), 1)
        self.assertEqual(dominated[0]["dominated_by"],
                         [{"pool": "cheap", "model": "m1"}])
        self.assertEqual(len(incomparable), 1)
        self.assertEqual(incomparable[0]["reason"], "unknown_cost")
        self.assertFalse(incomparable[0]["cost_known"])
        self.assertIsNone(incomparable[0]["mean_observed_cost_usd"])
        self.assertIsNone(incomparable[0]["adjusted_cost_usd"])

    def test_identical_vectors_mutually_non_dominating(self):
        rows = [
            _rec(100, dispatch_id="d1", pool="alpha", verification_ok=True),
            _rec(100, dispatch_id="d2", pool="beta", verification_ok=True),
        ]
        payload = pht.evaluate_pareto_calibration(rows, now_ts=100)
        self.assertEqual([arm["pool"] for arm in payload["frontier"]],
                         ["alpha", "beta"])
        self.assertEqual(payload["dominated_arms"], [])
        self.assertEqual(payload["incomparable_arms"], [])

    def test_local_zero_weight_protection_and_missing_metrics(self):
        self.assertIsNone(pht._weighted_mean([]))
        self.assertIsNone(pht._weighted_mean([(0.0, 1.0)]))
        self.assertIsNone(pht._weighted_quantile([(0.0, 1.0)], 0.5))
        underflow = pht.evaluate_pareto_calibration(
            [_rec(0, duration_ms=1000, verification_ok=True)],
            now_ts=259200 * 2000)
        arm = _arm(underflow, "pool-a")
        self.assertIsNone(arm["effective_pass_rate"])
        self.assertIsNone(arm["timeout_rate"])
        self.assertIsNone(arm["p50_latency_sec"])
        self.assertFalse(arm["cost_known"])
        missing = pht.evaluate_pareto_calibration(
            [_rec(100, duration_ms=None, ok=None, verification_ok=None,
                  cost_source="pricing_table", cost_usd=0.2)], now_ts=100)
        row = missing["incomparable_arms"][0]
        self.assertTrue(row["cost_known"])
        self.assertEqual(row["reason"], "missing_metrics")
        self.assertIsNone(row["expected_total_cost_j"])
        self.assertIsNone(row["p90_latency_sec"])

    def test_weighted_quantiles_and_verified_share(self):
        rows = [_rec(100, dispatch_id=f"d{i}", duration_ms=ms,
                     verification_ok=True, ok=False, cost_usd=0.1)
                for i, ms in enumerate((1000, 2000, 3000, 4000))]
        payload = pht.evaluate_pareto_calibration(rows, now_ts=100)
        arm = _arm(payload, "pool-a")
        self.assertAlmostEqual(arm["p50_latency_sec"], 2.0)
        self.assertAlmostEqual(arm["p90_latency_sec"], 4.0)
        self.assertEqual(arm["effective_pass_rate"], 1.0)
        self.assertEqual(arm["pass_rate_verified_weight_share"], 1.0)
        fallback = pht.evaluate_pareto_calibration(
            [_rec(100, ok=True, verification_ok=None)], now_ts=100)
        self.assertEqual(_arm(fallback, "pool-a")["effective_pass_rate"], 1.0)
        self.assertEqual(_arm(fallback, "pool-a")[
            "pass_rate_verified_weight_share"], 0.0)
        with self.assertRaises(ValueError):
            pht.evaluate_pareto_calibration(rows, now_ts=100.5)

    def test_non_bool_verification_ok_never_falls_back_to_ok(self):
        for bad in ('false', 1, 0):
            self.assertEqual(
                pht._pass_value({'verification_ok': bad, 'ok': True}), (None, False))
        payload = pht.evaluate_pareto_calibration(
            [_rec(100, verification_ok='false', ok=True)], now_ts=100)
        arm = _arm(payload, 'pool-a')
        self.assertIsNone(arm['effective_pass_rate'])
        self.assertIsNone(arm['pass_rate_verified_weight_share'])

    def test_role_kind_and_task_trait_grouping(self):
        rows = [
            _rec(100, dispatch_id="d1", role="EXEC-E1", pool="p1"),
            _rec(100, dispatch_id="d2", role="work", pool="p2"),
            _rec(100, dispatch_id="d3", role="REVIEW-SPEC", pool="p3"),
            _rec(100, dispatch_id="d4", role="SUP-1", pool="p4"),
            _rec(100, dispatch_id="d5", role="ADVISORY-X", pool="p5"),
            _rec(100, dispatch_id="d6", role="CUSTOM", pool="p6",
                 task_trait="novel"),
            _rec(100, dispatch_id="d7", role="CUSTOM", pool="p7",
                 task_trait=None, dispatch_kind="audit"),
        ]
        payload = pht.evaluate_pareto_calibration(rows, now_ts=100)
        groups = {(arm["role_kind"], arm["task_trait"]) for arm in payload["arms"]}
        self.assertEqual(groups, {("exec", "logic"), ("audit", "logic"),
                                  ("other", "novel"), ("audit", "unknown")})
        self.assertNotIn(("other", "logic"), groups)

    def test_deterministic_ordering_and_markdown(self):
        rows = [
            _rec(100, dispatch_id="d1", pool="z-pool", cost_usd=0.2,
                 duration_ms=500, verification_ok=True),
            _rec(100, dispatch_id="d2", pool="a-pool", cost_usd=0.1,
                 duration_ms=1000, verification_ok=True),
        ]
        payload = pht.evaluate_pareto_calibration(rows, now_ts=100)
        self.assertEqual([arm["pool"] for arm in payload["frontier"]],
                         ["a-pool", "z-pool"])
        self.assertEqual([arm["pool"] for arm in payload["advisory_recommendations"]],
                         ["a-pool"])
        text = pht.format_pareto_markdown(payload)
        self.assertIn("Pareto Calibration (pareto-calibration/1)", text)
        self.assertIn("a-pool", text)


class ShadowReplayTests(unittest.TestCase):
    def test_cold_start_unreplayable(self):
        payload = pht.evaluate_shadow_replay([_rec(100, verification_ok=True)])
        self.assertEqual(payload["schema"], "shadow-replay/1")
        self.assertEqual(payload["method"],
                         "historical_observation_walk_forward_simulation")
        self.assertEqual(payload["disclaimer"],
                         "counterfactual_estimate_not_measured_savings_terminal_attempt_only")
        self.assertEqual(payload["total_decisions"], 1)
        self.assertEqual(payload["replayed_decisions"], 0)
        self.assertEqual(payload["unreplayable_decisions"], 1)
        self.assertEqual(payload["coverage_ratio"], 0.0)
        self.assertIsNone(payload["cost_paired"]["baseline_cost_usd"])
        self.assertIsNone(payload["cost_paired"]["simulated_cost_usd"])
        self.assertIsNone(payload["pass_paired"]["baseline_pass_rate"])
        self.assertIsNone(payload["timeout_paired"]["simulated_timeout_rate"])
        self.assertIn("Shadow Replay", pht.format_shadow_replay_markdown(payload))

    def test_same_second_dedup_picks_max_attempt(self):
        rows = [
            _rec(50, dispatch_id="seed", cost_usd=0.1, verification_ok=True),
            _rec(100, dispatch_id="d1", attempt_index=0, ok=False, cost_usd=0.9),
            _rec(100, dispatch_id="d1", attempt_index=1, ok=True, cost_usd=0.1),
        ]
        payload = pht.evaluate_shadow_replay(rows)
        self.assertEqual(payload["total_decisions"], 2)
        self.assertEqual(len(payload["decisions"]), 2)
        terminal = payload["decisions"][-1]
        self.assertEqual(terminal["attempt_index"], 1)
        self.assertAlmostEqual(terminal["baseline_cost_usd"], 0.1)
        self.assertAlmostEqual(terminal["baseline_pass_rate"], 1.0)

    def test_future_records_never_change_past_decisions(self):
        early = [
            _rec(10, dispatch_id="seed", pool="pool-a", cost_usd=0.1,
                 verification_ok=True),
            _rec(20, dispatch_id="d20", pool="pool-a", cost_usd=0.1,
                 verification_ok=True),
            _rec(30, dispatch_id="d30", cost_source="unknown", cost_usd=None,
                 verification_ok=True),
        ]
        future = [
            _rec(40, dispatch_id="d40", pool="cheap-future", cost_usd=0.001,
                 verification_ok=True),
            _rec(50, dispatch_id="d50", pool="cheap-future", cost_usd=0.001,
                 verification_ok=True),
        ]
        before = pht.evaluate_shadow_replay(early)
        after = pht.evaluate_shadow_replay(early + future)
        past_before = [row for row in before["decisions"] if row["ts"] <= 30]
        past_after = [row for row in after["decisions"] if row["ts"] <= 30]
        self.assertEqual(past_before, past_after)
        self.assertEqual(past_before[-1]["selected"]["pool"], "pool-a")
        self.assertAlmostEqual(past_before[-1]["simulated_cost_usd"], 0.1)

    def test_simulated_cost_is_mean_observed_not_j(self):
        rows = [
            _rec(10, dispatch_id="seed", cost_source="unit_estimate", cost_usd=0.1,
                 input_tokens=400, output_tokens=10, verification_ok=True),
            _rec(20, dispatch_id="d20", cost_source="unit_estimate", cost_usd=0.1,
                 input_tokens=400, output_tokens=10, verification_ok=True),
        ]
        payload = pht.evaluate_shadow_replay(rows)
        terminal = payload["decisions"][-1]
        self.assertTrue(terminal["replayed"])
        self.assertAlmostEqual(terminal["simulated_cost_usd"], 0.1)
        self.assertGreater(terminal["selected"]["expected_total_cost_j"], 0.4)
        self.assertEqual(terminal["baseline_cost_usd"], 0.1)
        self.assertAlmostEqual(payload["cost_paired"]["baseline_cost_usd"], 0.1)
        self.assertAlmostEqual(payload["cost_paired"]["simulated_cost_usd"], 0.1)

    def test_empty_and_unknown_cost_return_none(self):
        empty = pht.evaluate_shadow_replay([])
        self.assertEqual(empty["total_decisions"], 0)
        self.assertIsNone(empty["coverage_ratio"])
        self.assertIsNone(empty["cost_paired"]["baseline_cost_usd"])
        self.assertIsNone(empty["pass_paired"]["simulated_pass_rate"])
        self.assertIsNone(empty["timeout_paired"]["baseline_timeout_rate"])
        unknown = pht.evaluate_shadow_replay([
            _rec(10, dispatch_id="a", cost_source="unknown", cost_usd=None),
            _rec(20, dispatch_id="b", cost_source="unknown", cost_usd=None),
        ])
        self.assertEqual(unknown["replayed_decisions"], 0)
        self.assertIsNone(unknown["cost_paired"]["simulated_cost_usd"])
        replayed_unknown_base = pht.evaluate_shadow_replay([
            _rec(10, dispatch_id="seed", cost_usd=0.1, verification_ok=True),
            _rec(20, dispatch_id="d20", cost_source="unknown", cost_usd=None,
                 verification_ok=True),
        ])
        self.assertEqual(replayed_unknown_base["unknown_cost_decisions"], 1)
        self.assertIsNone(replayed_unknown_base["cost_paired"]["baseline_cost_usd"])
        self.assertIsNotNone(replayed_unknown_base["pass_paired"]["simulated_pass_rate"])


class CliAndArchitectureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        path = resolve_dispatch_telemetry_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [_rec(1000, dispatch_id="seed", project_id=self.root.name,
                     cost_usd=0.1, verification_ok=True),
                _rec(2000, dispatch_id="d2", project_id=self.root.name,
                     cost_usd=0.1, verification_ok=True)]
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n",
                        encoding="utf-8")

    def _run(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = cli.main([str(part) for part in argv])
        text = stdout.getvalue()
        return code, text

    def test_mode_and_format_conflicts(self):
        base = ('analytics', '--project-root', self.root)
        for extra, error_code in (
            (('--pareto', '--report', '--json'), 'conflicting_analytics_modes'),
            (('--pareto', '--shadow-replay', '--json'), 'conflicting_analytics_modes'),
            (('--shadow-replay', '--bootstrap-summary', '--json'),
             'conflicting_analytics_modes'),
            (('--pareto', '--json', '--format', 'md'), 'conflicting_format_options'),
            (('--shadow-replay', '--json', '--format', 'markdown'),
             'conflicting_format_options'),
        ):
            code, text = self._run(*base, *extra)
            self.assertEqual(code, 2, extra)
            self.assertEqual(json.loads(text)["error_code"], error_code, extra)

    def test_markdown_alias_output_and_now_ts(self):
        base = ('analytics', '--project-root', self.root)
        md_out, md_text = self.root / "out.md", self.root / "out2.md"
        # Alias equivalence requires identical input even across a second boundary.
        instant = ('--now-ts', '12345')
        code, _ = self._run(*base, '--pareto', '--format', 'md', *instant,
                            '--output', md_out)
        self.assertEqual(code, 0)
        code, _ = self._run(*base, '--pareto', '--format', 'markdown', *instant,
                            '--output', md_text)
        self.assertEqual(code, 0)
        self.assertEqual(md_out.read_text(encoding='utf-8'),
                         md_text.read_text(encoding='utf-8'))
        self.assertIn('# Pareto Calibration', md_out.read_text(encoding='utf-8'))
        json_out = self.root / "out.json"
        code, _ = self._run(*base, '--pareto', '--json', '--now-ts', '12345',
                            '--output', json_out)
        self.assertEqual(code, 0)
        body = json.loads(json_out.read_text(encoding='utf-8'))
        self.assertEqual(body['schema'], 'pareto-calibration/1')
        self.assertEqual(body['now_ts'], 12345)
        shadow_out = self.root / "shadow.json"
        code, _ = self._run(*base, '--shadow-replay', '--json',
                            '--output', shadow_out)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(shadow_out.read_text(
            encoding='utf-8'))['schema'], 'shadow-replay/1')
        shadow_md = self.root / "shadow.md"
        code, _ = self._run(*base, '--shadow-replay', '--format', 'md',
                            '--output', shadow_md)
        self.assertEqual(code, 0)
        self.assertIn('# Shadow Replay', shadow_md.read_text(encoding='utf-8'))

    def test_shadow_replay_now_ts_does_not_shift_telemetry_cutoff(self):
        path = resolve_dispatch_telemetry_path(self.root)
        rows = [_rec(1700000000, dispatch_id="seed", project_id=self.root.name,
                     cost_usd=0.1, verification_ok=True),
                _rec(1700000010, dispatch_id="d2", project_id=self.root.name,
                     cost_usd=0.1, verification_ok=True)]
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n",
                        encoding="utf-8")
        base = ('analytics', '--project-root', self.root)
        outputs = []
        with mock.patch('time.time', return_value=1700000100):
            for now_ts in ('1700000010', '1703000010'):
                out = self.root / f"shadow-{now_ts}.json"
                code, _ = self._run(*base, '--shadow-replay', '--json',
                                    '--now-ts', now_ts, '--output', out)
                self.assertEqual(code, 0)
                outputs.append(json.loads(out.read_text(encoding='utf-8')))
            pareto_out = self.root / "pareto.json"
            code, _ = self._run(*base, '--pareto', '--json',
                                '--now-ts', '1700000010', '--output', pareto_out)
            self.assertEqual(code, 0)
        first, second = outputs
        self.assertEqual(first['schema'], 'shadow-replay/1')
        self.assertEqual(first['total_decisions'], 2)
        self.assertEqual(first['replayed_decisions'], 1)
        self.assertEqual(first, second)
        self.assertEqual(json.loads(pareto_out.read_text(
            encoding='utf-8'))['now_ts'], 1700000010)

    def test_top_level_subcommand_invariant_and_parser_flags(self):
        actions = [action for action in cli.parser()._actions
                   if isinstance(action, argparse._SubParsersAction)]
        self.assertEqual(len(actions), 1)
        live = set(actions[0].choices)
        self.assertEqual(len(KNOWN_CLI_SUBCOMMANDS), 32)
        self.assertEqual(live, set(KNOWN_CLI_SUBCOMMANDS))
        analytics = actions[0].choices['analytics']
        dests = {action.dest for action in analytics._actions}
        self.assertTrue({'pareto', 'shadow_replay', 'now_ts'} <= dests)
        fmt = next(action for action in analytics._actions
                   if action.dest == 'format')
        self.assertEqual(set(fmt.choices), {'text', 'md', 'markdown', 'json'})

    def test_layer2_pure_and_catalog_registration(self):
        self.assertEqual(arch_layer_catalog.PHYSICAL_LAYER_PACKAGES['policy'], 2)
        self.assertEqual(arch_layer_catalog._layer_index_for_parts(
            ('policy', 'pareto_harness_tax.py')), 1)
        audit = arch_layer_catalog.audit_architecture_catalog_and_imports(ROOT)
        self.assertTrue(audit['aligned'])
        self.assertEqual(audit['dependency_violations'], [])
        layer2 = next(layer for layer in audit['layers']
                      if layer['layer_id'] == '2_scheduler_quorum_and_config')
        self.assertIn('synodx/policy/routing/pareto_harness_tax.py', layer2['modules'])
        source = (ROOT / 'synodx/policy/routing/pareto_harness_tax.py').read_text(
            encoding='utf-8')
        tree = ast.parse(source)
        imports = [node for node in ast.walk(tree)
                   if isinstance(node, (ast.Import, ast.ImportFrom))]
        for node in imports:
            names = ([alias.name for alias in node.names]
                     if isinstance(node, ast.Import)
                     else [node.module or ''])
            self.assertFalse(any(name.startswith('synodx') for name in names))
        self.assertNotIn('time.time', source)
        self.assertNotIn('open(', source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(node.end_lineno - node.lineno + 1, 100,
                                     node.name)
        for cli_file in ('cli_analytics_report.py', 'cli_json_and_parsers.py'):
            text = (ROOT / 'synodx/interfaces/cli' / cli_file).read_text(
                encoding='utf-8')
            self.assertNotIn('pareto_harness_tax', text)


if __name__ == '__main__':
    unittest.main()
