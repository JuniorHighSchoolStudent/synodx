"""Universal work-workspace and worktree resolution for work executors."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_command as dc
from synodx.storage.ledgers.store_project_capability_matrix import load_project_pool_usage
from tests.test_dispatch_command import (
    make_project, seed_evidence, write_quota_evidence,
)

_NOW = 12345


def _git_worktree(test):
    temp = tempfile.TemporaryDirectory(prefix='dw-ws-git-')
    test.addCleanup(temp.cleanup)
    root = Path(temp.name)
    subprocess.run(['git', 'init', '-q', str(root)], check=True,
                   capture_output=True)
    return root


def _temp_dir(test, prefix='dw-ws-root-'):
    temp = tempfile.TemporaryDirectory(prefix=prefix)
    test.addCleanup(temp.cleanup)
    return Path(temp.name)


def _native_executor():
    return {
        'pool': 'pool-exec',
        'model_id': 'model-exec',
        'modes': ['work'],
        'argv_template': [sys.executable, '-B', '-c', 'print("ok")'],
    }


def _seat():
    return {'pool': 'pool-exec', 'model': 'model-exec', 'role': 'EXEC-E1'}


def _ok_outcome():
    return {'exit_code': 0, 'error_code': None, 'duration_ms': 0,
            'stderr_excerpt': '', 'reply_text': 'ok'}


class ResolverTests(unittest.TestCase):
    def test_explicit_directory_is_resolved(self):
        root = _temp_dir(self)
        ws = _temp_dir(self, 'dw-ws-explicit-')
        resolved = dc._resolve_work_workspace('', root, ws)
        self.assertEqual(resolved, ws.resolve())
        self.assertTrue(resolved.is_absolute())

    def test_explicit_missing_directory_fails_closed(self):
        root = _temp_dir(self)
        missing = root / 'missing-worktree'
        with self.assertRaises(ValueError) as ctx:
            dc._resolve_work_workspace('', root, missing)
        self.assertEqual(str(ctx.exception),
                         f'work_workspace_not_directory: {missing}')

    def test_explicit_file_fails_closed(self):
        root = _temp_dir(self)
        file_path = root / 'not-a-directory'
        file_path.write_text('x', encoding='utf-8')
        with self.assertRaises(ValueError) as ctx:
            dc._resolve_work_workspace('', root, file_path)
        self.assertEqual(str(ctx.exception),
                         f'work_workspace_not_directory: {file_path}')

    def test_prompt_detects_first_non_root_git_worktree(self):
        root = _temp_dir(self)
        non_git = _temp_dir(self, 'dw-ws-plain-')
        worktree = _git_worktree(self)
        prompt = (f'Ignore `{non_git}` and root `{root}`; '
                  f'work in `{worktree}` then elsewhere.')
        resolved = dc._resolve_work_workspace(prompt, root, None)
        self.assertEqual(resolved, worktree.resolve())

    def test_prompt_root_worktree_is_not_returned_as_adapted(self):
        root = _git_worktree(self)
        prompt = f'Work strictly in `{root}`.'
        resolved = dc._resolve_work_workspace(prompt, root, None)
        self.assertEqual(resolved, root)
        self.assertIs(resolved, root)

    def test_legacy_extract_wrapper_matches_unified_resolver(self):
        root = _temp_dir(self)
        ws = _git_worktree(self)
        prompt = f'Workspace: `{ws}`'
        self.assertEqual(dc._extract_packaged_workspace(prompt, root, None),
                         ws.resolve())
        self.assertEqual(dc._extract_packaged_workspace('', root, ws),
                         ws.resolve())


class AdaptationBoundaryTests(unittest.TestCase):
    def test_native_executor_returns_explicit_workspace_after_resolution(self):
        root = _temp_dir(self)
        ws = _git_worktree(self)
        runnable = _native_executor()
        args = argparse.Namespace(work_workspace=ws)
        adapted, exec_root = dc._adapt_packaged_patch_runnable(
            runnable, '../outside.md', root, args=args)
        self.assertIs(adapted, runnable)
        self.assertEqual(exec_root, ws.resolve())
        self.assertEqual(runnable['argv_template'],
                         [sys.executable, '-B', '-c', 'print("ok")'])

    def test_native_executor_without_flag_detects_auth_prompt_worktree(self):
        root = _temp_dir(self)
        ws = _git_worktree(self)
        prompt = f'Work strictly in `{ws}`.'
        runnable = _native_executor()
        adapted, exec_root = dc._adapt_packaged_patch_runnable(
            runnable, prompt, root, args=argparse.Namespace(
                work_workspace=None))
        self.assertIs(adapted, runnable)
        self.assertEqual(exec_root, ws.resolve())

    def test_invalid_explicit_workspace_rejected_for_native_executor(self):
        root = _temp_dir(self)
        missing = root / 'absent'
        with self.assertRaises(ValueError):
            dc._adapt_packaged_patch_runnable(
                _native_executor(), '', root,
                args=argparse.Namespace(work_workspace=missing))
        self.assertFalse(missing.exists())

    def test_packaged_bridge_still_injects_flags_with_explicit_workspace(self):
        root = _temp_dir(self)
        ws = _git_worktree(self)
        (ws / 'a.py').write_text('old\n', encoding='utf-8')
        runnable = {
            'pool': 'pool-exec', 'model_id': 'model-exec',
            'argv_template': [
                sys.executable, '-m', 'synodx', 'patch-apply-exec',
                '--workspace', '{project_root}', '--', sys.executable,
                'backend.py'],
            'capability_boundary': {
                'execution_style': 'packaged_context_patch_apply'},
        }
        prompt = ('## Exclusive Write Set\n1. `a.py`\n\n## Verification\n'
                  '- Run `python -m unittest tests.test_example`\n')
        args = argparse.Namespace(work_workspace=ws, inline_file=[],
                                  verify_cmd=None, commit_work=False,
                                  commit_message=None)
        adapted, exec_root = dc._adapt_packaged_patch_runnable(
            runnable, prompt, root, args=args)
        self.assertEqual(exec_root, ws.resolve())
        prefix = adapted['argv_template'][:adapted['argv_template'].index('--')]
        self.assertIn('--allow-path', prefix)
        self.assertIn('--verify-cmd', prefix)
        self.assertIsNot(adapted, runnable)

    def test_cli_help_describes_universal_work_workspace(self):
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest='command', required=True)
        dc.register_dispatch_subcommand(subparsers)
        dispatch_help = subparsers.choices['dispatch'].format_help()
        self.assertIn('explicit isolated worktree for work execution',
                      dispatch_help)


class RunTaskWorkspaceTests(unittest.TestCase):
    def _activate(self, root):
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, root)
        write_active_test_config(root)

    def test_end_to_end_subprocess_uses_explicit_workspace_for_cwd_and_root(self):
        root = _temp_dir(self)
        self._activate(root)
        ws = _git_worktree(self)
        script = ('import json, os, sys\n'
                  'sys.stdout.write(json.dumps('
                  '{"cwd": os.getcwd(), "root": sys.argv[1]}))\n')
        executor = {
            'pool': 'pool-exec', 'model_id': 'model-exec',
            'modes': ['work'], 'timeout_sec': 30,
            'argv_template': [sys.executable, '-B', '-c', script,
                              '{project_root}'],
        }
        args = argparse.Namespace(work_workspace=ws, inline_file=[])
        task = dc._run_task(_seat(), [executor], 'do work', root, {},
                            args=args, auth_prompt='do work')
        self.assertEqual(task['status'], 'dispatched')
        self.assertTrue(task['outcome']['ok'], task['outcome'])
        location = json.loads(task['outcome']['stdout'])
        expected = ws.resolve()
        self.assertEqual(Path(location['cwd']).resolve(), expected)
        self.assertEqual(Path(location['root']).resolve(), expected)
        self.assertEqual(Path(task['adapted_workspace']), expected)

    def test_auth_prompt_worktree_detection_reaches_executor(self):
        root = _temp_dir(self)
        self._activate(root)
        ws = _git_worktree(self)
        prompt = f'Task package. Work strictly in `{ws}`.\n'
        with mock.patch.object(dc, 'run_declarative_executor',
                               return_value=_ok_outcome()) as patched:
            task = dc._run_task(_seat(), [_native_executor()], prompt, root,
                                {}, args=argparse.Namespace(
                                    work_workspace=None),
                                auth_prompt=prompt)
        exec_root = patched.call_args.args[2]
        self.assertEqual(Path(exec_root), ws.resolve())
        self.assertEqual(Path(task['adapted_workspace']), ws.resolve())

    def test_inline_reference_worktree_cannot_redirect_native_executor(self):
        root = _temp_dir(self)
        self._activate(root)
        ws = _git_worktree(self)
        inline_path = root / 'reference.md'
        inline_path.write_text(
            f'Reference only. Authoritative workspace: `{ws}`\n',
            encoding='utf-8')
        task_prompt = '# Task\n\nRead the attached material.\n'
        composed, materials = dc.compose_prompt(task_prompt, [inline_path])
        self.assertEqual(len(materials), 1)
        self.assertIn(str(ws), composed)
        with mock.patch.object(dc, 'run_declarative_executor',
                               return_value=_ok_outcome()) as patched:
            task = dc._run_task(_seat(), [_native_executor()], composed, root,
                                {}, args=argparse.Namespace(
                                    work_workspace=None),
                                auth_prompt=task_prompt)
        exec_root = patched.call_args.args[2]
        self.assertEqual(Path(exec_root).resolve(), root.resolve())
        self.assertIs(patched.call_args.args[1], composed)
        self.assertNotIn('adapted_workspace', task)

    def test_invalid_workspace_raises_without_spawning_or_touching_root(self):
        root = _temp_dir(self)
        missing = root / 'missing-wt'
        before = sorted(root.iterdir())
        with mock.patch.object(dc, 'run_declarative_executor') as patched:
            with self.assertRaises(ValueError) as ctx:
                dc._run_task(_seat(), [_native_executor()], 'do work', root,
                             {}, args=argparse.Namespace(
                                 work_workspace=missing),
                             auth_prompt='do work')
        self.assertIn('work_workspace_not_directory', str(ctx.exception))
        patched.assert_not_called()
        self.assertEqual(sorted(root.iterdir()), before)
        self.assertFalse(missing.exists())

    def test_invalid_workspace_does_not_invoke_before_run(self):
        root = _temp_dir(self)
        missing = root / 'missing-before-run'
        before_run = mock.Mock(return_value={'recorded': True})
        with mock.patch.object(dc, 'run_declarative_executor') as patched:
            with self.assertRaises(ValueError) as ctx:
                dc._run_task(_seat(), [_native_executor()], 'do work', root,
                             {}, before_run=before_run,
                             args=argparse.Namespace(work_workspace=missing),
                             auth_prompt='do work')
        self.assertIn('work_workspace_not_directory', str(ctx.exception))
        before_run.assert_not_called()
        patched.assert_not_called()


class ReceiptWorkspaceTests(unittest.TestCase):
    def _finish(self, task):
        args = argparse.Namespace(output=None)
        selection = {'exec_seats': [{'role': 'EXEC-E1'}], 'audit_seats': []}
        with mock.patch.object(dc, '_run_task', return_value=task):
            return dc._finish(args, Path(tempfile.gettempdir()), {}, selection,
                              'prompt', {}, [], auth_prompt='prompt')

    def _task(self, **extra):
        return {
            'status': 'dispatched',
            'outcome': {'exit_code': 1, 'error_code': 'exit_1',
                        'duration_ms': 0, 'stderr_excerpt': '',
                        'reply_text': ''},
            'capability': {'status': 'unknown', 'argv': None},
            'patterns': (), 'pool_usage_recorded': None, **extra,
        }

    def test_finish_records_adapted_workspace_in_receipt(self):
        ws = _temp_dir(self)
        receipt, code = self._finish(
            self._task(adapted_workspace=str(ws)))
        self.assertEqual(code, 2)
        self.assertEqual(receipt['adapted_workspace'], str(ws))

    def test_finish_omits_adapted_workspace_when_not_adapted(self):
        receipt, _ = self._finish(self._task())
        self.assertNotIn('adapted_workspace', receipt)


class DispatchCliWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.root = _temp_dir(self, 'dw-ws-project-')
        self.fake_home = _temp_dir(self, 'dw-ws-home-')
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.env = mock.patch.dict(os.environ, {
            'HOME': str(self.fake_home),
            'USERPROFILE': str(self.fake_home),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.parser = argparse.ArgumentParser()
        dc.register_dispatch_subcommand(
            self.parser.add_subparsers(dest='command', required=True))

    def _task_file(self):
        path = self.root / 'task.md'
        path.write_text('Do the work and report.', encoding='utf-8')
        return str(path)

    def _args(self, *extra):
        return self.parser.parse_args([
            'dispatch', '--task-file', self._task_file(),
            '--exec-roles', 'EXEC-E2', '--project-root', str(self.root),
            '--now-ts', str(_NOW),
            '--quota-evidence', write_quota_evidence(self.root), *extra,
        ])

    def _run(self, *extra):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = dc.execute_dispatch_subcommand(self._args(*extra))
        return code, json.loads(output.getvalue())

    def test_relative_project_root_is_recorded_absolute(self):
        make_project(self.root)
        seed_evidence(self.root)
        old_cwd = os.getcwd()
        os.chdir(self.root)
        try:
            args = self.parser.parse_args([
                'dispatch', '--task-file', self._task_file(),
                '--exec-roles', 'EXEC-E2', '--project-root', '.',
                '--now-ts', str(_NOW),
                '--quota-evidence', write_quota_evidence(self.root),
            ])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = dc.execute_dispatch_subcommand(args)
        finally:
            os.chdir(old_cwd)
        receipt = json.loads(output.getvalue())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['project_root'], str(self.root.resolve()))
        self.assertNotEqual(receipt['project_root'], '.')

    def test_invalid_work_workspace_returns_nonzero_without_spawning(self):
        marker = self.root / 'spawned.marker'
        script = (f'from pathlib import Path\n'
                  f'Path({str(marker)!r}).write_text("spawned", '
                  f'encoding="utf-8")\nprint("ok")\n')
        make_project(self.root, executor_script=script)
        seed_evidence(self.root)
        missing = self.root / 'missing-worktree'
        code, receipt = self._run('--work-workspace', str(missing),
                                  '--no-record-usage')
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertIn('work_workspace_not_directory', receipt['code'])
        self.assertFalse(marker.exists())

    def test_invalid_work_workspace_without_no_record_usage_does_not_record_usage(self):
        marker = self.root / 'spawned.marker'
        script = (f'from pathlib import Path\n'
                  f'Path({str(marker)!r}).write_text("spawned", '
                  f'encoding="utf-8")\nprint("ok")\n')
        make_project(self.root, executor_script=script)
        seed_evidence(self.root)
        before_usage = load_project_pool_usage(self.root)
        missing = self.root / 'missing-worktree'
        code, receipt = self._run('--work-workspace', str(missing))
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertIn('work_workspace_not_directory', receipt['code'])
        self.assertFalse(marker.exists())
        self.assertEqual(load_project_pool_usage(self.root), before_usage)


if __name__ == '__main__':
    unittest.main()
