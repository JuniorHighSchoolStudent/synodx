"""AC-1..AC-5 tests for isolated multi-process sharded ``synodx verify``."""
from __future__ import annotations

from collections import Counter
from contextlib import redirect_stdout
import ctypes
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from synodx.interfaces.cli import cli
from synodx.interfaces.governance import verification, verification_helpers
from synodx.interfaces.governance.verify_change_routing import (
    RecordingTestResult,
    _build_shard_worker_env,
    _compute_job_assign_fallback,
    discover_verify_test_files,
    resolve_verify_jobs,
)
from synodx.interfaces.governance.verify_shard_runner import (
    run_sharded_unittest_modules,
)
from synodx.telemetry.watchdog.headless_watchdog_helpers import (
    claim_and_reap_process_entry,
    create_and_assign_win32_job,
    merge_reap_outcome,
    reap_win32_job,
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)


def _init_git_repo(root: Path) -> None:
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")


def _make_repo(
    root: Path, files: dict[str, str], *, init_git: bool = False, init_py: str | None = "",
) -> Path:
    (root / "tests").mkdir(parents=True, exist_ok=True)
    if init_py is not None:
        (root / "tests" / "__init__.py").write_text(init_py, encoding="utf-8")
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if init_git:
        _init_git_repo(root)
        _git(root, "add", ".")
        _git(root, "commit", "-m", "init")
    return root


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
    k32.GetExitCodeProcess.restype = ctypes.c_int
    k32.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_uint32(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259
    finally:
        k32.CloseHandle(handle)


def _run_serial_and_sharded_outcomes(root: Path, files: list[str], jobs: int = 2) -> tuple[dict, dict]:
    """Compare independent standard unittest.discover (-j 1) against sharded runner (-j N)."""
    import json
    routing_file = str(Path(verification.__file__).resolve().with_name("verify_change_routing.py"))
    with tempfile.TemporaryDirectory() as td:
        out_p = Path(td) / "serial.json"
        script = (
            "import importlib.util, json, sys, unittest; "
            "root, rf, out = sys.argv[1], sys.argv[2], sys.argv[3]; "
            "sys.path.insert(0, root); "
            "sp = importlib.util.spec_from_file_location('_vcr', rf); "
            "m = importlib.util.module_from_spec(sp); sp.loader.exec_module(m); "
            "suite = unittest.TestLoader().discover(root + '/tests', top_level_dir=root); "
            "res = unittest.TextTestRunner(verbosity=1, resultclass=m.RecordingTestResult).run(suite); "
            "open(out, 'w', encoding='utf-8').write(json.dumps({'ok': res.wasSuccessful(), "
            "'tests_run': res.testsRun, 'failures': len(res.failures), 'errors': len(res.errors), "
            "'skipped': len(res.skipped), 'outcomes': res.recorded_outcomes}))"
        )
        subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-c", script, str(root), routing_file, str(out_p)],
            cwd=str(root), check=True, capture_output=True, text=True,
        )
        m1 = json.loads(out_p.read_text(encoding="utf-8"))
    m2: dict = {}
    ok2, _ = run_sharded_unittest_modules(root, files, jobs=jobs, mode="discover", collect_meta=m2)
    m2["ok"] = ok2
    return m1, m2


