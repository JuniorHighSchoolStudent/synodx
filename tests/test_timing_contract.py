"""Functional checks for deadline policy and opt-in performance reporting."""
import ast
import io
import os
from pathlib import Path
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from synodx.interfaces.cli.dispatch_cmd_attempt_prep import _run_explicit_verify
from synodx.interfaces.governance.verify_shard_runner import run_sharded_unittest_modules
from synodx.runtime.execution.process_env_policy import runtime_timeout
from tests import performance


class DeadlineTests(unittest.TestCase):
    def test_precedence_and_invalid_inputs(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(runtime_timeout("VERIFY_SHARD"), 900)
            os.environ["SYNODX_VERIFY_SHARD_TIMEOUT_SEC"] = "12.5"
            self.assertEqual(runtime_timeout("VERIFY_SHARD"), 12.5)
            self.assertEqual(runtime_timeout("VERIFY_SHARD", explicit=8), 8)
            self.assertEqual(runtime_timeout("VERIFY_COMMAND"), 900)
            for raw in ("", "0", "-1", "off", "nan", "inf", "1e99"):
                os.environ["SYNODX_VERIFY_SHARD_TIMEOUT_SEC"] = raw
                with self.assertRaisesRegex(ValueError, "invalid_timeout"):
                    run_sharded_unittest_modules(Path.cwd(), [], jobs=2)
            with self.assertRaises(ValueError):
                runtime_timeout("PATCH_EXEC", explicit=True)

    def test_explicit_verifier_resolves_before_launch(self):
        env_key = "SYNODX_VERIFY_COMMAND_TIMEOUT_SEC"
        with patch.dict(os.environ, {env_key: "bad"}), patch("subprocess.Popen") as spawn:
            with self.assertRaisesRegex(ValueError, env_key):
                _run_explicit_verify("unused", Path.cwd())
            spawn.assert_not_called()
            os.environ[env_key] = "12.5"
            proc = spawn.return_value
            proc.communicate.return_value = ("proof", "")
            proc.returncode = 0
            result = _run_explicit_verify("unused", Path.cwd())
            proc.communicate.assert_called_once_with(timeout=12.5)
            self.assertEqual(result[0], 0)
            self.assertEqual(result[-2:], (False, True))

    @unittest.skipUnless(os.name == "posix", "POSIX verification runs serially")
    def test_posix_parallel_request_runs_serially(self):
        from synodx.interfaces.governance.verification import _run_unittest_modules

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "tests/__init__.py").touch()
            modules = ["tests.test_first", "tests.test_second"]
            for name in modules:
                (root / (name.replace(".", "/") + ".py")).write_text(
                    "import unittest, pathlib\nclass Check(unittest.TestCase):\n"
                    "    def test_record(self): pathlib.Path(__name__).touch()\n", encoding="utf8")
            with patch("synodx.interfaces.governance.verify_shard_runner.run_sharded_unittest_modules",
                       side_effect=AssertionError("unsupported parallel worker")):
                self.assertEqual(_run_unittest_modules(root, modules, jobs=2), (True, 1))
            self.assertTrue(all((root / name).is_file() for name in modules))

    @unittest.skipUnless(os.name == "nt", "real parallel workers require Windows Job Objects")
    def test_shard_deadline_records_failure_and_reaps_process(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "tests/__init__.py").touch()
            (root / "tests/test_silent.py").write_text(
                "import unittest, time\nclass Silent(unittest.TestCase):\n"
                "    def test_wait(self): time.sleep(30)\n", encoding="utf8")
            meta, log = {}, io.StringIO()
            with patch.dict(os.environ, {"SYNODX_VERIFY_SHARD_TIMEOUT_SEC": "0.2"}), redirect_stdout(log):
                ok, _ = run_sharded_unittest_modules(
                    root, ["tests.test_silent"], jobs=2, collect_meta=meta)
            self.assertFalse(ok)
            self.assertEqual(meta["timed_out_shards"], [0])
            self.assertTrue(meta["reap_outcomes"]["shard-0"]["stop_proven"])
            self.assertIn("SHARD_TIMEOUT index=0", log.getvalue())


class PerformanceTests(unittest.TestCase):
    def test_ordinary_run_never_reads_benchmark_clock(self):
        with patch.object(performance.time, "perf_counter", side_effect=AssertionError("clock")):
            with performance.measure("allocator"):
                pass

    def test_separate_regression_requires_samples_and_finite_budgets(self):
        for bad in (True, 0, -1, float("inf"), float("nan"), "1"):
            with self.assertRaises(ValueError):
                performance.budgets({"allocator": bad})
        with self.assertRaises(ValueError):
            performance.budgets({"unknown": 1})
        limits = performance.budgets({"allocator": 2})
        rows = performance.report({"allocator": [1, 2, 4]}, limits)
        self.assertFalse(rows["allocator"]["passed"])
        self.assertFalse(rows["session"]["passed"])
        self.assertTrue(performance.report({"allocator": [1, 1, 4]}, limits)["allocator"]["passed"])

    def test_functional_suite_does_not_compare_real_elapsed_time_to_a_literal(self):
        # Catch direct clock comparisons and the common elapsed-variable pattern.
        names = re.compile(r"\b(?:elapsed\w*|samples_ms|deb_ms|monotonic|perf_counter)\b")
        offenses = []
        for path in Path(__file__).parent.rglob("test_*.py"):
            source = path.read_text(encoding="utf-8-sig")
            if not names.search(source):
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in {
                    "assertLess", "assertLessEqual", "assertGreater", "assertGreaterEqual"
                }:
                    pair = node.args[:2]
                elif isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare):
                    pair = [node.test.left, *node.test.comparators]
                else:
                    continue
                if any(isinstance(arg, ast.Constant) and type(arg.value) in (int, float)
                       and arg.value > 0 for arg in pair) and any(names.search(ast.unparse(arg)) for arg in pair):
                    offenses.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenses, [])
