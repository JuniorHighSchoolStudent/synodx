"""Tests for verify --changed impact scope, soft-plugin doc audit boundary, and CLI flags."""
import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from synodx.interfaces.cli import cli
from synodx.interfaces.governance.verification import discover_changed_files, doc_governance_checks, resolve_impacted_test_modules, run_changed_verification, run_repository_doc_audit


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ['git', *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(root: Path) -> None:
    _git(root, 'init')
    _git(root, 'config', 'user.email', 'test@example.com')
    _git(root, 'config', 'user.name', 'Test User')


class SoftPluginDocAuditBoundaryTests(unittest.TestCase):
    def test_external_repo_without_policy_or_synodx_skips_soft_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'README.md').write_text('# External\n', encoding='utf-8')
            audit = run_repository_doc_audit(root)
            self.assertTrue(audit['aligned'])
            self.assertTrue(audit.get('skipped_by_soft_plugin'))
            self.assertEqual(audit.get('plugin_id'), 'builtin.doc_governance')
            self.assertEqual(doc_governance_checks(root), [])

    def test_repo_with_synodx_dir_runs_full_audit(self):
        from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'synodx').mkdir()
            (root / 'synodx' / '__init__.py').write_text('', encoding='utf-8')
            with self.assertRaises(DocGovernanceError):
                run_repository_doc_audit(root)


class DiscoverChangedFilesTests(unittest.TestCase):
    def test_discovers_staged_unstaged_untracked_deleted_and_renamed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / 'a.py').write_text('x = 1\n', encoding='utf-8')
            (root / 'b.py').write_text('y = 2\n', encoding='utf-8')
            (root / 'c.py').write_text('z = 3\n', encoding='utf-8')
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'init')

            (root / 'a.py').write_text('x = 2\n', encoding='utf-8')
            _git(root, 'add', 'a.py')
            _git(root, 'mv', 'b.py', 'b_renamed.py')
            (root / 'c.py').unlink()
            (root / 'd.py').write_text('w = 4\n', encoding='utf-8')

            changed, err = discover_changed_files(root)
            self.assertIsNone(err)
            self.assertEqual(changed, ['a.py', 'b.py', 'b_renamed.py', 'c.py', 'd.py'])

    def test_git_failure_returns_git_diff_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            changed, err = discover_changed_files(Path(tmp))
            self.assertEqual(changed, [])
            self.assertEqual(err, 'git_diff_failed')


class ImpactResolutionTests(unittest.TestCase):
    def test_transitive_relative_cyclic_and_fixture_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'synodx').mkdir()
            (root / 'tests').mkdir()
            (root / 'synodx' / '__init__.py').write_text('', encoding='utf-8')
            (root / 'synodx' / 'leaf.py').write_text(
                'from . import cycle_a\nVAL = 1\n', encoding='utf-8',
            )
            (root / 'synodx' / 'cycle_a.py').write_text(
                'from .cycle_b import B\n', encoding='utf-8',
            )
            (root / 'synodx' / 'cycle_b.py').write_text(
                'from .cycle_a import A\n', encoding='utf-8',
            )
            (root / 'tests' / 'sample_fixtures.py').write_text(
                'from synodx.leaf import VAL\n', encoding='utf-8',
            )
            (root / 'tests' / 'test_sample.py').write_text(
                'from .sample_fixtures import VAL\n', encoding='utf-8',
            )

            impact = resolve_impacted_test_modules(
                root, ['synodx/leaf.py', 'tests/test_deleted.py'],
            )
            self.assertFalse(impact['fallback_full'])
            self.assertIsNone(impact['reason'])
            self.assertEqual(impact['test_modules'], ['tests.test_sample'])

    def test_ast_syntax_error_triggers_fallback_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'synodx').mkdir()
            (root / 'synodx' / 'broken.py').write_text('def broken(:\n', encoding='utf-8')
            impact = resolve_impacted_test_modules(root, ['synodx/broken.py'])
            self.assertTrue(impact['fallback_full'])
            self.assertEqual(impact['reason'], 'ast_parse_error')

    def test_core_gate_and_zero_mapping_trigger_fallback_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'synodx').mkdir()
            (root / 'tests').mkdir()
            (root / 'synodx' / 'interfaces' / 'governance').mkdir(parents=True, exist_ok=True)
            (root / 'synodx' / 'interfaces' / 'governance' / 'verification.py').write_text('X = 1\n', encoding='utf-8')
            (root / 'tests' / 'test_v.py').write_text(
                'import synodx.interfaces.governance.verification\n', encoding='utf-8',
            )
            core_impact = resolve_impacted_test_modules(root, ['synodx/interfaces/governance/verification.py'])
            self.assertTrue(core_impact['fallback_full'])
            self.assertEqual(core_impact['reason'], 'core_gate_changed')

            zero_impact = resolve_impacted_test_modules(root, ['docs/readme.md'])
            self.assertTrue(zero_impact['fallback_full'])
            self.assertEqual(zero_impact['reason'], 'no_mapped_tests')