class TestAC1ResolveJobsAndWorkerEnv(unittest.TestCase):
    def test_resolve_verify_jobs_validation_and_env(self):
        self.assertEqual(resolve_verify_jobs(3), 3)
        for bad in (True, False, 0, -2, "2"):
            with self.assertRaises(ValueError):
                resolve_verify_jobs(bad)
        with mock.patch.dict(os.environ, {"SYNODX_VERIFY_JOBS": "4"}, clear=False):
            self.assertEqual(resolve_verify_jobs(None), 4)
        for bad_env in ("0", "-1", "abc", "\uff12"):
            with mock.patch.dict(os.environ, {"SYNODX_VERIFY_JOBS": bad_env}, clear=False):
                with self.assertRaises(ValueError):
                    resolve_verify_jobs(None)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SYNODX_VERIFY_JOBS", None)
            default_n = resolve_verify_jobs(None)
            self.assertGreaterEqual(default_n, 1)
            self.assertLessEqual(default_n, 8)

    def test_build_shard_worker_env_isolates_and_strips(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            with mock.patch.dict(
                os.environ,
                {"PYTHONPATH": "/bad", "PYTHONSTARTUP": "/bad.py", "PYTHONHOME": "/badhome"},
                clear=False,
            ):
                env = _build_shard_worker_env(base, {"ARCHIFY_WORKFLOW_RENDERER": "r.mjs"})
            for stripped in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME"):
                self.assertNotIn(stripped, env)
            self.assertEqual(env["SYNODX_VERIFY_JOBS"], "1")
            self.assertEqual(env["HOME"], str(base / "home"))
            self.assertEqual(env["TEMP"], str(base / "tmp"))
            self.assertEqual(env["ARCHIFY_WORKFLOW_RENDERER"], "r.mjs")


@unittest.skipUnless(os.name == "nt", "Windows Job Object sharding tests")
class TestAC2DiscoveryExternalEmptyAndSubtestParity(unittest.TestCase):
    def test_discovery_parity_duplicate_names_fixtures_and_empty_mix(self):
        with tempfile.TemporaryDirectory() as td:
            root = _make_repo(Path(td), {
                "tests/test_api.py": (
                    "import unittest\nclass T1(unittest.TestCase):\n"
                    "    def test_root_api(self): self.assertTrue(True)\n"
                ),
                "tests/sub/__init__.py": '"""sub"""\npass\n',
                "tests/sub/test_api.py": (
                    "import unittest\nclass T2(unittest.TestCase):\n"
                    "    def test_sub_api(self): self.assertTrue(True)\n"
                ),
                "tests/testFailure.py": (
                    "import unittest\nclass TF(unittest.TestCase):\n"
                    "    def test_camel(self): self.assertEqual(2, 2)\n"
                ),
                "tests/test_import_skip.py": "import unittest\nraise unittest.SkipTest('mod skip')\n",
                "tests/test_cls_skip.py": (
                    "import unittest\nclass TC(unittest.TestCase):\n"
                    "    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('cls')\n"
                    "    def test_never(self): self.fail('nope')\n"
                ),
                "tests/test_mod_skip.py": (
                    "import unittest\ndef setUpModule(): raise unittest.SkipTest('mod')\n"
                    "class TM(unittest.TestCase):\n    def test_m(self): self.fail('nope')\n"
                ),
                "tests/test_empty.py": "import unittest\n",
            })
            files, fb = discover_verify_test_files(root)
            self.assertIsNone(fb)
            self.assertEqual(len(files), 7)
            m1, m2 = _run_serial_and_sharded_outcomes(root, files, jobs=2)
            self.assertTrue(m1["ok"] and m2["ok"])
            self.assertEqual(Counter(map(tuple, m1["outcomes"])), Counter(map(tuple, m2["outcomes"])))
            api_hits = [x for x in m2["outcomes"] if "test_sub_api" in x[0]]
            self.assertEqual(len(api_hits), 1)

    def test_external_empty_suite_and_fixture_only_parity(self):
        with tempfile.TemporaryDirectory() as td:
            empty_root = _make_repo(Path(td) / "empty", {
                "tests/test_a.py": "X = 1\n", "tests/test_b.py": "Y = 2\n",
            }, init_git=True)
            b1, b2 = io.StringIO(), io.StringIO()
            with redirect_stdout(b1):
                rc1 = verification.verify(root=empty_root, jobs=1)
            with redirect_stdout(b2):
                rc2 = verification.verify(root=empty_root, jobs=2)
            self.assertEqual(rc1, rc2)
            if sys.version_info >= (3, 12):
                self.assertNotEqual(rc2, 0)
            self.assertIn("VERIFY_SHARD_FALLBACK=external_empty_suite", b2.getvalue())

            skip_root = _make_repo(Path(td) / "skiponly", {
                "tests/test_a.py": (
                    "import unittest\nclass S(unittest.TestCase):\n"
                    "    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('s')\n"
                    "    def test_x(self): self.fail('x')\n"
                ),
                "tests/test_b.py": "X = 1\n",
            }, init_git=True)
            self.assertEqual(verification.verify(root=skip_root, jobs=1), 0)
            self.assertEqual(verification.verify(root=skip_root, jobs=2), 0)

    def test_cross_process_subtest_canonical_parity_and_sensitivity(self):
        sub_src = (
            "import os, tempfile, unittest\n"
            "def _fn(): return 1\n"
            "class _Ctrl: pass\n"
            "STATES = frozenset({'alpha', 'beta', 'gamma', 'delta'})\n"
            "class TSub(unittest.TestCase):\n"
            "    def test_dynamic_and_unordered(self):\n"
            "        ctrl = _Ctrl()\n"
            "        for st in STATES:\n"
            "            with self.subTest(state=st, tags={'x', 'y'}):\n"
            "                self.assertTrue(bool(st))\n"
            "        with tempfile.TemporaryDirectory() as td:\n"
            "            p = os.path.join(td, 'docs', 'x.md')\n"
            "            with self.subTest(fn=_fn, ctrl=ctrl, path=p):\n"
            "                self.assertTrue(True)\n"
            "        with self.subTest(fn=_fn, kind='skipped_sub'):\n"
            "            self.skipTest('skip inside subtest')\n"
            "    def test_mixed_subtests(self):\n"
            "        with self.subTest(case='ok'): self.assertEqual(1, 1)\n"
            "        with self.subTest(case='fail_a'): self.assertEqual(1, 2)\n"
            "        with self.subTest(case='err_b'): raise RuntimeError('boom')\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = _make_repo(Path(td), {
                "tests/test_sub_a.py": sub_src,
                "tests/test_sub_b.py": (
                    "import unittest\nclass TB(unittest.TestCase):\n"
                    "    def test_ok(self): self.assertTrue(True)\n"
                ),
            })
            files, fb = discover_verify_test_files(root)
            self.assertIsNone(fb)
            m1, m2 = _run_serial_and_sharded_outcomes(root, files, jobs=2)
            self.assertFalse(m1["ok"] or m2["ok"])
            self.assertEqual(m1["tests_run"], m2["tests_run"])
            self.assertEqual(m1["failures"], 1)
            self.assertEqual(m2["failures"], 1)
            self.assertEqual(m1["errors"], 1)
            self.assertEqual(m2["errors"], 1)
            c1, c2 = Counter(map(tuple, m1["outcomes"])), Counter(map(tuple, m2["outcomes"]))
            self.assertEqual(c1, c2)
            self.assertTrue(any(k == "subtest_skip" for _, k in m2["outcomes"]))
            # Swapping failing subtest param or duplicate param count must alter multiset
            swapped = sub_src.replace("case='fail_a'", "case='fail_z'")
            (root / "tests" / "test_sub_a.py").write_text(swapped, encoding="utf-8")
            _, m3 = _run_serial_and_sharded_outcomes(root, files, jobs=2)
            self.assertNotEqual(c2, Counter(map(tuple, m3["outcomes"])))
            duped = sub_src + "        with self.subTest(case='ok'): self.assertEqual(1, 1)\n"
            (root / "tests" / "test_sub_a.py").write_text(duped, encoding="utf-8")
            _, m4 = _run_serial_and_sharded_outcomes(root, files, jobs=2)
            self.assertNotEqual(c2, Counter(map(tuple, m4["outcomes"])))

    def test_discovery_negative_fallbacks_and_shadowing_import_error(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertEqual(discover_verify_test_files(base, platform_name="posix")[1],
                             "posix_descendant_isolation_unproven")
            r_no_init = _make_repo(base / "no_init", {"tests/test_a.py": "X=1\n"}, init_py=None)
            self.assertEqual(discover_verify_test_files(r_no_init)[1], "tests_package_init_missing")
            r_bad_init = _make_repo(base / "bad_init", {"tests/test_a.py": "X=1\n"},
                                    init_py="import unittest\nclass C(unittest.TestCase): pass\n")
            self.assertEqual(discover_verify_test_files(r_bad_init)[1], "non_trivial_package_init")
            r_ns = _make_repo(base / "ns", {"tests/sub/test_a.py": "X=1\n"})
            self.assertEqual(discover_verify_test_files(r_ns)[1], "namespace_test_subdir")
            for idx, src in enumerate((
                "from __future__ import annotations as load_tests\n",
                "from __future__ import nonexistent_feature\n",
                "def load_tests(loader, tests, pattern): return tests\n",
                "from os import *\n",
            )):
                r_lt = _make_repo(base / f"lt_{idx}", {"tests/test_a.py": src})
                self.assertEqual(discover_verify_test_files(r_lt)[1], "custom_module_load_tests")
            r_shadow = _make_repo(base / "shadow", {
                "tests/test_optional/__init__.py": "",
                "tests/test_optional.py": (
                    "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n"
                ),
            })
            files, fb = discover_verify_test_files(r_shadow)
            self.assertIsNone(fb)
            ok, _ = run_sharded_unittest_modules(r_shadow, files, jobs=1, mode="discover")
            self.assertFalse(ok)

    def test_windows_case_insensitive_and_unicode_sentinels_cannot_bypass_cli(self):
        ok_src = "import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
        fail_src = "import unittest\nclass Bad(unittest.TestCase):\n    def test_bad(self): self.fail('caught')\n"
        with tempfile.TemporaryDirectory() as td:
            for tag, sentinel_name in (("case", "tests/TestBilling.py"), ("unicode", "tests/test_支付.py")):
                root = _make_repo(Path(td) / tag, {
                    "tests/test_ok1.py": ok_src,
                    "tests/test_ok2.py": ok_src,
                    sentinel_name: fail_src,
                }, init_git=True)
                files, fb = discover_verify_test_files(root)
                self.assertIsNone(fb)
                self.assertIn(sentinel_name, files)
                b1, b2 = io.StringIO(), io.StringIO()
                with redirect_stdout(b1):
                    rc1 = cli.main(["verify", "--full", "--root", str(root), "-j", "1"])
                with redirect_stdout(b2):
                    rc2 = cli.main(["verify", "--full", "--root", str(root), "-j", "2"])
                self.assertEqual(rc1, 1, b1.getvalue())
                self.assertEqual(rc2, 1, b2.getvalue())
                self.assertIn("VERIFY_JOBS=2", b2.getvalue())

            # N1: --modules respects non-trivial __init__.py fallback parity
            r_mod = _make_repo(Path(td) / "mod_nontrivial", {
                "tests/test_a.py": ok_src,
                "tests/test_b.py": ok_src,
            }, init_git=True, init_py="X_INIT = 1\n")
            bm = io.StringIO()
            with redirect_stdout(bm):
                rc_m = cli.main(["verify", "--root", str(r_mod), "--modules", "tests.test_a,tests.test_b", "-j", "2"])
            self.assertEqual(rc_m, 0, bm.getvalue())
            self.assertIn("VERIFY_SHARD_FALLBACK=non_trivial_package_init", bm.getvalue())
            self.assertIn("VERIFY_JOBS=1", bm.getvalue())

            # B1: conditional load_tests falls back serially and catches failing sentinel
            cond_lt = (
                "import sys, unittest\n"
                "class Ok(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
                "if sys.platform == 'win32':\n"
                "    def load_tests(loader, tests, pattern):\n"
                "        class Extra(unittest.TestCase):\n"
                "            def test_extra_fail(self): self.fail('cond_load_tests')\n"
                "        tests.addTest(loader.loadTestsFromTestCase(Extra))\n"
                "        return tests\n"
            )
            r_clt = _make_repo(Path(td) / "cond_lt", {
                "tests/test_ok1.py": ok_src, "tests/test_ok2.py": cond_lt,
            }, init_git=True)
            self.assertEqual(discover_verify_test_files(r_clt)[1], "custom_module_load_tests")
            self.assertEqual(cli.main(["verify", "--full", "--root", str(r_clt), "-j", "1"]), 1)
            self.assertEqual(cli.main(["verify", "--full", "--root", str(r_clt), "-j", "2"]), 1)

            # B2: Unicode module names work in --modules & --changed sharded paths
            r_uni = _make_repo(Path(td) / "uni_mod", {
                "tests/test_ok1.py": ok_src, "tests/test_支付.py": fail_src,
            }, init_git=True)
            uni_mods = "tests.test_ok1,tests.test_支付"
            self.assertEqual(cli.main(["verify", "--root", str(r_uni), "--modules", uni_mods, "-j", "1"]), 1)
            self.assertEqual(cli.main(["verify", "--root", str(r_uni), "--modules", uni_mods, "-j", "2"]), 1)
            (r_uni / "tests" / "test_ok1.py").write_text(ok_src + "# mod\n", encoding="utf-8")
            (r_uni / "tests" / "test_支付.py").write_text(fail_src + "# mod\n", encoding="utf-8")
            self.assertEqual(cli.main(["verify", "--root", str(r_uni), "--changed", "-j", "1"]), 1)
            self.assertEqual(cli.main(["verify", "--root", str(r_uni), "--changed", "-j", "2"]), 1)
            (r_uni / "tests" / "test_支付.py").write_text(ok_src + "# ok\n", encoding="utf-8")
            self.assertEqual(cli.main(["verify", "--root", str(r_uni), "--changed", "-j", "2"]), 0)
            self.assertEqual(cli.main(["verify", "--root", str(r_uni), "--modules", uni_mods, "-j", "2"]), 0)

    def test_package_target_fallback_and_fixture_pruning(self):
        ok_src = "import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
        fail_src = "import unittest\nclass Bad(unittest.TestCase):\n    def test_bad(self): self.fail('caught')\n"
        with tempfile.TemporaryDirectory() as td:
            # B4: --modules targeting a test package with package-level load_tests falls back serially
            pkg_lt = (
                "import unittest\n"
                "def load_tests(loader, tests, pattern):\n"
                "    class P(unittest.TestCase):\n"
                "        def test_pkg_fail(self): self.fail('pkg_lt')\n"
                "    tests.addTest(loader.loadTestsFromTestCase(P))\n"
                "    return tests\n"
            )
            r_pkg = _make_repo(Path(td) / "pkg_target", {
                "tests/test_smoke.py": ok_src,
                "tests/integration/__init__.py": pkg_lt,
            }, init_git=True)
            bp1, bp2 = io.StringIO(), io.StringIO()
            with redirect_stdout(bp1):
                rc_p1 = cli.main(["verify", "--root", str(r_pkg), "--modules", "tests.integration,tests.test_smoke", "-j", "1"])
            with redirect_stdout(bp2):
                rc_p2 = cli.main(["verify", "--root", str(r_pkg), "--modules", "tests.integration,tests.test_smoke", "-j", "2"])
            self.assertEqual(rc_p1, 1, bp1.getvalue())
            self.assertEqual(rc_p2, 1, bp2.getvalue())
            self.assertIn("VERIFY_SHARD_FALLBACK=non_trivial_package_init", bp2.getvalue())
            self.assertIn("VERIFY_JOBS=1", bp2.getvalue())

            # B3: non-package fixtures dir pruned; nested fixture tests/test_bad.py NOT executed
            r_fix = _make_repo(Path(td) / "fix_prune", {
                "tests/test_ok1.py": ok_src, "tests/test_ok2.py": ok_src,
                "tests/fixtures/sample/tests/__init__.py": "",
                "tests/fixtures/sample/tests/test_bad.py": fail_src,
            }, init_git=True)
            files_fix, fb_fix = discover_verify_test_files(r_fix)
            self.assertIsNone(fb_fix)
            self.assertEqual(files_fix, ["tests/test_ok1.py", "tests/test_ok2.py"])
            self.assertEqual(cli.main(["verify", "--full", "--root", str(r_fix), "-j", "1"]), 0)
            self.assertEqual(cli.main(["verify", "--full", "--root", str(r_fix), "-j", "2"]), 0)


@unittest.skipUnless(os.name == "nt", "Windows Job Object sharding tests")
class TestAC3IsolationReapMergeAndRealPidKill(unittest.TestCase):
    def test_four_module_isolation_and_70kib_output(self):
        with tempfile.TemporaryDirectory() as td:
            files = {}
            for i in range(4):
                files[f"tests/test_iso_{i}.py"] = (
                    "import os, unittest\nclass T(unittest.TestCase):\n"
                    "    def test_env_and_out(self):\n"
                    "        self.assertEqual(os.environ.get('SYNODX_VERIFY_JOBS'), '1')\n"
                    "        self.assertTrue(os.path.isdir(os.environ['HOME']))\n"
                    "        print('X' * 72000)\n"
                )
            root = _make_repo(Path(td), files)
            mods = [f"tests.test_iso_{i}" for i in range(4)]
            meta: dict = {}
            ok, total = run_sharded_unittest_modules(root, mods, jobs=2, mode="modules", collect_meta=meta)
            self.assertTrue(ok)
            self.assertEqual(total, 4)
            self.assertEqual(len(set(meta["worker_pids"])), 2)

    def test_no_site_before_handshake_handle_closed_once_and_merge_reap_semantics(self):
        closes: list[int] = []
        fake_k32 = mock.Mock()
        fake_k32.CreateJobObjectW.return_value = 999
        fake_k32.SetInformationJobObject.return_value = 1
        fake_k32.AssignProcessToJobObject.return_value = 0
        fake_k32.CloseHandle.side_effect = lambda h: closes.append(h) or 1
        fake_proc = mock.Mock(_handle=1234)
        self.assertIsNone(create_and_assign_win32_job(fake_proc, k32=fake_k32))
        self.assertEqual(closes, [999])

        lock, ro = threading.Lock(), {}
        r1 = merge_reap_outcome("k1", lock, ro, worker_index=0, stop_proven=True, cleanup_error=None)
        self.assertTrue(r1["stop_proven"])
        r2 = merge_reap_outcome("k1", lock, ro, worker_index=0, stop_proven=False, cleanup_error="err1")
        self.assertFalse(r2["stop_proven"])
        r3 = merge_reap_outcome("k1", lock, ro, worker_index=0, stop_proven=True, cleanup_error=None)
        self.assertFalse(r3["stop_proven"])

        ro2 = {}
        merge_reap_outcome(
            "k2", lock, ro2, worker_index=0, stop_proven=False,
            cleanup_error="job_attach_failed", idle_reap_proven=True,
        )
        merge_reap_outcome("k2", lock, ro2, worker_index=0, stop_proven=True, cleanup_error=None, idle_reap_proven=None)
        self.assertTrue(ro2["k2"]["idle_reap_proven"])
        self.assertEqual(
            _compute_job_assign_fallback(lock, {"attach_failed": True, "ever_released": False}, ro2),
            "job_assign_unproven",
        )
        ro3 = {}
        merge_reap_outcome("k3", lock, ro3, worker_index=0, stop_proven=False, cleanup_error="job_attach_failed")
        self.assertIsNone(_compute_job_assign_fallback(lock, {"attach_failed": True, "ever_released": False}, ro3))

    def test_pre_handshake_no_site_and_job_assign_fallback_in_verify(self):
        with tempfile.TemporaryDirectory() as td:
            root = _make_repo(Path(td), {
                "sitecustomize.py": (
                    "import pathlib\npathlib.Path('site_ran.flag').write_text('1', encoding='utf-8')\n"
                ),
                "tests/test_a.py": "import unittest\nclass A(unittest.TestCase):\n    def test_a(self): pass\n",
                "tests/test_b.py": "import unittest\nclass B(unittest.TestCase):\n    def test_b(self): pass\n",
            }, init_git=True)
            files, _ = discover_verify_test_files(root)
            meta: dict = {}
            ok_sh, _ = run_sharded_unittest_modules(
                root, files, jobs=2, mode="discover", collect_meta=meta,
                job_attacher=lambda _p: None,
            )
            self.assertFalse(ok_sh)
            self.assertEqual(meta["fallback_reason"], "job_assign_unproven")
            self.assertFalse((root / "site_ran.flag").exists())

            buf = io.StringIO()
            with mock.patch(
                "synodx.interfaces.governance.verify_shard_runner.create_and_assign_win32_job",
                return_value=None,
            ), redirect_stdout(buf):
                rc = verification.verify(root=root, jobs=2)
            self.assertEqual(rc, 0)
            self.assertIn("VERIFY_SHARD_FALLBACK=job_assign_unproven", buf.getvalue())
            self.assertIn("VERIFY_JOBS=1", buf.getvalue())

    def test_real_win32_job_kills_ingroup_detached_and_orphan_descendants(self):
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "pids.txt"
            for mode in ("ingroup", "detached", "orphan"):
                pid_file.unlink(missing_ok=True)
                if mode == "orphan":
                    script = (
                        "import pathlib, subprocess, sys; "
                        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')"
                    )
                else:
                    flags = subprocess.CREATE_NEW_PROCESS_GROUP if mode == "detached" else 0
                    script = (
                        "import pathlib, subprocess, sys, time; "
                        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], creationflags={flags}); "
                        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8'); time.sleep(60)"
                    )
                proc = subprocess.Popen([sys.executable, "-c", script])
                jh = create_and_assign_win32_job(proc)
                self.assertIsNotNone(jh)
                deadline = time.monotonic() + 5.0
                while not pid_file.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.is_file(), f"child pid file missing for {mode}")
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                if mode == "orphan":
                    proc.wait(timeout=5.0)
                self.assertTrue(reap_win32_job(jh, wait_sec=2.0))
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
                self.assertFalse(_pid_alive(child_pid), f"descendant still alive for {mode}")


