"""专项契约测试：WP-P3S2-3-STORAGE-ANALYTICS-TITLES-AND-SLICE。"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import arch_layer_catalog, dispatch_analytics as da
from synodx.cost_quota_policy import PRICING_CATALOG_SCHEMA
from synodx.storage import (
    analytics_cost_markdown,
    analytics_plan_titles,
    analytics_semantic_titles,
    analytics_timestamps,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
STORAGE_DIR = REPO_ROOT / "synodx" / "storage"
DISPATCH_ANALYTICS_PATH = REPO_ROOT / "synodx" / "dispatch_analytics.py"
BASELINE_DISPATCH_ANALYTICS_LINES = 2519
DISPATCH_ANALYTICS_MAX_LINES = 1880
MIN_NET_REDUCTION = 639

_NEW_MODULES = {
    "analytics_semantic_titles.py": analytics_semantic_titles,
    "analytics_plan_titles.py": analytics_plan_titles,
    "analytics_timestamps.py": analytics_timestamps,
    "analytics_cost_markdown.py": analytics_cost_markdown,
}

_MOVED_SYMBOLS = {
    analytics_semantic_titles: (
        "sanitize_semantic_title", "decode_utf8_head_strict",
        "extract_markdown_heading_from_head", "_attach_semantic_titles",
        "_looks_like_pure_path", "_looks_like_pure_sha",
        "_WHITESPACE_RE", "_HEADING_RE", "_LEADING_MARKUP_RE",
        "_WIN_ABS_PATH_RE", "_POSIX_ABS_PATH_RE", "_QUOTED_ABS_PATH_RE",
        "_SK_SECRET_RE", "_BEARER_SECRET_RE", "_KV_SECRET_RE",
        "_PLAN_HEX_SHA_RE", "_PLAN_PURE_PATH_RE",
    ),
    analytics_plan_titles: (
        "_plan_content_lines", "_normalize_plan_wp_id", "_strip_plan_title_counts",
        "_plan_heading_identity", "_plan_heading_title", "_plan_piece_is_path",
        "_plan_cell_is_pure_paths", "_plan_cell_is_non_description",
        "_plan_table_description", "_plan_table_wp_id", "_plan_table_row",
        "_plan_table_title", "_plan_table_cells", "_plan_table_is_separator",
        "_plan_table_header_order", "_plan_heading_titles",
        "_parse_plan_table_titles", "parse_plan_wp_titles",
        "_PLAN_NUMBER_PREFIX", "_PLAN_WP_TOKEN", "_PLAN_H3_RE",
        "_PLAN_TICK_HEADING_RE", "_PLAN_PLAIN_HEADING_RE",
        "_PLAN_TABLE_TICK_ID_RE", "_PLAN_TABLE_PLAIN_ID_RE", "_PLAN_TASK_TRAITS",
        "_PLAN_DEPENDENCY_LIST_RE", "_PLAN_ROLE_CELL_RE", "_PLAN_NUM_ROLE_CELL_RE",
        "_PLAN_HTML_BR_RE", "_PLAN_PATH_EXT_RE", "_PLAN_REL_PATH_RE",
        "_PLAN_HEADING_FILE_COUNT_RE", "_PLAN_TABLE_SKIP_HEADER_HINTS",
        "_PLAN_TABLE_TITLE_HEADER_HINTS",
    ),
    analytics_timestamps: (
        "_record_ts_ms", "_timestamps_number", "_timestamp_result",
        "_normalize_explicit_ms", "_normalize_legacy_start_ts",
        "_normalize_legacy_exec_finish_ts", "_is_start_timestamp_role",
        "normalize_telemetry_timestamps", "_slice_group_wall_duration_ms",
        "_slice_group_wp_count", "_slice_cost_breakdown", "_slice_token_totals",
        "_slice_subunit_outcomes", "_reduce_slice_task_status",
    ),
    analytics_cost_markdown: (
        "_md_cell", "_md_table", "_format_cost_summary_md", "_format_strata_md",
        "_format_seats_md", "_format_verdicts_md",
        "format_execution_cost_report_markdown", "percentile",
        "_compute_group_metrics", "_group_by_key", "_build_recommendations",
        "format_analytics_text",
    ),
}

_EXPECTED_AST_COUNTS = {
    "analytics_semantic_titles.py": (6, 11),
    "analytics_plan_titles.py": (18, 17),
    "analytics_timestamps.py": (14, 0),
    "analytics_cost_markdown.py": (12, 0),
}

_FORBIDDEN_IMPORT_FRAGMENTS = (
    "dispatch_analytics", "mobile_task_turn_store", "orchestration",
    "telemetry", "interfaces", "dashboard_", "api_", "trace_",
)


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


def _append_telemetry(state_dir: Path, row: dict) -> None:
    path = da.resolve_dispatch_telemetry_path(Path(state_dir).parent, state_dir=state_dir)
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


class SliceSizeAndArchitectureTests(unittest.TestCase):
    def test_module_and_function_line_limits_and_net_reduction(self) -> None:
        for filename in _NEW_MODULES:
            path = STORAGE_DIR / filename
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 380, f"{filename} exceeds 380L")
            for name, size in _function_line_spans(path):
                self.assertLessEqual(size, 100, f"{filename}:{name} exceeds 100L")
        da_lines = len(DISPATCH_ANALYTICS_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(da_lines, DISPATCH_ANALYTICS_MAX_LINES,
                             f"dispatch_analytics.py exceeds {DISPATCH_ANALYTICS_MAX_LINES}L")
        self.assertGreaterEqual(
            BASELINE_DISPATCH_ANALYTICS_LINES - da_lines, MIN_NET_REDUCTION,
            "dispatch_analytics.py net reduction below 639L",
        )
        for name, size in _function_line_spans(DISPATCH_ANALYTICS_PATH):
            self.assertLessEqual(size, 100, f"dispatch_analytics.py:{name} exceeds 100L")

    def test_architecture_gate_aligned_and_new_modules_in_layer_3(self) -> None:
        report = arch_layer_catalog.audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(report["aligned"], report["dependency_violations"])
        self.assertEqual(report["unmapped_modules"], [])
        self.assertEqual(report["dependency_violations"], [])
        layer3 = next(layer for layer in report["layers"]
                      if layer["layer_id"] == "3_store_fencing_and_wal")
        for filename in _NEW_MODULES:
            self.assertIn(f"synodx/storage/{filename}", layer3["modules"])

    def test_ast_zero_backrefs_zero_l4_imports_and_exact_closure(self) -> None:
        for filename, (want_funcs, want_consts) in _EXPECTED_AST_COUNTS.items():
            path = STORAGE_DIR / filename
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            funcs = [n.name for n in tree.body
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            consts = [t.id for n in tree.body if isinstance(n, ast.Assign)
                      for t in n.targets if isinstance(t, ast.Name)]
            self.assertEqual(len(funcs), want_funcs, filename)
            self.assertEqual(len(consts), want_consts, filename)
            imports = []
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    imports.append(("." * node.level) + (node.module or ""))
                elif isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
            for target in imports:
                for fragment in _FORBIDDEN_IMPORT_FRAGMENTS:
                    self.assertNotIn(fragment, target, f"{filename} imports {target}")

    def test_bidirectional_independent_subprocess_imports(self) -> None:
        orders = (
            "import synodx.storage.analytics_semantic_titles, "
            "synodx.storage.analytics_plan_titles, "
            "synodx.storage.analytics_timestamps, "
            "synodx.storage.analytics_cost_markdown; "
            "import synodx.dispatch_analytics",
            "import synodx.dispatch_analytics; "
            "import synodx.storage.analytics_semantic_titles, "
            "synodx.storage.analytics_plan_titles, "
            "synodx.storage.analytics_timestamps, "
            "synodx.storage.analytics_cost_markdown",
        )
        check = (
            "assert synodx.dispatch_analytics.sanitize_semantic_title "
            "is synodx.storage.analytics_semantic_titles.sanitize_semantic_title\n"
            "assert synodx.dispatch_analytics.parse_plan_wp_titles "
            "is synodx.storage.analytics_plan_titles.parse_plan_wp_titles\n"
            "assert synodx.dispatch_analytics.normalize_telemetry_timestamps "
            "is synodx.storage.analytics_timestamps.normalize_telemetry_timestamps\n"
            "assert synodx.dispatch_analytics.format_execution_cost_report_markdown "
            "is synodx.storage.analytics_cost_markdown.format_execution_cost_report_markdown\n"
            "assert synodx.dispatch_analytics.sanitize_semantic_title('# 标题 内容') == '标题 内容'\n"
            "assert synodx.dispatch_analytics.parse_plan_wp_titles('### `WP-1` 标题') == {'WP-1': '标题'}\n"
            "assert synodx.dispatch_analytics.normalize_telemetry_timestamps({})['timestamp_basis'] == 'unknown'\n"
            "assert '# 执行成本报告' in synodx.dispatch_analytics.format_execution_cost_report_markdown({})\n"
        )
        for order in orders:
            with self.subTest(order=order):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", order + "\n" + check],
                    cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


class ReexportIdentityTests(unittest.TestCase):
    def test_all_migrated_symbols_are_identity_reexported(self) -> None:
        for module, symbols in _MOVED_SYMBOLS.items():
            for symbol in symbols:
                self.assertIs(getattr(da, symbol), getattr(module, symbol), symbol)

    def test_plan_constants_are_exact_seventeen(self) -> None:
        plan_constants = [name for name in _MOVED_SYMBOLS[analytics_plan_titles]
                          if name.startswith("_PLAN_")]
        self.assertEqual(len(plan_constants), 17)
        for name in ("_PLAN_NUMBER_PREFIX", "_PLAN_WP_TOKEN",
                     "_PLAN_TABLE_SKIP_HEADER_HINTS", "_PLAN_TABLE_TITLE_HEADER_HINTS"):
            self.assertIn(name, plan_constants)


class SemanticTitlesAndPlanTitlesTests(unittest.TestCase):
    def test_sanitize_redacts_secrets_paths_and_truncates(self) -> None:
        self.assertIsNone(da.sanitize_semantic_title(None))
        self.assertIsNone(da.sanitize_semantic_title("   \n\t "))
        self.assertEqual(da.sanitize_semantic_title("#  标题\n\n  A   B"), "标题 A B")
        self.assertEqual(da.sanitize_semantic_title("sk-abc 修复"), "修复")
        self.assertEqual(da.sanitize_semantic_title("Bearer token123 修复"), "修复")
        self.assertEqual(da.sanitize_semantic_title("/Users/june/secret 修复"), "修复")
        self.assertIsNone(da.sanitize_semantic_title("/Users/june/secret"))
        self.assertEqual(da.sanitize_semantic_title("A" * 130, max_len=120), "A" * 120 + "…")
        self.assertTrue(analytics_semantic_titles._looks_like_pure_path("synodx/foo.py"))
        self.assertTrue(analytics_semantic_titles._looks_like_pure_sha("`abcdef1234`"))
        self.assertFalse(analytics_semantic_titles._looks_like_pure_sha("not a sha"))

    def test_utf8_head_and_attach_semantic_titles(self) -> None:
        raw = "---\ntitle: x\n---\n# 标题测试\n".encode("utf-8")
        self.assertEqual(da.extract_markdown_heading_from_head(raw, truncated=False), "标题测试")
        incomplete = "标题".encode("utf-8")[:4]
        with self.assertRaises(UnicodeDecodeError):
            da.decode_utf8_head_strict(incomplete, truncated=False)
        self.assertEqual(da.decode_utf8_head_strict(incomplete, truncated=True), "标")
        record: dict = {}
        da._attach_semantic_titles(record, task_title="# 任务标题", wp_title=None, slice_title="   ")
        self.assertEqual(record, {"task_title": "任务标题"})

    def test_parse_plan_headings_and_tables(self) -> None:
        plan = (
            "---\nstatus: draft\n---\n"
            "### `WP-1` 语义标题一（3 个文件）\n"
            "### WP-2：语义标题二\n"
            "### `WP-3` `synodx/x.py`\n"
            "| WP | 说明 | 写集 | 状态 |\n"
            "| --- | --- | --- | --- |\n"
            "| `WP-4` | 表格语义标题 | `a/b.py` | done |\n"
            "| `WP-5` | `synodx/x.py` | `c/d.py` | done |\n"
            "| `WP-6` | 标题优先于依赖列 | `a.py` | [WP-1] |\n"
        )
        titles = da.parse_plan_wp_titles(plan)
        self.assertEqual(titles["WP-1"], "语义标题一")
        self.assertEqual(titles["WP-2"], "语义标题二")
        self.assertNotIn("WP-3", titles)
        self.assertEqual(titles["WP-4"], "表格语义标题")
        self.assertNotIn("WP-5", titles)
        self.assertEqual(da.parse_plan_wp_titles(""), {})
        self.assertEqual(analytics_plan_titles._plan_table_header_order(
            ("WP", "说明", "写集", "状态")), [0])


class TimestampNormalizationTests(unittest.TestCase):
    def test_explicit_and_legacy_bases(self) -> None:
        self.assertEqual(da._record_ts_ms({"ts": 1.5}), 1500.0)
        self.assertIsNone(da._record_ts_ms({"ts": True}))
        self.assertEqual(da.normalize_telemetry_timestamps(
            {"started_at_ms": 100, "finished_at_ms": 50})["timestamp_basis"],
            "invalid_inverted")
        self.assertEqual(da.normalize_telemetry_timestamps(
            {"ts_ms": 100, "duration_ms": 30})["timestamp_basis"], "legacy_ts_ms")
        self.assertEqual(da.normalize_telemetry_timestamps(
            {"ts": 10, "source_kind": "cli_dispatch", "role": "REVIEW-1"})
            ["timestamp_basis"], "legacy_audit_start_ts")
        self.assertEqual(da.normalize_telemetry_timestamps(
            {"ts": 10, "duration_ms": 30, "source_kind": "cli_dispatch",
             "role": "EXEC-E1"})["timestamp_basis"], "legacy_exec_finish_ts")
        self.assertEqual(da.normalize_telemetry_timestamps(
            {"ts": 10, "source_kind": "mobile_turn"})
            ["timestamp_basis"], "legacy_start_ts")
        self.assertEqual(da.normalize_telemetry_timestamps({})["timestamp_basis"], "unknown")

    def test_slice_group_and_subunit_outcomes_callback(self) -> None:
        records = [(0, {"ts_ms": 100, "duration_ms": 30, "wp_id": "WP-1"}),
                   (1, {"ts_ms": 120, "duration_ms": 20, "wp_id": "WP-2"})]
        self.assertEqual(da._slice_group_wall_duration_ms(records), 40.0)
        self.assertEqual(da._slice_group_wp_count(records), 2)
        totals = da._slice_token_totals([
            {"token_usage": {"usage_source": "runtime_reported", "input_tokens": 10}},
            {"token_usage": {}},
        ])
        self.assertEqual(totals["token_covered_calls"], 1)
        self.assertEqual(totals["total_calls"], 2)
        self.assertEqual(analytics_timestamps._slice_subunit_outcomes(
            {"g1": [(0, {})]}, classify_subunits_fn=lambda _attempts, **_kw: "succeeded"),
            ["succeeded"])
        self.assertEqual(da._reduce_slice_task_status(["succeeded", "succeeded"]), "succeeded")
        self.assertEqual(da._reduce_slice_task_status(["succeeded", "failed"]), "failed")
        self.assertEqual(da._reduce_slice_task_status([]), "unknown")

    def test_slice_cost_breakdown_four_state(self) -> None:
        base = {"pool": "pool-a", "model": "model-a", "role": "EXEC-E1"}
        records = [
            dict(base, token_usage={"usage_source": "runtime_reported",
                                    "input_tokens": 1000, "output_tokens": 500,
                                    "total_tokens": 1500}),
            dict(base, cost_estimate={
                "cost_usd": 0.0, "cost_source": "free_tier_policy",
                "usage_source": "runtime_reported", "usage_unknown": False}),
            dict(base, token_usage={"usage_source": "runtime_reported",
                                    "total_tokens": 200}),
            dict(base),
        ]
        breakdown = da._slice_cost_breakdown(
            records, pricing_table={"pool-a:model-a": {
                "input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
            public_prior=None)
        self.assertEqual(breakdown["priced_count"], 1)
        self.assertEqual(breakdown["free_tier_count"], 1)
        self.assertEqual(breakdown["total_tokens_unsplit_count"], 1)
        self.assertEqual(breakdown["unknown_count"], 1)
        self.assertIsNotNone(breakdown["known_cost_usd"])
        self.assertGreater(breakdown["known_cost_usd"], 0.0)


class CostMarkdownTests(unittest.TestCase):
    def test_percentile_metrics_recommendations_and_text(self) -> None:
        self.assertIsNone(da.percentile([], 50))
        self.assertEqual(da.percentile([10.0, 20.0], 50), 15.0)
        metrics = da._compute_group_metrics([
            {"ok": True, "duration_ms": 10, "credit_multiplier": 0.0},
            {"ok": False, "duration_ms": 20, "credit_multiplier": 1.0, "timed_out": True},
        ])
        self.assertEqual(metrics["attempts"], 2)
        self.assertEqual(metrics["zero_credit_attempts"], 1)
        rows = da._group_by_key(
            [{"pool": "p", "ok": True}], lambda r: (r["pool"],),
            lambda k, _g: {"pool": k[0]})
        self.assertEqual(rows[0]["successes"], 1)
        recs = da._build_recommendations(
            [{"role": "EXEC-E3"}], [{"pool": "p", "attempts": 3,
                                    "success_rate": 0.9, "timeout_rate": 0.0}],
            [{"profile_id": "m", "attempts": 3, "success_rate": 0.2, "timeout_rate": 0.5}])
        self.assertEqual(recs["weight_hints"][0]["hint"], "increase_weight")
        self.assertEqual(len(recs["cooldown_candidates"]), 1)
        self.assertIn("Dispatch Analytics Summary", da.format_analytics_text({"overall": {}}))

    def test_cost_report_markdown_sections(self) -> None:
        report = {
            "generated_at": "now", "since_ts": 1, "slice_id": "s", "window_days": 7,
            "cost_summary": {"total_calls": 2, "priced_count": 1, "unknown_count": 1},
            "strata": {"s1": {"target_share": {"pool-a": 0.5},
                              "actual_share": {"pool-a": 0.6}, "calls": 2}},
            "by_seat": [{"pool": "pool-a", "model": "m", "role": "EXEC-E1", "calls": 1},
                        {"pool": "pool-a", "model": "m", "role": "REVIEW-1", "calls": 1}],
            "audit_verdicts": {"PASS": 1}, "audit_rejections": 0,
            "runtime_failures": {"total": 0, "timeouts": 0, "by_code": {}},
        }
        md = da.format_execution_cost_report_markdown(report)
        for section in ("# 执行成本报告", "## 汇总", "## 分层配置对齐",
                        "## 席位明细", "## 审计结论与运行时失败"):
            self.assertIn(section, md)
        self.assertEqual(analytics_cost_markdown._md_cell(None), "—")
        self.assertEqual(analytics_cost_markdown._md_cell(1.5), "1.5")


class PatchPenetrationAndFourStateCostTests(unittest.TestCase):
    """§3.6 第 5、6 行 mock.patch 穿透与四态成本口径回归。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / ".synodx"
        _write_pricing_catalog(self.state, input_usd=1.0, output_usd=2.0)

    @staticmethod
    def _split_usage(inp: int = 1000, out: int = 500) -> dict:
        return {"usage_source": "runtime_reported", "input_tokens": inp,
                "output_tokens": out, "total_tokens": inp + out}

    def test_row5_resolve_local_pricing_context_patch_penetration(self) -> None:
        _append_telemetry(self.state, {
            "dispatch_id": "d-patch-5", "slice_id": "slice-5",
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

        with mock.patch.object(da, "resolve_local_pricing_context",
                               side_effect=fake_local_context) as patched:
            report = da.build_execution_cost_report(
                self.root, now_ts=1000, state_dir=self.state, project_id="proj-test")
            patched.assert_called()
        self.assertEqual(report["config"]["pricing_catalog_status"], "loaded")
        self.assertEqual(report["cost_breakdown"]["priced_count"], 1)
        self.assertAlmostEqual(report["cost_breakdown"]["known_cost_usd"], 0.01)

    def test_row6_load_slice_pricing_context_patch_penetration(self) -> None:
        _append_telemetry(self.state, {
            "dispatch_id": "d-patch-6", "slice_id": "slice-6",
            "token_usage": self._split_usage(), "credit_multiplier": 1.0,
        })

        def fake_slice_context(project_root, **kwargs):
            del project_root, kwargs
            return ({"pool-a:model-a": {
                "input_per_1m_usd": 8.0, "output_per_1m_usd": 4.0}}, None, True)

        with mock.patch.object(da, "_load_slice_pricing_context",
                               side_effect=fake_slice_context) as patched:
            summary = da.summarize_dispatch_analytics(
                self.root, now_ts=1000, state_dir=self.state, project_id="proj-test")
            patched.assert_called()
        breakdown = summary["slice_task_summary"]["cost_breakdown"]
        self.assertEqual(breakdown["priced_count"], 1)
        self.assertAlmostEqual(breakdown["known_cost_usd"], 0.01)

    def test_four_state_cost_unknown_never_zeroed(self) -> None:
        for row in (
            {"dispatch_id": "d-priced", "slice_id": "s",
             "token_usage": self._split_usage(), "credit_multiplier": 0.5},
            {"dispatch_id": "d-free", "slice_id": "s",
             "token_usage": {"usage_source": "runtime_reported",
                             "input_tokens": 100, "output_tokens": 50,
                             "total_tokens": 150},
             "credit_multiplier": 0.0,
             "cost_estimate": {"cost_usd": 0.0, "cost_source": "free_tier_policy",
                               "usage_source": "runtime_reported",
                               "usage_unknown": False}},
            {"dispatch_id": "d-unsplit", "slice_id": "s",
             "token_usage": {"usage_source": "runtime_reported", "total_tokens": 200}},
            {"dispatch_id": "d-unknown", "slice_id": "s-unknown"},
        ):
            _append_telemetry(self.state, row)
        report = da.build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test")
        breakdown = report["cost_breakdown"]
        self.assertEqual(breakdown["priced_count"], 1)
        self.assertEqual(breakdown["free_tier_count"], 1)
        self.assertEqual(breakdown["total_tokens_unsplit_count"], 1)
        self.assertEqual(breakdown["unknown_count"], 1)
        self.assertEqual(breakdown["cost_source"], "partial")
        self.assertAlmostEqual(breakdown["known_cost_usd"], 0.002)

        unknown_only = da.build_execution_cost_report(
            self.root, now_ts=1000, state_dir=self.state, project_id="proj-test",
            slice_id="s-unknown", pricing_table=None)
        self.assertEqual(unknown_only["cost_breakdown"]["unknown_count"], 1)
        self.assertIsNone(unknown_only["cost_breakdown"]["known_cost_usd"])
        self.assertEqual(unknown_only["cost_breakdown"]["cost_source"], "unknown")


if __name__ == "__main__":
    unittest.main()
