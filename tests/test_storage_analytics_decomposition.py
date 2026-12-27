"""Decomposition contract tests for WP-P3-3-ANALYTICS-COST-DECOMPOSITION."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import dispatch_analytics as da
from synodx.cost_quota_policy import PRICING_CATALOG_SCHEMA
from synodx.dispatch_analytics import (
    build_execution_cost_report,
    summarize_dispatch_analytics,
)
from synodx.storage import (
    analytics_cost_report,
    analytics_pricing_catalog,
    analytics_report_facts,
    analytics_report_strata,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
STORAGE_DIR = REPO_ROOT / "synodx" / "storage"
BASELINE_DISPATCH_ANALYTICS_LINES = 3677
NET_REDUCTION_MIN = 800

_SUBMODULES = {
    "analytics_pricing_catalog.py": analytics_pricing_catalog,
    "analytics_report_facts.py": analytics_report_facts,
    "analytics_report_strata.py": analytics_report_strata,
    "analytics_cost_report.py": analytics_cost_report,
}

_MOVED_SYMBOLS = {
    analytics_pricing_catalog: (
        "_optional_str", "_slice_effective_pricing_table", "_load_local_pricing_catalog",
        "_merge_validated_pricing_sources", "resolve_local_pricing_context",
        "_load_slice_pricing_context",
    ),
    analytics_report_facts: (
        "_REPORT_PROFILE_FIELDS", "_is_audit_role", "_record_credit",
        "_report_pool_enabled", "_report_enabled_pools", "_report_prior_entries",
        "_report_prior_credit", "_report_split_pool_key", "_report_new_pool_facts",
        "_report_add_raw_member", "_report_profile_fields", "_report_merge_profile",
        "_report_record_profile", "_report_model_list", "_report_pool_model_list",
        "_report_pool_include_restricted", "_report_model_allowed",
        "_report_collect_observed_profiles", "_report_collect_observed_facts",
        "_report_normalize_tier", "_report_probed_tier_value",
        "_report_preview_probed_tier", "_report_collect_matrix_probed_tiers",
        "_report_collect_preview_facts", "_report_collect_config_facts",
        "_report_collect_prior_facts", "_report_filter_members",
        "_report_find_prior_entry", "_report_model_tier", "_report_official_tier",
        "_report_wildcard_pool_active", "_report_resolve_pool_facts",
    ),
    analytics_report_strata: (
        "_drift_attribution", "_report_concrete_audit_seats",
        "_report_pool_matches_binding", "_report_audit_role_rank",
        "_report_model_matches_binding", "_report_model_clears_audit_seat",
        "_report_pool_audit_seat_eligible", "_report_pool_role_eligible",
        "_report_stratum_universe", "_report_record_in_stratum",
        "_report_stratum_records", "_report_stratum_counts", "_report_pool_weight",
        "_report_strata",
    ),
    analytics_cost_report: (
        "_EXECUTION_COST_REPORT_SCHEMA", "_AUDIT_VERDICTS", "_TOKEN_TOTAL_KEYS",
        "_report_effective_config", "_report_public_prior", "_report_public_prior_safe",
        "_report_public_prior_strict", "_report_policy_digest",
        "_report_verdicts_and_failures", "_report_token_sums", "_report_cost_summary",
        "_report_seat_row", "_report_by_seat", "_resolve_report_pricing_inputs",
    ),
}


def _function_line_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _write_pricing_catalog(state_dir: Path, *, input_usd: float = 1.0, output_usd: float = 2.0) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "pricing-catalog.json").write_text(json.dumps({
        "schema": PRICING_CATALOG_SCHEMA,
        "catalog_version": "v1",
        "entries": {
            "pool-a:model-a": {
                "input_per_1m_usd": input_usd,
                "output_per_1m_usd": output_usd,
            },
        },
    }), encoding="utf-8")


def _append_telemetry(root: Path, state_dir: Path, row: dict) -> None:
    path = da.resolve_dispatch_telemetry_path(root, state_dir=state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    base = {
        "schema": da.DISPATCH_TELEMETRY_SCHEMA,
        "ts": 1000,
        "pool": "pool-a",
        "model": "model-a",
        "role": "EXEC-E1",
        "project_id": "proj-test",
        "attempt_index": 1,
        "ok": True,
        "task_terminal": True,
    }
    base.update(row)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(base, ensure_ascii=False) + "\n")


class DecompositionSizeAndBoundaryTests(unittest.TestCase):
    def test_module_and_function_line_limits_and_net_reduction(self) -> None:
        for filename, module in _SUBMODULES.items():
            path = STORAGE_DIR / filename
            lines = path.read_text(encoding="utf-8").splitlines()
            cap = 320 if module is analytics_pricing_catalog else 380
            self.assertLessEqual(len(lines), cap, f"{filename} exceeds {cap}L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, 100, f"{filename}:{name} exceeds 100L")
        da_path = REPO_ROOT / "synodx" / "dispatch_analytics.py"
        da_lines = len(da_path.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(
            da_lines, BASELINE_DISPATCH_ANALYTICS_LINES - NET_REDUCTION_MIN,
            f"dispatch_analytics.py net reduction < {NET_REDUCTION_MIN}L",
        )
        for name, size in _function_line_spans(da_path):
            self.assertLessEqual(size, 100, f"dispatch_analytics.py:{name} exceeds 100L")

    def test_reexport_identity_and_no_upward_imports(self) -> None:
        for module, symbols in _MOVED_SYMBOLS.items():
            for symbol in symbols:
                self.assertIs(getattr(da, symbol), getattr(module, symbol), symbol)
        for filename in _SUBMODULES:
            tree = ast.parse((STORAGE_DIR / filename).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.ImportFrom):
                    names.append(node.module or "")
                elif isinstance(node, ast.Import):
                    names.extend(alias.name for alias in node.names)
                for name in names:
                    self.assertNotIn("dispatch_analytics", name)
                    self.assertNotIn("trace", name.lower())

    def test_independent_import_orders_in_fresh_subprocesses(self) -> None:
        orders = (
            "import synodx.storage.analytics_cost_report; "
            "import synodx.dispatch_analytics",
            "import synodx.dispatch_analytics; "
            "import synodx.storage.analytics_cost_report",
        )
        check = (
            "assert synodx.dispatch_analytics._report_strata "
            "is synodx.storage.analytics_report_strata._report_strata\n"
            "assert synodx.dispatch_analytics.resolve_local_pricing_context "
            "is synodx.storage.analytics_pricing_catalog.resolve_local_pricing_context\n"
        )
        for order in orders:
            with self.subTest(order=order):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


class DecompositionRuntimeBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / ".synodx"
        _write_pricing_catalog(self.state, input_usd=1.0, output_usd=2.0)

    def _split_usage(self, inp: int = 1000, out: int = 500) -> dict:
        return {
            "usage_source": "runtime_reported",
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": inp + out,
        }

    def test_dispatch_analytics_pricing_monkeypatch_is_fully_effective(self) -> None:
        _append_telemetry(self.root, self.state, {
            "dispatch_id": "d-patch", "slice_id": "slice-patch",
            "token_usage": self._split_usage(), "credit_multiplier": 1.0,
        })

        def fake_local_context(project_root, **kwargs):
            del project_root, kwargs
            return {
                "pricing_table": {"pool-a:model-a": {
                    "input_per_1m_usd": 5.0, "output_per_1m_usd": 10.0}},
                "pricing_catalog_status": "loaded",
                "pricing_catalog_error": None,
                "allow_prior_fallback": True,
                "pricing_catalog_digest": "sha256:patched",
            }

        with mock.patch.object(da, "resolve_local_pricing_context", side_effect=fake_local_context) as patched:
            report = build_execution_cost_report(
                self.root, now_ts=1000, state_dir=self.state, project_id="proj-test")
            patched.assert_called()
        self.assertEqual(report["config"]["pricing_catalog_status"], "loaded")
        self.assertEqual(report["cost_breakdown"]["priced_count"], 1)
        self.assertAlmostEqual(report["cost_breakdown"]["known_cost_usd"], 0.01)

        def fake_slice_context(project_root, **kwargs):
            del project_root, kwargs
            return ({"pool-a:model-a": {
                "input_per_1m_usd": 8.0, "output_per_1m_usd": 4.0}}, None, True)

        with mock.patch.object(da, "_load_slice_pricing_context", side_effect=fake_slice_context) as patched:
            summary = summarize_dispatch_analytics(
                self.root, now_ts=1000, state_dir=self.state, project_id="proj-test")
            patched.assert_called()
        self.assertEqual(summary["slice_task_summary"]["cost_breakdown"]["priced_count"], 1)
        self.assertAlmostEqual(summary["slice_task_summary"]["cost_breakdown"]["known_cost_usd"], 0.01)

    def test_unset_vs_explicit_none_and_unset_sentinel(self) -> None:
        _append_telemetry(self.root, self.state, {
            "dispatch_id": "d-unset", "slice_id": "slice-u",
            "token_usage": self._split_usage(), "credit_multiplier": 1.0,
        })
        unset_report = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test")
        self.assertEqual(unset_report["config"]["pricing_catalog_status"], "loaded")
        self.assertEqual(unset_report["cost_breakdown"]["priced_count"], 1)
        self.assertAlmostEqual(unset_report["cost_breakdown"]["known_cost_usd"], 0.002)

        explicit_none_report = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test",
            pricing_table=None)
        self.assertEqual(explicit_none_report["config"]["pricing_catalog_status"], "not_configured")
        self.assertEqual(explicit_none_report["cost_breakdown"]["priced_count"], 0)
        self.assertIsNone(explicit_none_report["cost_breakdown"]["known_cost_usd"])

        # Direct call with injected _unset_sentinel distinguishes unset vs explicit None.
        injections = dict(
            _report_records_fn=da._report_records,
            _build_task_summary_fn=da._build_task_summary,
            _enrich_records_with_cost_fn=da._enrich_records_with_cost,
            _validate_source_filter_fn=da._validate_source_filter,
            _summarize_watched_exec_runs_fn=da._summarize_watched_exec_runs,
            _resolve_pricing_fn=da.resolve_local_pricing_context,
            _unset_sentinel=da._UNSET,
        )
        direct_unset = analytics_cost_report.build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test",
            pricing_table=da._UNSET, **injections)
        direct_none = analytics_cost_report.build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test",
            pricing_table=None, **injections)
        self.assertEqual(direct_unset["cost_breakdown"]["priced_count"], 1)
        self.assertEqual(direct_none["cost_breakdown"]["priced_count"], 0)
        resolved_unset, status_unset, _, _ = analytics_cost_report._resolve_report_pricing_inputs(
            self.root, effective={}, pricing_table=da._UNSET,
            allow_prior_fallback=None, global_config_path=None,
            project_config_path=None, _resolve_pricing_fn=da.resolve_local_pricing_context,
            _unset_sentinel=da._UNSET)
        resolved_none, status_none, _, _ = analytics_cost_report._resolve_report_pricing_inputs(
            self.root, effective={}, pricing_table=None,
            allow_prior_fallback=None, global_config_path=None,
            project_config_path=None, _resolve_pricing_fn=da.resolve_local_pricing_context,
            _unset_sentinel=da._UNSET)
        self.assertIsNotNone(resolved_unset)
        self.assertEqual(status_unset, "loaded")
        self.assertIsNone(resolved_none)
        self.assertEqual(status_none, "not_configured")

    def test_four_state_cost_and_slice_id_filter_consistency(self) -> None:
        priced = {
            "dispatch_id": "d-priced", "slice_id": "slice-a",
            "token_usage": self._split_usage(), "credit_multiplier": 0.5,
        }
        free_tier = {
            "dispatch_id": "d-free", "slice_id": "slice-a",
            "token_usage": {"usage_source": "runtime_reported",
                            "input_tokens": 100, "output_tokens": 50,
                            "total_tokens": 150},
            "credit_multiplier": 0.0, "cost_estimate": {
                "cost_usd": 0.0, "cost_source": "free_tier_policy",
                "usage_source": "runtime_reported", "usage_unknown": False},
        }
        unsplit = {
            "dispatch_id": "d-unsplit", "slice_id": "slice-b",
            "token_usage": {"usage_source": "runtime_reported", "total_tokens": 200},
        }
        unknown = {"dispatch_id": "d-unknown", "slice_id": "slice-b"}
        for row in (priced, free_tier, unsplit, unknown):
            _append_telemetry(self.root, self.state, row)

        all_report = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test")
        all_breakdown = all_report["cost_breakdown"]
        self.assertEqual(all_report["record_count"], 4)
        self.assertEqual(all_breakdown["priced_count"], 1)
        self.assertEqual(all_breakdown["free_tier_count"], 1)
        self.assertEqual(all_breakdown["total_tokens_unsplit_count"], 1)
        self.assertEqual(all_breakdown["unknown_count"], 1)

        report_a = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test",
            slice_id="slice-a")
        report_b = build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test",
            slice_id="slice-b")
        self.assertEqual(report_a["slice_id"], "slice-a")
        self.assertEqual(report_a["record_count"], 2)
        self.assertEqual(report_b["record_count"], 2)
        self.assertEqual(report_a["record_count"] + report_b["record_count"], all_report["record_count"])
        self.assertEqual(report_a["cost_breakdown"]["priced_count"], 1)
        self.assertEqual(report_a["cost_breakdown"]["free_tier_count"], 1)
        self.assertEqual(report_a["cost_breakdown"]["unknown_count"], 0)
        self.assertEqual(report_b["cost_breakdown"]["total_tokens_unsplit_count"], 1)
        self.assertEqual(report_b["cost_breakdown"]["unknown_count"], 1)
        self.assertIsNone(report_b["cost_breakdown"]["known_cost_usd"])
        self.assertAlmostEqual(
            report_a["cost_breakdown"]["known_cost_usd"],
            all_breakdown["known_cost_usd"],
        )
        for label, report in (("a", report_a), ("b", report_b)):
            self.assertEqual(
                sum(row["calls"] for row in report["by_seat"]),
                report["record_count"],
                f"by_seat sum mismatch for slice-{label}",
            )


if __name__ == "__main__":
    unittest.main()