@unittest.skipUnless(os.name == "nt", "Windows Job Object sharding tests")
class TestAC4ConcurrencyBarriersCancelAndSigint(unittest.TestCase):
    def _two_mod_repo(self, td: str, body_a: str, body_b: str) -> Path:
        return _make_repo(Path(td), {"tests/test_a.py": body_a, "tests/test_b.py": body_b})

    def test_barriers_untransferred_job_reap_and_broken_pipe_no_deadlock(self):
        ok_body = "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n"
        with tempfile.TemporaryDirectory() as td:
            root = self._two_mod_repo(td, ok_body, ok_body)
            # (a)/(b)/(c) deterministic cancel race after attach + untransferred job reap failure merged
            w0_attached, w1_cancelled = threading.Event(), threading.Event()
            w1_pid: list[int] = []
            def _before_attach(idx, proc):
                if idx == 1:
                    w1_pid.append(proc.pid)
                    w0_attached.wait(timeout=5.0)
            def _after_attach(idx, proc, jh):
                if idx == 0:
                    w0_attached.set()
                    w1_cancelled.wait(timeout=5.0)
                    time.sleep(0.15)
                elif idx == 1:
                    w1_cancelled.set()
            def _att_fail_w1(proc):
                if w1_pid and proc.pid == w1_pid[0]:
                    return None
                return create_and_assign_win32_job(proc)
            meta_c: dict = {}
            ok_c, _ = run_sharded_unittest_modules(
                root, ["tests.test_a", "tests.test_b"], jobs=2, mode="modules",
                collect_meta=meta_c, job_attacher=_att_fail_w1,
                job_reaper=lambda h: (reap_win32_job(h), False)[1],
                hooks={"before_attach": _before_attach, "after_attach": _after_attach},
            )
            self.assertFalse(ok_c)
            self.assertIsNone(meta_c["fallback_reason"])
            self.assertTrue(any(
                "untransferred_job_reap_failed" in (ro.get("cleanup_error") or "")
                for ro in meta_c["reap_outcomes"].values()
            ))

            # (h) BrokenPipeError during stdin.write under plain threading.Lock
            real_popen = subprocess.Popen
            launched = []

            def _broken_stdin_popen(*args, **kwargs):
                p = real_popen(*args, **kwargs)
                launched.append(p)
                orig_stdin = p.stdin
                fake_in = mock.Mock()
                fake_in.write.side_effect = BrokenPipeError("pipe broken")
                fake_in.close.side_effect = lambda: orig_stdin.close()
                p.stdin = fake_in
                return p
            meta_h: dict = {}
            ok_h, _ = run_sharded_unittest_modules(
                root, ["tests.test_a", "tests.test_b"], jobs=2, mode="modules",
                collect_meta=meta_h, popen_fn=_broken_stdin_popen,
            )
            self.assertFalse(ok_h)
            self.assertTrue(launched)
            self.assertTrue(all(proc.poll() is not None for proc in launched))
            self.assertIsNone(meta_h["fallback_reason"])
            self.assertTrue(any(
                not ro["stop_proven"] and "stdin_write_failed:BrokenPipeError" in (ro.get("cleanup_error") or "")
                for ro in meta_h["reap_outcomes"].values()
            ))

    def test_ever_released_and_idle_reap_fail_block_fallback_and_barrier3_isolation(self):
        ok_body = "import time, unittest\nclass T(unittest.TestCase):\n    def test_x(self): time.sleep(0.1)\n"
        with tempfile.TemporaryDirectory() as td:
            root = self._two_mod_repo(td, ok_body, ok_body)
            # (e1) worker 0 attaches & releases, worker 1 fails attach -> ever_released blocks fallback
            ev0 = threading.Event()
            def _mixed_attach(proc):
                if not ev0.is_set():
                    ev0.set()
                    return create_and_assign_win32_job(proc)
                time.sleep(0.1)
                return None
            meta_e1: dict = {}
            ok_e1, _ = run_sharded_unittest_modules(
                root, ["tests.test_a", "tests.test_b"], jobs=2, mode="modules",
                collect_meta=meta_e1, job_attacher=_mixed_attach,
            )
            self.assertFalse(ok_e1)
            self.assertIsNone(meta_e1["fallback_reason"])

            # (e2) attach fails + terminate_fn raises -> idle_reap_proven=False blocks fallback
            meta_e2: dict = {}
            def _boom_term(proc, **kw):
                proc.kill()
                proc.wait(timeout=2.0)
                raise RuntimeError("term_boom")
            ok_e2, _ = run_sharded_unittest_modules(
                root, ["tests.test_a", "tests.test_b"], jobs=2, mode="modules",
                collect_meta=meta_e2, job_attacher=lambda p: None, terminate_fn=_boom_term,
            )
            self.assertFalse(ok_e2)
            self.assertIsNone(meta_e2["fallback_reason"])

            # (d) Barrier(3) dual-worker reap competition with exception on worker 0
            lock, entries, outcomes = threading.Lock(), {}, {}
            p0 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            p1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            entries["w0"] = {"proc": p0, "job_handle": None, "claimed": False, "worker_index": 0, "done_event": threading.Event()}
            entries["w1"] = {"proc": p1, "job_handle": None, "claimed": False, "worker_index": 1, "done_event": threading.Event()}
            b3 = threading.Barrier(3)
            def _reap_t(key, bad):
                b3.wait(timeout=5.0)
                claim_and_reap_process_entry(
                    key, lock, entries, outcomes,
                    terminate_fn=(_boom_term if bad else None),
                )
            t0 = threading.Thread(target=_reap_t, args=("w0", True))
            t1 = threading.Thread(target=_reap_t, args=("w1", False))
            t0.start(); t1.start()
            b3.wait(timeout=5.0)
            t0.join(timeout=5.0); t1.join(timeout=5.0)
            self.assertFalse(outcomes["w0"]["stop_proven"])
            self.assertTrue(outcomes["w1"]["stop_proven"])
            self.assertFalse(_pid_alive(p0.pid))
            self.assertFalse(_pid_alive(p1.pid))

    def test_fast_fail_cancels_30s_sibling_and_sigint_bounded_reap(self):
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "sib.pid"
            done = Path(td) / "unexpected-completion"
            fail_src = (
                "import time, unittest, pathlib\nclass F(unittest.TestCase):\n"
                "    def test_f(self):\n"
                f"        pid = pathlib.Path({str(pid_file)!r})\n"
                "        deadline = time.monotonic() + 10\n"
                "        while not pid.exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
                "        self.fail('boom')\n"
            )
            slow_src = (
                "import os, pathlib, time, unittest\nclass S(unittest.TestCase):\n"
                "    def test_s(self):\n"
                f"        pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "        time.sleep(30)\n"
                f"        pathlib.Path({str(done)!r}).touch()\n"
            )
            root = self._two_mod_repo(td, fail_src, slow_src)
            ok, _ = run_sharded_unittest_modules(root, ["tests.test_a", "tests.test_b"], jobs=2, mode="modules")
            self.assertFalse(ok)
            self.assertFalse(done.exists())
            self.assertFalse(_pid_alive(int(pid_file.read_text(encoding="utf-8"))))

            # Signal only after a real worker has registered its PID.
            pid_file.unlink()
            root_sig = _make_repo(Path(td) / "sig", {"tests/test_a.py": slow_src, "tests/test_b.py": slow_src})

            def _send_sigint():
                deadline = time.monotonic() + 10
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                signal.raise_signal(signal.SIGINT)

            bg = threading.Thread(target=_send_sigint, daemon=True)
            bg.start()
            with self.assertRaises(KeyboardInterrupt):
                run_sharded_unittest_modules(root_sig, ["tests.test_a", "tests.test_b"], jobs=2, mode="modules")
            bg.join(timeout=2.0)
            self.assertFalse(bg.is_alive())
            self.assertFalse(done.exists())
            self.assertFalse(_pid_alive(int(pid_file.read_text(encoding="utf-8"))))


