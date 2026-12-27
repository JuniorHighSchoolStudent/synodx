"""Decomposition contract tests for WP-P3S7-2 doc_hygiene_auditor facade."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from synodx import doc_hygiene_auditor as facade
from synodx.interfaces import (
    doc_hygiene_checks as checks,
    doc_hygiene_markdown_tables as tables,
    doc_hygiene_policy as policy,
    doc_hygiene_scanner as scanner,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "synodx" / "doc_hygiene_auditor.py"
THIS_TEST = Path(__file__).resolve()
MODULE_LINE_CAP = 380
FACADE_LINE_CAP = 160
FUNC_LINE_CAP = 100

POLICY_SYMBOLS = (
    "DOC_GOVERNANCE_PLUGIN_ID", "DOC_GOVERNANCE_POLICY_SCHEMA",
    "DEFAULT_POLICY_REL_PATH", "_ALLOWED_METRICS", "_POLICY_KEYS",
    "_DOC_SIZE_LIMIT_KEYS", "_DESIGN_REACHABILITY_KEYS",
    "_GLOB_WILDCARD_CHARS", "_HTML_COMMENT_RE", "_MD_LINK_RE",
    "_EXTERNAL_LINK_RE", "_CHANGELOG_REQUIREMENT_KEYS",
    "_CHANGELOG_BOOL_KEYS", "_DATED_SECTION_RE", "_FENCE_OPEN_RE",
    "_FENCE_CLOSE_RE", "_ATX_HEADING_RE", "_ATX_HEADING_LINE_RE",
    "_SEPARATOR_CELL_RE", "_clean_rel_path", "_norm_rel_path",
    "_path_cmp_key", "_clean_rel_glob", "_match_glob_parts", "_sequence",
    "_text", "_str_list_map", "_frontmatter_requirements",
    "_doc_size_limits_by_path", "_design_index_reachability",
    "_changelog_requirements_by_path", "_metric_assertion",
    "validate_doc_governance_policy",
    "discover_default_doc_governance_policy_path",
    "_load_doc_governance_config", "is_doc_governance_plugin_enabled",
    "_parse_frontmatter", "_path_stays_within_root",
)

SCANNER_SYMBOLS = (
    "_referenced_paths", "_record_path_violation", "_record_scan_failure",
    "_walk_governed_tree", "_merge_glob_size_limits", "_apply_exact_size_limits",
    "_prepare_glob_and_reachability", "_collect_governed_texts",
)

TABLE_SYMBOLS = (
    "_markdown_lines", "_unfenced_lines", "_strip_outer_pipes",
    "_has_outer_pipes", "_code_span_end", "_split_table_cells", "_table_cells",
    "_is_separator_row", "_table_row_blocks", "_table_header_cells",
    "_append_table_cell_violations", "_check_table_block", "_check_table_cells",
    "_check_doc_size_limits",
)

CHECK_SYMBOLS = (
    "_parse_atx_heading", "_check_changelog_text", "_check_changelogs",
    "_check_terms", "_check_required", "_check_metrics",
    "_extract_doc_link_targets", "_check_design_index_reachability",
    "audit_doc_hygiene_and_freshness",
)

OWNER_MODULES = {
    "policy": policy,
    "scanner": scanner,
    "markdown_tables": tables,
    "checks": checks,
}
SYMBOL_OWNERS = {
    "policy": POLICY_SYMBOLS,
    "scanner": SCANNER_SYMBOLS,
    "markdown_tables": TABLE_SYMBOLS,
    "checks": CHECK_SYMBOLS,
}


def _function_spans(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _imported_modules(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            targets.append(module)
            targets.extend(f"{module}.{alias.name}" for alias in node.names)
    return targets


class DocHygieneDecompositionStructureTests(unittest.TestCase):
    def test_module_file_line_limits(self):
        for name, module in OWNER_MODULES.items():
            path = Path(module.__file__)
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, MODULE_LINE_CAP, f"{name} is {lines}L")
        facade_lines = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(
            facade_lines, FACADE_LINE_CAP, f"facade is {facade_lines}L")

    def test_every_function_and_method_at_most_100_lines(self):
        paths = [Path(module.__file__) for module in OWNER_MODULES.values()]
        paths.extend([FACADE_PATH, THIS_TEST])
        for path in paths:
            for name, size in _function_spans(path):
                self.assertLessEqual(
                    size, FUNC_LINE_CAP, f"{path.name}:{name} is {size}L")

    def test_clean_eof_and_no_trailing_whitespace(self):
        paths = [Path(module.__file__) for module in OWNER_MODULES.values()]
        paths.append(FACADE_PATH)
        for path in paths:
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n"), path.name)
            self.assertFalse(text.endswith("\n\n"), path.name)
            for line_no, line in enumerate(text.splitlines(), 1):
                self.assertEqual(
                    line, line.rstrip(),
                    f"{path.name}:{line_no} trailing whitespace")

    def test_69_baseline_symbols_exist_and_are_identical(self):
        total = 0
        for module_name, symbols in SYMBOL_OWNERS.items():
            module = OWNER_MODULES[module_name]
            for symbol in symbols:
                total += 1
                self.assertTrue(hasattr(facade, symbol), symbol)
                self.assertIs(
                    getattr(facade, symbol), getattr(module, symbol), symbol)
        self.assertEqual(total, 69)

    def test_no_submodule_back_references_source_facade(self):
        for name, module in OWNER_MODULES.items():
            targets = _imported_modules(Path(module.__file__))
            self.assertFalse(
                any("doc_hygiene_auditor" in target for target in targets),
                f"{name} back-references doc_hygiene_auditor: {targets}",
            )

    def test_same_layer_dag_acyclic_and_strictly_downward(self):
        stems = {name: f"doc_hygiene_{name}" for name in OWNER_MODULES}
        edges = {}
        for name, module in OWNER_MODULES.items():
            targets = _imported_modules(Path(module.__file__))
            edges[name] = {
                other for other, stem in stems.items()
                if other != name and any(
                    target == stem or target.startswith(stem + ".")
                    for target in targets
                )
            }
        self.assertEqual(edges["policy"], set())
        self.assertEqual(edges["scanner"], {"policy"})
        self.assertEqual(edges["markdown_tables"], {"policy"})
        self.assertEqual(
            edges["checks"], {"policy", "scanner", "markdown_tables"})

    def test_bidirectional_fresh_subprocess_imports(self):
        alias_imports = "\n".join(
            f"import synodx.interfaces.doc_hygiene_{name} as {name}"
            for name in OWNER_MODULES
        )
        identity_checks = "\n".join(
            f"assert getattr(facade, {symbol!r}) is getattr({name}, {symbol!r})"
            for name, symbols in SYMBOL_OWNERS.items()
            for symbol in symbols
        )
        orders = (
            alias_imports
            + "\nimport synodx.doc_hygiene_auditor as facade",
            "import synodx.doc_hygiene_auditor as facade\n"
            + alias_imports,
        )
        for order in orders:
            with self.subTest(first_line=order.splitlines()[0]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c",
                     order + "\n" + identity_checks],
                    cwd=str(REPO_ROOT), capture_output=True, text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_normcase_patch_penetrates_into_path_cmp_key(self):
        with mock.patch(
            "synodx.doc_hygiene_auditor.os.path.normcase",
            side_effect=lambda value: value.lower(),
        ) as patched:
            self.assertEqual(
                facade._path_cmp_key("Docs/Design.md"), "docs/design.md")
            self.assertEqual(
                policy._path_cmp_key("Docs/Design.md"), "docs/design.md")
            patched.assert_any_call("Docs/Design.md")


if __name__ == "__main__":
    unittest.main()
