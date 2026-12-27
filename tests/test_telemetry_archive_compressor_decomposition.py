"""Decomposition contract tests for request_archive_compressor -> telemetry/archive_*."""

import ast
import builtins
import inspect
import subprocess
import symtable
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import request_archive_compressor as rac
from synodx.telemetry import (
    archive_compressor_primitives as primitives,
    archive_markup_link_scanner as markup,
    archive_protection_rules as protection,
    archive_restore_engine as restore,
    archive_tar_io as tar_io,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_PATH = REPO_ROOT / "synodx" / "request_archive_compressor.py"
SUBMODULE_NAMES = (
    "archive_compressor_primitives",
    "archive_markup_link_scanner",
    "archive_protection_rules",
    "archive_tar_io",
    "archive_restore_engine",
)
SUBMODULE_PATHS = tuple(
    REPO_ROOT / "synodx" / "telemetry" / f"{name}.py" for name in SUBMODULE_NAMES
)
ALL_PATHS = (SOURCE_PATH,) + SUBMODULE_PATHS
REEXPORT_SYMBOLS = {
    primitives: (
        "PLAN_SCHEMA", "MANIFEST_SCHEMA", "APPLY_RECEIPT_SCHEMA", "ARCHIVE_FILENAME",
        "MANIFEST_FILENAME", "HOLD_FILES", "LOCK_SUFFIX", "SEED_JSON_FILENAMES",
        "CORE_FILENAMES", "CORE_PREFIXES", "_HEX64_RE", "RequestArchiveCompressionError",
        "_sha256_file", "_is_within", "_require_safe_path", "_validate_non_negative_int",
        "_validate_keep_recent", "_validate_min_bytes", "_validate_request_id",
        "_normalize_request_filter", "_validate_relative_member_path",
        "_validate_tar_member", "_plan_digest", "_verify_plan",
        "_normalize_file_entries", "_expected_files", "_load_manifest", "_build_manifest",
    ),
    markup: (
        "_HTML_COMMENT_RE", "_LINK_RE", "_HREF_SRC_RE", "_SCHEME_RE",
        "_FENCE_OPENING_RE", "_strip_html_comments", "_fence_opening", "_closes_fence",
        "_find_backtick_close", "_strip_inline_code_spans", "_strip_markdown_fences",
        "_normalize_html_target", "_normalize_markdown_target", "_resolve_link_target",
        "_scan_markup_links",
    ),
    protection: (
        "_DATE_SUFFIX_RE", "_load_json_strict", "_load_governance_policy",
        "_iter_json_strings", "_collect_json_closure", "_collect_request_dirs",
        "_recent_request_ids", "_hold_request_ids", "_protect_core_files",
        "_list_request_files", "_collect_protected_paths",
    ),
    tar_io: (
        "_verify_gzip_integrity", "_check_tar_member", "_verify_archive_contents",
        "_write_deterministic_archive", "_verify_source_files",
        "_verify_existing_archive", "_recover_orphan_archive", "_verify_single_archive",
    ),
    restore: (
        "_validate_archive_members", "_check_restore_conflicts",
        "_ensure_safe_dest_parent", "_stage_archive_members", "_write_staged_files",
        "_extract_archive_files", "restore_request_archive",
    ),
}


def _physical_lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _function_spans(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.name, node.end_lineno - node.lineno + 1)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _undefined_globals(source: str, filename: str) -> list[str]:
    table = symtable.symtable(source, filename, "exec")
    module_defined = {
        sym.get_name() for sym in table.get_symbols()
        if sym.is_assigned() or sym.is_imported() or sym.is_namespace()
    }
    allowed = module_defined | set(vars(builtins)) | {"__name__", "__file__", "__doc__"}
    undefined: set[str] = set()

    def walk(scope):
        for sym in scope.get_symbols():
            if (sym.is_global() and sym.is_referenced()
                    and not sym.is_assigned() and sym.get_name() not in allowed):
                undefined.add(sym.get_name())
        for child in scope.get_children():
            walk(child)

    walk(table)
    return sorted(undefined)


def _back_reference_hits(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            hits.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            hits.extend(f"{base}.{alias.name}" for alias in node.names)
    return [hit for hit in hits if "request_archive_compressor" in hit]


def _run_import_probe(order: str) -> subprocess.CompletedProcess:
    submodules = "\n".join(
        f"from synodx.telemetry import {name} as m_{index}"
        for index, name in enumerate(SUBMODULE_NAMES)
    )
    source = "from synodx import request_archive_compressor as rac"
    statements = [submodules, source] if order == "submodules_first" else [source, submodules]
    assertions = [
        "assert rac.RequestArchiveCompressionError is m_0.RequestArchiveCompressionError",
        "assert rac.PLAN_SCHEMA == m_0.PLAN_SCHEMA",
        "assert rac._verify_archive_contents is m_3._verify_archive_contents",
        "assert rac.restore_request_archive is m_4.restore_request_archive",
    ]
    code = "\n".join(statements + assertions)
    return subprocess.run(
        [sys.executable, "-B", "-c", code], cwd=str(REPO_ROOT),
        capture_output=True, text=True, check=False,
    )


class TestArchiveCompressorDecomposition(unittest.TestCase):
    def test_shared_error_and_schema_constants_are_identical(self):
        for name in ("RequestArchiveCompressionError", "PLAN_SCHEMA",
                     "MANIFEST_SCHEMA", "ARCHIVE_FILENAME", "MANIFEST_FILENAME"):
            self.assertIs(getattr(rac, name), getattr(primitives, name), name)
        for module in (tar_io, restore):
            for name in ("ARCHIVE_FILENAME", "MANIFEST_FILENAME"):
                self.assertIs(getattr(module, name), getattr(rac, name), name)

    def test_all_69_reexports_are_identical(self):
        total = 0
        for module, names in REEXPORT_SYMBOLS.items():
            for name in names:
                self.assertIs(getattr(rac, name), getattr(module, name), name)
                total += 1
        self.assertEqual(total, 69)
        self.assertFalse(hasattr(rac, "verify_archive_contents_fn"))

    def test_file_sizes_and_function_limits(self):
        for path in SUBMODULE_PATHS:
            self.assertLessEqual(_physical_lines(path), 380, str(path))
        self.assertLessEqual(_physical_lines(SOURCE_PATH), 620)
        for path in ALL_PATHS:
            for name, size in _function_spans(path):
                self.assertLessEqual(size, 100, f"{path.name}:{name}")

    def test_ast_zero_back_references_and_zero_undefined_globals(self):
        for path in ALL_PATHS:
            with self.subTest(path=path.name):
                self.assertEqual(_back_reference_hits(path), [])
                self.assertEqual(
                    _undefined_globals(path.read_text(encoding="utf-8"), str(path)), [])

    def test_bidirectional_independent_subprocess_imports(self):
        for order in ("submodules_first", "source_first"):
            with self.subTest(order=order):
                result = _run_import_probe(order)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_injected_verify_failure_penetrates_apply_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)
            (root / "coordination" / "requests").mkdir(parents=True)
            req_dir = root / "coordination" / "requests" / "req-old"
            (req_dir / "evidence").mkdir(parents=True)
            payload = b"evidence-content:" * 256
            (req_dir / "evidence" / "big.bin").write_bytes(payload)
            (req_dir / "result.md").write_bytes(b"# result\n")
            plan = rac.plan_request_archive_compression(root, keep_recent=0)
            with mock.patch.object(rac, "_verify_archive_contents",
                                   side_effect=RuntimeError("injected")):
                with self.assertRaises(rac.RequestArchiveCompressionError) as caught:
                    rac.apply_request_archive_compression(root, plan)
            self.assertEqual(caught.exception.code, "restore_verification_failed")
            self.assertEqual((req_dir / "evidence" / "big.bin").read_bytes(), payload)
            self.assertFalse((req_dir / rac.ARCHIVE_FILENAME).exists())
            self.assertFalse((req_dir / rac.MANIFEST_FILENAME).exists())
            self.assertEqual(
                [p.name for p in req_dir.glob(".synodx-archive-*.tmp")], [])

    def test_wrapper_signatures_match_baseline(self):
        isolated = inspect.signature(rac._verify_isolated_restore)
        fresh = inspect.signature(rac._create_fresh_archive)
        self.assertEqual(list(isolated.parameters), ["archive_path", "expected_files"])
        self.assertEqual(list(fresh.parameters), ["req_dir", "request_id", "expected_files"])
        self.assertIn("None", str(isolated.return_annotation))
        self.assertIn("dict", str(fresh.return_annotation))
        for sig in (isolated, fresh):
            self.assertFalse(any(name.endswith("_fn") for name in sig.parameters))

    def test_submodule_callback_is_fail_closed(self):
        with mock.patch.object(tar_io, "_verify_archive_contents",
                               side_effect=AssertionError("must not be called")) as inner:
            for invoke in (
                lambda: tar_io._verify_isolated_restore(Path("unused.tar.gz"), []),
                lambda: tar_io._verify_isolated_restore(
                    Path("unused.tar.gz"), [], verify_archive_contents_fn=None),
                lambda: tar_io._create_fresh_archive(Path("unused"), "req", []),
                lambda: tar_io._create_fresh_archive(
                    Path("unused"), "req", [], verify_archive_contents_fn=None),
            ):
                with self.assertRaises(ValueError) as caught:
                    invoke()
                self.assertEqual(str(caught.exception), "verify_archive_contents_fn_required")
            inner.assert_not_called()
        calls: list[tuple] = []
        tar_io._verify_isolated_restore(
            Path("archive.tar.gz"), [],
            verify_archive_contents_fn=lambda path, files: calls.append((path, files)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], Path("archive.tar.gz"))


if __name__ == "__main__":
    unittest.main()