@unittest.skipUnless(os.name == "nt", "Windows Job Object sharding tests")
class TestAC5CliEndToEndAndCoreGate(unittest.TestCase):
    def _assert_core_gate_sentinel_flow(self, root: Path) -> None:
        sentinel = root / "tests" / "test_sentinel.py"
        sentinel.write_text(
            "import unittest\nclass S(unittest.TestCase):\n    def test_s(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        buf_ok = io.StringIO()
        with redirect_stdout(buf_ok):
            rc_ok = cli.main([
                "verify", "--root", str(root), "--changed", "--modules", "tests.test_sample", "-j", "2",
            ])
        self.assertEqual(rc_ok, 0, buf_ok.getvalue())
        self.assertIn("VERIFY_MODE=full_fallback REASON=core_gate_changed", buf_ok.getvalue())
        self.assertIn("VERIFY_JOBS=2", buf_ok.getvalue())

        sentinel.write_text(
            "import unittest\nclass S(unittest.TestCase):\n    def test_s(self): self.fail('sentinel')\n",
            encoding="utf-8",
        )
        buf_fail = io.StringIO()
        with redirect_stdout(buf_fail):
            rc_fail = cli.main([
                "verify", "--root", str(root), "--changed", "--modules", "tests.test_sample", "-j", "2",
            ])
        self.assertEqual(rc_fail, 1, buf_fail.getvalue())
        self.assertIn("VERIFY_MODE=full_fallback REASON=core_gate_changed", buf_fail.getvalue())

    def test_core_gate_pyproject_and_watchdog_deleted_path_zero_mock(self):
        sample = "import unittest\nclass A(unittest.TestCase):\n    def test_a(self): self.assertTrue(True)\n"
        with tempfile.TemporaryDirectory() as td:
            # Scenario A: pyproject.toml edited
            r_pyproj = _make_repo(Path(td) / "pyproj", {
                "pyproject.toml": "[project]\nname='x'\n",
                "tests/test_sample.py": sample,
                "tests/test_sentinel.py": sample,
            }, init_git=True)
            (r_pyproj / "pyproject.toml").write_text("[project]\nname='y'\n", encoding="utf-8")
            self._assert_core_gate_sentinel_flow(r_pyproj)

            # Scenario B: commit watchdog helper then delete file + empty synodx/ dir
            r_wd = _make_repo(Path(td) / "wd", {
                "synodx/telemetry/watchdog/headless_watchdog_helpers.py": "X = 1\n",
                "tests/test_sample.py": sample,
                "tests/test_sentinel.py": sample,
            }, init_git=True)
            (r_wd / "synodx" / "telemetry" / "watchdog" / "headless_watchdog_helpers.py").unlink()
            (r_wd / "synodx" / "telemetry" / "watchdog").rmdir()
            (r_wd / "synodx" / "telemetry").rmdir()
            (r_wd / "synodx").rmdir()
            self._assert_core_gate_sentinel_flow(r_wd)

    def test_cli_jobs_zero_env_jobs_and_overlapping_worker_pids(self):
        self.assertEqual(cli.main(["verify", "--jobs", "0"]), 2)
        with tempfile.TemporaryDirectory() as td:
            slow = "import time, unittest\nclass T(unittest.TestCase):\n    def test_t(self): time.sleep(0.35)\n"
            root = _make_repo(Path(td), {
                "tests/test_1.py": slow, "tests/test_2.py": slow,
                "tests/test_3.py": slow, "tests/test_4.py": slow,
            }, init_git=True)
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"SYNODX_VERIFY_JOBS": "2"}, clear=False), redirect_stdout(buf):
                rc = verification.verify(root=root, jobs=None)
            self.assertEqual(rc, 0)
            self.assertIn("VERIFY_JOBS=2", buf.getvalue())

            files, _ = discover_verify_test_files(root)
            m1, m2 = _run_serial_and_sharded_outcomes(root, files, jobs=2)
            self.assertEqual(Counter(map(tuple, m1["outcomes"])), Counter(map(tuple, m2["outcomes"])))
            self.assertEqual(len(set(m2["worker_pids"])), 2)
            t0, t1 = m2["shard_timings"][0], m2["shard_timings"][1]
            self.assertLess(max(t0["started_at"], t1["started_at"]), min(t0["ended_at"], t1["ended_at"]))


if __name__ == "__main__":
    unittest.main()