class CliVerifyChangedEndToEndTests(unittest.TestCase):
    def _create_sample_repo(self, root: Path, *, passing: bool = True) -> None:
        _init_git_repo(root)
        (root / 'pkg').mkdir()
        (root / 'tests').mkdir()
        (root / 'pkg' / '__init__.py').write_text('', encoding='utf-8')
        (root / 'tests' / '__init__.py').write_text('', encoding='utf-8')
        (root / 'pkg' / 'mod.py').write_text('VALUE = 42\n', encoding='utf-8')
        expected = '42' if passing else '99'
        (root / 'tests' / 'test_sample.py').write_text(
            'import unittest\n'
            'from pkg.mod import VALUE\n\n'
            'class SampleTest(unittest.TestCase):\n'
            '    def test_val(self):\n'
            f'        self.assertEqual(VALUE, {expected})\n',
            encoding='utf-8',
        )
        _git(root, 'add', '.')
        _git(root, 'commit', '-m', 'init')

    def test_full_mutually_exclusive_returns_2(self):
        for extra in (['--changed'], ['--modules', 'tests.test_a'], ['--base', 'HEAD~1']):
            rc = cli.main(['verify', '--full', *extra])
            self.assertEqual(rc, 2)

    def test_cli_modules_and_changed_e2e(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_repo(root, passing=True)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(['verify', '--root', str(root), '--modules', 'tests.test_sample'])
            self.assertEqual(rc, 0)
            self.assertIn('VERIFY_MODE=changed', buf.getvalue())
            self.assertIn('IMPACTED_TEST_COUNT=1', buf.getvalue())

            # Test failing test returns 1 (not inverted by bool/int check)
            (root / 'pkg' / 'mod.py').write_text('VALUE = 0\n', encoding='utf-8')
            rc_fail = cli.main(['verify', '--root', str(root), '--modules', 'tests.test_sample'])
            self.assertEqual(rc_fail, 1)

    def test_changed_and_modules_union_with_deleted_py(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_repo(root, passing=True)
            (root / 'tests' / 'test_deleted.py').write_text(
                'import unittest\n', encoding='utf-8',
            )
            _git(root, 'add', '.')
            _git(root, 'commit', '-m', 'add deleted')
            (root / 'tests' / 'test_deleted.py').unlink()

            passed, info = run_changed_verification(
                root,
                explicit_modules=['tests.test_sample'],
                include_changed=True,
            )
            self.assertTrue(passed)
            self.assertEqual(info['test_modules'], ['tests.test_sample'])

    def test_changed_with_invalid_base_and_modules_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_repo(root, passing=True)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main([
                    'verify', '--root', str(root),
                    '--changed', '--base', 'nonexistent_ref',
                    '--modules', 'tests.test_sample',
                ])
            self.assertNotEqual(rc, 0)
            self.assertIn('VERIFY_MODE=full_fallback', buf.getvalue())

    def test_changed_with_syntax_error_and_modules_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_repo(root, passing=True)
            (root / 'pkg' / 'broken.py').write_text('def broken(:\n', encoding='utf-8')
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main([
                    'verify', '--root', str(root),
                    '--changed', '--modules', 'tests.test_sample',
                ])
            self.assertNotEqual(rc, 0)
            self.assertIn('ast_parse_error', buf.getvalue())

    def test_modules_zero_tests_executed_returns_nonzero(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(['verify', '--modules', 'json'])
        self.assertNotEqual(rc, 0)
        self.assertIn('zero_tests_executed', buf.getvalue())

    def test_full_with_root_validates_target_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_repo(root, passing=False)
            rc = cli.main(['verify', '--full', '--root', str(root)])
            self.assertNotEqual(rc, 0)

    def test_subpackage_relative_imports_resolve_impacted_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'synodx' / 'interfaces').mkdir(parents=True)
            (root / 'tests').mkdir()
            (root / 'synodx' / '__init__.py').write_text('', encoding='utf-8')
            (root / 'synodx' / 'interfaces' / '__init__.py').write_text('', encoding='utf-8')
            (root / 'synodx' / 'interfaces' / 'leaf.py').write_text('VALUE = 1\n', encoding='utf-8')
            (root / 'synodx' / 'facade.py').write_text(
                'from .interfaces.leaf import VALUE\n', encoding='utf-8')
            (root / 'tests' / 'test_facade.py').write_text(
                'import unittest\nfrom synodx import facade\n'
                'class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(facade.VALUE, 1)\n',
                encoding='utf-8')
            impact = resolve_impacted_test_modules(root, ['synodx/interfaces/leaf.py'])
            self.assertFalse(impact['fallback_full'])
            self.assertEqual(impact['test_modules'], ['tests.test_facade'])

    def test_docs_only_and_frontend_only_fast_lanes_skip_full_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_sample_repo(root, passing=True)
            (root / 'docs').mkdir()
            (root / 'docs' / 'guide.md').write_text('# Guide\n', encoding='utf-8')
            (root / '.github' / 'workflows').mkdir(parents=True)
            (root / '.github' / 'workflows' / 'ci.yml').write_text('name: ci\n', encoding='utf-8')
            buf = io.StringIO()
            with redirect_stdout(buf):
                passed, info = run_changed_verification(root, include_changed=True)
            self.assertTrue(passed)
            self.assertEqual(info['mode'], 'docs_only')
            self.assertIn('VERIFY_MODE=docs_only', buf.getvalue())

            (root / 'frontend' / 'src').mkdir(parents=True)
            (root / 'frontend' / 'src' / 'App.tsx').write_text('export const x = 1;\n', encoding='utf-8')
            (root / 'tests' / 'test_dashboard_shell_and_bubble.py').write_text(
                'import unittest\nclass ShellOk(unittest.TestCase):\n'
                '    def test_ok(self): self.assertTrue(True)\n',
                encoding='utf-8',
            )
            _git(root, 'add', 'tests/test_dashboard_shell_and_bubble.py')
            _git(root, 'commit', '-m', 'add shell contract test')
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                passed2, info2 = run_changed_verification(root, include_changed=True)
            self.assertTrue(passed2)
            self.assertEqual(info2['mode'], 'frontend_incremental')
            self.assertEqual(info2['test_modules'], ['tests.test_dashboard_shell_and_bubble'])


if __name__ == '__main__':
    unittest.main()
