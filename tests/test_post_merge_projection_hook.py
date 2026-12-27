"""Tests for WP-H2 live SSOT derived projection and chained post-merge hook."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli
from synodx.interfaces.governance import verification
from synodx.interfaces.governance.arch_layer_catalog import classify_module_name
from synodx.interfaces.dashboard.dashboard_snapshot_service import _legacy_projection, _projection
from synodx.interfaces.governance.post_merge_projection_hook import DERIVED_PROJECTION_SCHEMA, HOOK_MARKER_BEGIN, HOOK_MARKER_END, USER_ORIG_DIRNAME, USER_ORIG_SUFFIX, PostMergeProjectionHookError, build_live_status_projection, default_derived_projection_paths, get_post_merge_hook_status, install_post_merge_hook, run_post_merge_projection_hook, sync_live_status_projection, uninstall_post_merge_hook, verify_derived_status_projection, worktree_identity

_SOURCE_ROOT = Path(__file__).resolve().parent.parent
_ROADMAP = """# Roadmap

## 当前切片

| `roadmap_item_id` | `work_ref` | `coverage` | `depends_on` | `requirement` |
|---|---|---|---|---|
| `WP-H2-TEST-ITEM` | `slice-wp-h2-test` | `full_item` | `—` | Test slice requirement |
"""

_ARCHIVE_ROADMAP = """# Roadmap Archive

## 历史切片归档

| `roadmap_item_id` | `work_ref` | `coverage` | `depends_on` | `requirement` |
|---|---|---|---|---|
| `WP-H2-ARCHIVED-ITEM` | `slice-wp-h2-archived` | `full_item` | `—` | Archived slice requirement |
"""


def _write_roadmap(root, text, name='roadmap.md'):
    docs = root / 'docs'
    docs.mkdir(parents=True, exist_ok=True)
    path = docs / name
    path.write_text(text, encoding='utf-8')
    return path


def _git(root, *args, env=None):
    proc = subprocess.run(
        ['git', '-C', str(root), *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode('utf-8', 'replace')
        raise AssertionError(f'git {args} failed: {detail}')
    return proc.stdout.decode('utf-8', 'replace').strip()


def _init_repo(root):
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 'test@example.com')
    _git(root, 'config', 'user.name', 'Test User')
    (root / 'docs').mkdir(exist_ok=True)
    (root / 'docs' / 'roadmap.md').write_text(_ROADMAP, encoding='utf-8')
    _git(root, 'add', 'docs/roadmap.md')
    _git(root, 'commit', '-q', '-m', 'initial')
    return root


def _hook_paths(root):
    hooks = root / '.git' / 'hooks'
    return hooks / 'post-merge', hooks / USER_ORIG_DIRNAME / 'post-merge'


def _cli(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def _hook_env():
    env = dict(os.environ)
    env['PYTHONPATH'] = str(_SOURCE_ROOT)
    return env


def _find_posix_sh() -> str:
    found = shutil.which('sh')
    if found:
        return found
    git = shutil.which('git')
    if git:
        git_prefix = Path(git).resolve().parent.parent
        for candidate in (git_prefix / 'bin' / 'sh.exe',
                          git_prefix / 'usr' / 'bin' / 'sh.exe'):
            if candidate.is_file():
                return str(candidate)
    raise unittest.SkipTest('posix sh not found')


class LiveProjectionTests(unittest.TestCase):
    def test_auto_cli_writes_worktree_partitioned_paths_and_clean_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            code, out, err = _cli([
                'docs', 'sync-status', '--auto', '--root', str(root),
                '--format', 'json'])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload['schema'], DERIVED_PROJECTION_SCHEMA)
            self.assertEqual(payload['worktree_key'], worktree_identity(root)['worktree_key'])
            derived = (root / '.git' / 'synodx' / 'derived-status'
                       / 'worktrees' / payload['worktree_key'])
            json_path, md_path = default_derived_projection_paths(root)
            self.assertEqual(json_path, derived / 'status-projection.json')
            self.assertEqual(md_path, derived / 'status-projection.md')
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            data = _read_json(json_path)
            check = verify_derived_status_projection(root, data)
            self.assertTrue(check['valid'], check)
            self.assertEqual(check['freshness'], 'fresh', check)
            self.assertEqual(data['open_blockers_status'], 'unknown')
            self.assertEqual(data['open_blockers'], [])
            self.assertEqual(data['multi_agent_collaboration'], {
                'status': 'unknown', 'source': 'auto_ssot_derived'})
            self.assertTrue(data['roadmap_projection'])
            for item in data['roadmap_projection']:
                self.assertEqual(item['status'], 'unknown')
                self.assertNotIn('priority', item)
            self.assertIn('自动生成', md_path.read_text(encoding='utf-8'))
            self.assertEqual(_git(root, 'status', '--porcelain'), '')

    def test_build_projection_keeps_honest_unknown_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            projection = build_live_status_projection(root, recorded_at='2026-01-01T00:00:00+00:00')
            self.assertEqual(projection['recorded_at'], '2026-01-01T00:00:00+00:00')
            self.assertEqual(projection['open_blockers_status'], 'unknown')
            self.assertTrue(projection['git']['available'])
            self.assertEqual(projection['git']['branch'], _git(root, 'rev-parse', '--abbrev-ref', 'HEAD'))
            self.assertEqual(projection['git']['head'], _git(root, 'rev-parse', 'HEAD'))
            self.assertEqual(projection['architecture_summary']['total_modules'], 0)
            body = {key: value for key, value in projection.items() if key != 'projection_digest'}
            self.assertIn('schema', body)
            self.assertIsInstance(projection['projection_digest'], str)
            self.assertEqual(len(projection['projection_digest']), 64)
            self.assertTrue(body)

    def test_unavailable_git_head_is_never_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'plain'
            root.mkdir()
            result = sync_live_status_projection(root)
            data = _read_json(result['projection_json_path'])
            self.assertFalse(data['git']['available'])
            self.assertEqual(data['git']['head'], 'unknown')
            check = verify_derived_status_projection(root, data)
            self.assertTrue(check['valid'])
            self.assertEqual(check['freshness'], 'unknown')
            self.assertEqual(check['reason'], 'git_head_unavailable')

    def test_corrupt_projection_is_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            projection = build_live_status_projection(root)
            projection['open_blockers'] = ['fabricated']
            check = verify_derived_status_projection(root, projection)
            self.assertFalse(check['valid'])
            self.assertEqual(check['freshness'], 'invalid')
            self.assertEqual(check['reason'], 'digest_mismatch')


class WorktreeIsolationTests(unittest.TestCase):
    def test_sibling_worktrees_have_distinct_projection_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            main = _init_repo(Path(tmp) / 'main')
            first_head = _git(main, 'rev-parse', 'HEAD')
            _git(main, 'checkout', '-q', '-b', 'feature')
            (main / 'docs' / 'roadmap.md').write_text(
                _ROADMAP + '\nfeature addition\n', encoding='utf-8')
            _git(main, 'add', 'docs/roadmap.md')
            _git(main, 'commit', '-q', '-m', 'feature')
            sibling = Path(tmp) / 'sibling'
            _git(main, 'worktree', 'add', '-q', '-b', 'sibling-branch',
                 str(sibling), first_head)
            self.assertEqual(_git(sibling, 'rev-parse', 'HEAD'), first_head)
            self.assertNotEqual(_git(sibling, 'rev-parse', 'HEAD'),
                                _git(main, 'rev-parse', 'HEAD'))
            sync_live_status_projection(main)
            sync_live_status_projection(sibling)
            main_key = worktree_identity(main)['worktree_key']
            sibling_key = worktree_identity(sibling)['worktree_key']
            self.assertNotEqual(main_key, sibling_key)
            main_json, _ = default_derived_projection_paths(main)
            sibling_json, _ = default_derived_projection_paths(sibling)
            self.assertNotEqual(main_json, sibling_json)
            self.assertTrue(main_json.is_file())
            self.assertTrue(sibling_json.is_file())
            self.assertEqual(
                verify_derived_status_projection(sibling, _read_json(sibling_json))['freshness'],
                'fresh')

    def test_dashboard_rejects_copied_cross_worktree_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            main = _init_repo(Path(tmp) / 'main')
            sibling = Path(tmp) / 'sibling'
            _git(main, 'worktree', 'add', '-q', '-b', 'sibling-branch', str(sibling))
            sync_live_status_projection(main)
            main_json, _ = default_derived_projection_paths(main)
            sibling_json, _ = default_derived_projection_paths(sibling)
            sibling_json.parent.mkdir(parents=True, exist_ok=True)
            sibling_json.write_bytes(main_json.read_bytes())
            result = _projection(sibling, None)
            self.assertEqual(result['projection_freshness'], 'stale')
            self.assertEqual(result['projection_stale_reason'], 'worktree_root_mismatch')
            self.assertNotIn('projection_source', result)


class HookLifecycleTests(unittest.TestCase):
    def test_standalone_install_status_reinstall_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            result = install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(result['status'], 'installed')
            self.assertFalse(result['user_hook_backed_up'])
            self.assertTrue(hook.is_file())
            self.assertFalse(backup.exists())
            text = hook.read_text(encoding='utf-8')
            self.assertIn(HOOK_MARKER_BEGIN, text)
            self.assertIn(HOOK_MARKER_END, text)
            status = get_post_merge_hook_status(root)
            self.assertTrue(status['managed_block_installed'])
            self.assertFalse(status['user_hook_backed_up'])
            install_post_merge_hook(root, python_executable=sys.executable)
            self.assertIn(HOOK_MARKER_BEGIN, hook.read_text(encoding='utf-8'))
            result = uninstall_post_merge_hook(root)
            self.assertEqual(result['status'], 'uninstalled')
            self.assertFalse(result['restored_user_hook'])
            self.assertFalse(hook.exists())

    def _assert_wrapped_shell_hook(self, exit_code):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            marker = root / 'orig-ran.txt'
            original = ('#!/bin/sh\n'
                        f'echo ran > "{marker.as_posix()}"\n'
                        f'exit {exit_code}\n')
            hook.write_bytes(original.encode('utf-8'))
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
            install_post_merge_hook(root, python_executable=sys.executable)
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_bytes(), original.encode('utf-8'))
            proc = subprocess.run(
                [_find_posix_sh(), str(hook)], cwd=str(root), env=_hook_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(proc.returncode, exit_code,
                             proc.stderr.decode('utf-8', 'replace'))
            self.assertTrue(marker.is_file())
            json_path, md_path = default_derived_projection_paths(root)
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            data = _read_json(json_path)
            self.assertEqual(data['git']['head'], _git(root, 'rev-parse', 'HEAD'))
            result = uninstall_post_merge_hook(root)
            self.assertTrue(result['restored_user_hook'])
            self.assertEqual(hook.read_bytes(), original.encode('utf-8'))
            self.assertFalse(backup.parent.exists())

    def test_wrapped_shell_hook_exit_zero_is_preserved(self):
        self._assert_wrapped_shell_hook(0)

    def test_wrapped_shell_hook_exit_seven_is_preserved(self):
        self._assert_wrapped_shell_hook(7)

    def test_wrap_python_hook_runs_cleanly_and_restores_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            marker = root / 'python-hook-ran.txt'
            original = (f'#!{Path(sys.executable).as_posix()}\n'
                        'from pathlib import Path\n'
                        f'Path({str(marker)!r}).write_text("ran", encoding="utf-8")\n')
            hook.write_bytes(original.encode('utf-8'))
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
            install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(backup.read_bytes(), original.encode('utf-8'))
            proc = subprocess.run(
                [_find_posix_sh(), str(hook)], cwd=str(root), env=_hook_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
            self.assertTrue(marker.is_file())
            json_path, _ = default_derived_projection_paths(root)
            self.assertTrue(json_path.is_file())
            result = uninstall_post_merge_hook(root)
            self.assertTrue(result['restored_user_hook'])
            self.assertEqual(hook.read_bytes(), original.encode('utf-8'))

    def test_wrap_non_shell_non_executable_hook_restores_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            original = 'plain text hook without shebang\n'
            hook.write_bytes(original.encode('utf-8'))
            if os.name != 'nt':
                hook.chmod(0o644)
                self.assertFalse(hook.stat().st_mode & stat.S_IXUSR)
            install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(backup.read_bytes(), original.encode('utf-8'))
            proc = subprocess.run(
                [_find_posix_sh(), str(hook)], cwd=str(root), env=_hook_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
            json_path, _ = default_derived_projection_paths(root)
            self.assertTrue(json_path.is_file())
            result = uninstall_post_merge_hook(root)
            self.assertTrue(result['restored_user_hook'])
            self.assertEqual(hook.read_bytes(), original.encode('utf-8'))
            if os.name != 'nt':
                self.assertFalse(hook.stat().st_mode & stat.S_IXUSR)

    def test_external_replacement_conflict_keeps_both_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            original = '#!/bin/sh\necho original\n'
            hook.write_text(original, encoding='utf-8')
            install_post_merge_hook(root, python_executable=sys.executable)
            replacement = '#!/bin/sh\necho replaced\n'
            hook.write_text(replacement, encoding='utf-8')
            with self.assertRaises(PostMergeProjectionHookError) as ctx:
                install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(ctx.exception.code, 'hook_externally_modified_conflict')
            self.assertEqual(hook.read_text(encoding='utf-8'), replacement)
            self.assertEqual(backup.read_text(encoding='utf-8'), original)
            with self.assertRaises(PostMergeProjectionHookError) as ctx:
                uninstall_post_merge_hook(root)
            self.assertEqual(ctx.exception.code, 'hook_externally_modified_conflict')
            self.assertEqual(hook.read_text(encoding='utf-8'), replacement)
            self.assertEqual(backup.read_text(encoding='utf-8'), original)

    def test_same_line_prefix_before_marker_conflicts_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            original = '#!/bin/sh\necho original-user-hook\n'
            hook.write_bytes(original.encode('utf-8'))
            install_post_merge_hook(root, python_executable=sys.executable)
            modified = (
                '#!/bin/sh\n'
                'echo local-check  # >>> synodx post-merge projection hook >>>\n'
            ).encode('utf-8')
            hook.write_bytes(modified)
            backup_bytes = backup.read_bytes()
            with self.assertRaises(PostMergeProjectionHookError) as ctx:
                install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(ctx.exception.code,
                             'hook_externally_modified_conflict')
            self.assertEqual(hook.read_bytes(), modified)
            self.assertEqual(backup.read_bytes(), backup_bytes)
            with self.assertRaises(PostMergeProjectionHookError) as ctx:
                uninstall_post_merge_hook(root)
            self.assertEqual(ctx.exception.code,
                             'hook_externally_modified_conflict')
            self.assertEqual(hook.read_bytes(), modified)
            self.assertEqual(backup.read_bytes(), backup_bytes)

    def test_custom_command_outside_markers_conflicts_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            for placement in ('before_begin', 'after_end'):
                with self.subTest(placement=placement):
                    repo = _init_repo(Path(tmp) / placement)
                    hook, backup = _hook_paths(repo)
                    original = '#!/bin/sh\necho original-user-hook\n'
                    hook.write_text(original, encoding='utf-8')
                    install_post_merge_hook(repo, python_executable=sys.executable)
                    lines = hook.read_text(encoding='utf-8').splitlines()
                    begin = next(i for i, line in enumerate(lines)
                                 if HOOK_MARKER_BEGIN in line)
                    end = next(i for i, line in enumerate(lines)
                               if HOOK_MARKER_END in line)
                    custom = 'echo custom-user-command'
                    if placement == 'before_begin':
                        lines.insert(begin, custom)
                    else:
                        lines.insert(end + 1, custom)
                    modified = '\n'.join(lines) + '\n'
                    hook.write_text(modified, encoding='utf-8')
                    backup_bytes = backup.read_bytes()
                    with self.assertRaises(PostMergeProjectionHookError) as ctx:
                        install_post_merge_hook(repo, python_executable=sys.executable)
                    self.assertEqual(ctx.exception.code,
                                     'hook_externally_modified_conflict')
                    self.assertEqual(hook.read_text(encoding='utf-8'), modified)
                    self.assertEqual(backup.read_bytes(), backup_bytes)
                    with self.assertRaises(PostMergeProjectionHookError) as ctx:
                        uninstall_post_merge_hook(repo)
                    self.assertEqual(ctx.exception.code,
                                     'hook_externally_modified_conflict')
                    self.assertEqual(hook.read_text(encoding='utf-8'), modified)
                    self.assertEqual(backup.read_bytes(), backup_bytes)

    def test_backup_conflict_with_unmanaged_hook_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, _ = _hook_paths(root)
            legacy = hook.parent / ('post-merge' + USER_ORIG_SUFFIX)
            hook.write_text('#!/bin/sh\necho user\n', encoding='utf-8')
            legacy.write_text('#!/bin/sh\necho backup\n', encoding='utf-8')
            with self.assertRaises(PostMergeProjectionHookError) as ctx:
                install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(ctx.exception.code, 'existing_hook_backup_conflict')
            self.assertEqual(hook.read_text(encoding='utf-8'), '#!/bin/sh\necho user\n')
            self.assertEqual(legacy.read_text(encoding='utf-8'),
                             '#!/bin/sh\necho backup\n')

    def test_wrapped_hook_keeps_exact_post_merge_basename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            original = ('#!/bin/sh\n'
                        'if [ "${0##*/}" = "post-merge" ]; then\n'
                        '  exit 7\n'
                        'else\n'
                        '  exit 0\n'
                        'fi\n')
            hook.write_bytes(original.encode('utf-8'))
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
            install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(backup.read_bytes(), original.encode('utf-8'))
            proc = subprocess.run(
                [_find_posix_sh(), str(hook)], cwd=str(root), env=_hook_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(proc.returncode, 7,
                             proc.stderr.decode('utf-8', 'replace'))
            json_path, md_path = default_derived_projection_paths(root)
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            self.assertEqual(_read_json(json_path)['git']['head'],
                             _git(root, 'rev-parse', 'HEAD'))

    def test_publish_failure_rolls_back_original_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            hook, backup = _hook_paths(root)
            original = '#!/bin/sh\necho original-user-hook\n'
            hook.write_bytes(original.encode('utf-8'))
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
            real_replace = os.replace

            def failing_replace(src, dst):
                if str(src).endswith('.tmp'):
                    raise OSError('simulated publish failure')
                return real_replace(src, dst)

            with mock.patch('synodx.interfaces.governance.post_merge_projection_hook.os.replace',
                            side_effect=failing_replace):
                with self.assertRaises(OSError):
                    install_post_merge_hook(root, python_executable=sys.executable)
            self.assertEqual(hook.read_bytes(), original.encode('utf-8'))
            self.assertFalse(backup.exists())
            self.assertFalse(backup.parent.exists())
            leftovers = list(hook.parent.glob('.synodx-hook-*.tmp'))
            self.assertEqual(leftovers, [])

    def test_run_hook_is_fail_safe_outside_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'plain'
            root.mkdir()
            result = run_post_merge_projection_hook(root)
            self.assertEqual(result['status'], 'ok')


class RealMergeE2ETests(unittest.TestCase):
    def test_real_merge_fires_hook_and_creates_clean_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            base_branch = _git(root, 'rev-parse', '--abbrev-ref', 'HEAD')
            code, out, err = _cli([
                'docs', 'hook', 'install', '--root', str(root),
                '--python-executable', sys.executable])
            self.assertEqual(code, 0, out + err)
            hook, _ = _hook_paths(root)
            self.assertTrue(hook.is_file())
            _git(root, 'checkout', '-q', '-b', 'feature')
            (root / 'docs' / 'roadmap.md').write_text(
                _ROADMAP + '\nmerged feature\n', encoding='utf-8')
            _git(root, 'add', 'docs/roadmap.md')
            _git(root, 'commit', '-q', '-m', 'feature')
            feature_head = _git(root, 'rev-parse', 'HEAD')
            _git(root, 'checkout', '-q', base_branch)
            _git(root, 'merge', '--no-ff', 'feature', '-m', 'merge feature',
                 env=_hook_env())
            new_head = _git(root, 'rev-parse', 'HEAD')
            self.assertNotEqual(new_head, feature_head)
            json_path, md_path = default_derived_projection_paths(root)
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            data = _read_json(json_path)
            self.assertEqual(data['git']['head'], new_head)
            status = get_post_merge_hook_status(root)
            self.assertEqual(status['last_projection_head'], new_head)
            self.assertEqual(status['projection_verification']['freshness'], 'fresh')
            self.assertTrue((json_path.parent / 'post-merge-hook.log').is_file())
            self.assertEqual(_git(root, 'status', '--porcelain'), '')


class DashboardPriorityTests(unittest.TestCase):
    def test_fresh_derived_projection_is_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            sync_live_status_projection(root)
            result = _projection(root, None)
            self.assertEqual(result['projection_source'], 'auto_ssot_derived')
            self.assertEqual(result['projection_freshness'], 'fresh')
            self.assertIn('architecture_layers', result)
            self.assertIn('roadmap_projection', result)
            self.assertIn('open_blockers', result)
            self.assertIn('multi_agent_collaboration', result)

    def test_recorded_git_unavailable_while_live_git_exists_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            unavailable = {'available': False, 'head': 'unknown', 'branch': 'unknown'}
            with mock.patch('synodx.interfaces.governance.post_merge_projection_hook._git_info',
                            return_value=unavailable):
                sync_live_status_projection(root)
            json_path, _ = default_derived_projection_paths(root)
            data = _read_json(json_path)
            self.assertFalse(data['git']['available'])
            check = verify_derived_status_projection(root, data)
            self.assertTrue(check['valid'])
            self.assertEqual(check['freshness'], 'stale')
            self.assertEqual(check['reason'], 'git_head_mismatch')
            result = _projection(root, None)
            self.assertEqual(result['projection_freshness'], 'stale')
            self.assertEqual(result['projection_stale_reason'], 'git_head_mismatch')
            self.assertNotIn('projection_source', result)

    def test_advanced_head_falls_back_as_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            sync_live_status_projection(root)
            (root / 'docs' / 'roadmap.md').write_text(
                _ROADMAP + '\nnew slice\n', encoding='utf-8')
            _git(root, 'add', 'docs/roadmap.md')
            _git(root, 'commit', '-q', '-m', 'advance head')
            result = _projection(root, None)
            self.assertEqual(result['projection_freshness'], 'stale')
            self.assertEqual(result['projection_stale_reason'], 'git_head_mismatch')
            self.assertNotIn('projection_source', result)

    def test_unresolvable_derived_path_falls_back_to_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            (root / 'docs').mkdir(parents=True)
            (root / 'docs' / 'roadmap.md').write_text(_ROADMAP, encoding='utf-8')
            with mock.patch(
                'synodx.interfaces.dashboard.dashboard_snapshot_service.default_derived_projection_paths',
                side_effect=ValueError('symlink or junction in path'),
            ):
                result = _projection(root, None)
            self.assertEqual(result['architecture_layers'], [])
            self.assertEqual(result['open_blockers'], [])
            self.assertEqual(result['multi_agent_collaboration'], {})
            self.assertIn('WP-H2-TEST-ITEM', json.dumps(result))
            self.assertNotIn('projection_source', result)
            self.assertNotIn('projection_freshness', result)

    def test_corrupt_digest_falls_back_as_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            sync_live_status_projection(root)
            json_path, _ = default_derived_projection_paths(root)
            data = _read_json(json_path)
            data['open_blockers'] = ['fabricated']
            json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                                 encoding='utf-8')
            result = _projection(root, None)
            self.assertEqual(result['projection_freshness'], 'invalid_fallback')
            self.assertEqual(result['projection_stale_reason'], 'digest_mismatch')
            self.assertNotIn('projection_source', result)


class DualRoadmapConsumerTests(unittest.TestCase):
    def test_verification_roadmap_audit_exact_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            root.mkdir()
            _write_roadmap(root, _ROADMAP)
            _write_roadmap(root, _ARCHIVE_ROADMAP, 'roadmap-archive.md')
            self.assertEqual(verification._roadmap_audit(root), {
                'ok': True, 'item_count': 2, 'active_count': 1,
                'archived_count': 1, 'error': None})
            (root / 'docs' / 'roadmap-archive.md').write_bytes(b'\xff\xfe\x00')
            self.assertEqual(verification._roadmap_audit(root), {
                'ok': False, 'item_count': 0, 'active_count': 0,
                'archived_count': 0, 'error': 'invalid_roadmap_encoding'})

    def test_build_live_status_projection_dual_empty_and_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dual = base / 'dual'
            _write_roadmap(dual, _ROADMAP)
            _write_roadmap(dual, _ARCHIVE_ROADMAP, 'roadmap-archive.md')
            projection = build_live_status_projection(dual)
            ids = [item['roadmap_item_id'] for item in projection['roadmap_projection']]
            self.assertEqual(ids, ['WP-H2-ARCHIVED-ITEM', 'WP-H2-TEST-ITEM'])
            self.assertTrue(all(item['status'] == 'unknown'
                                for item in projection['roadmap_projection']))
            self.assertNotIn('roadmap_error', projection)
            empty = base / 'empty'
            empty.mkdir()
            empty_projection = build_live_status_projection(empty)
            self.assertEqual(empty_projection['roadmap_projection'], [])
            self.assertNotIn('roadmap_error', empty_projection)
            corrupt = base / 'corrupt'
            _write_roadmap(corrupt, _ROADMAP)
            archive = corrupt / 'docs' / 'roadmap-archive.md'
            for payload, expected in ((b'', 'missing_roadmap_archive_table'),
                                      (b'\xff\xfe\x00', 'invalid_roadmap_encoding')):
                with self.subTest(expected=expected):
                    archive.write_bytes(payload)
                    broken = build_live_status_projection(corrupt)
                    self.assertEqual(broken['roadmap_projection'], [])
                    self.assertEqual(broken['roadmap_error'], expected)

    def test_dashboard_live_refreshes_archive_mutations_at_same_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            sync_live_status_projection(root)
            _write_roadmap(root, _ARCHIVE_ROADMAP, 'roadmap-archive.md')
            result = _projection(root, None)
            self.assertEqual(result['projection_source'], 'auto_ssot_derived')
            self.assertEqual(result['projection_freshness'], 'fresh')
            self.assertEqual(
                {item['roadmap_item_id'] for item in result['roadmap_projection']},
                {'WP-H2-ARCHIVED-ITEM', 'WP-H2-TEST-ITEM'})
            self.assertTrue(all(item['status'] == 'unknown'
                                for item in result['roadmap_projection']))
            self.assertNotIn('roadmap_error', result)
            archive = root / 'docs' / 'roadmap-archive.md'
            archive.write_bytes(b'\xff\xfe\x00')
            broken = _projection(root, None)
            self.assertEqual(broken['projection_source'], 'auto_ssot_derived')
            self.assertEqual(broken['roadmap_projection'], [])
            self.assertEqual(broken['roadmap_error'], 'invalid_roadmap_encoding')
            _write_roadmap(root, _ARCHIVE_ROADMAP, 'roadmap-archive.md')
            repaired = _projection(root, None)
            self.assertEqual(
                {item['roadmap_item_id'] for item in repaired['roadmap_projection']},
                {'WP-H2-ARCHIVED-ITEM', 'WP-H2-TEST-ITEM'})
            self.assertNotIn('roadmap_error', repaired)

    def test_legacy_projection_refreshes_live_dual_roadmap_and_clears_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            _write_roadmap(root, _ARCHIVE_ROADMAP, 'roadmap-archive.md')
            legacy_items = [{
                'roadmap_item_id': f'OLD-{i}', 'work_ref': f'old-work-{i}',
                'coverage': 'full_item', 'depends_on': [],
                'requirement': 'old requirement', 'status': 'done',
            } for i in range(11)]
            legacy_data = {
                'architecture_layers': [{'layer_id': 'legacy-layer'}],
                'roadmap_projection': legacy_items,
                'open_blockers': [{'blocking_id': 'legacy-blocker'}],
                'multi_agent_collaboration': {'status': 'legacy'},
                'roadmap_error': 'legacy_error_should_be_cleared',
            }
            legacy_path = (
                root / 'coordination' / 'requests' / 'legacy-20260101'
                / 'product-collab-design-arch-roadmap-projection-001.json')
            legacy_path.parent.mkdir(parents=True, exist_ok=True)
            legacy_path.write_text(json.dumps(legacy_data), encoding='utf-8')
            result = _projection(root, None)
            self.assertEqual(result['architecture_layers'],
                             legacy_data['architecture_layers'])
            self.assertEqual(result['open_blockers'], legacy_data['open_blockers'])
            self.assertEqual(result['multi_agent_collaboration'],
                             legacy_data['multi_agent_collaboration'])
            self.assertEqual(
                {item['roadmap_item_id'] for item in result['roadmap_projection']},
                {'WP-H2-ARCHIVED-ITEM', 'WP-H2-TEST-ITEM'})
            self.assertTrue(all(item['status'] == 'unknown'
                                for item in result['roadmap_projection']))
            self.assertNotIn('roadmap_error', result)
            self.assertEqual(_legacy_projection(root), result)

    def test_explicit_projection_file_is_passed_through_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            _write_roadmap(root, _ARCHIVE_ROADMAP, 'roadmap-archive.md')
            legacy_items = [{
                'roadmap_item_id': f'EXPLICIT-{i}',
                'work_ref': f'explicit-work-{i}',
                'coverage': 'full_item', 'depends_on': [],
                'requirement': 'explicit requirement', 'status': 'done',
            } for i in range(11)]
            payload = {
                'architecture_layers': [{'layer_id': 'explicit-layer'}],
                'roadmap_projection': legacy_items,
                'open_blockers': [{'blocking_id': 'explicit-blocker'}],
                'multi_agent_collaboration': {'status': 'explicit'},
            }
            explicit = root / 'coordination' / 'explicit-projection.json'
            explicit.parent.mkdir(parents=True, exist_ok=True)
            original_bytes = json.dumps(payload).encode('utf-8')
            explicit.write_bytes(original_bytes)
            result = _projection(root, explicit)
            self.assertEqual(result['roadmap_projection'], legacy_items)
            self.assertEqual(result['architecture_layers'],
                             payload['architecture_layers'])
            self.assertEqual(result['open_blockers'], payload['open_blockers'])
            self.assertEqual(result['multi_agent_collaboration'],
                             payload['multi_agent_collaboration'])
            self.assertNotIn('projection_source', result)
            self.assertEqual(explicit.read_bytes(), original_bytes)

    def test_dangling_archive_exposes_error_in_projection_builders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            _write_roadmap(root, _ROADMAP)
            archive = root / 'docs' / 'roadmap-archive.md'
            try:
                archive.symlink_to(root / 'missing-target.md')
                patches = [contextlib.nullcontext(), contextlib.nullcontext()]
            except (OSError, NotImplementedError):
                real_exists, real_is_symlink = Path.exists, Path.is_symlink

                def fake_exists(path_self):
                    if path_self.as_posix() == archive.as_posix():
                        return False
                    return real_exists(path_self)

                def fake_is_symlink(path_self):
                    if path_self.as_posix() == archive.as_posix():
                        return True
                    return real_is_symlink(path_self)

                patches = [
                    mock.patch.object(Path, 'exists', fake_exists),
                    mock.patch.object(Path, 'is_symlink', fake_is_symlink),
                ]
            with contextlib.ExitStack() as stack:
                for patcher in patches:
                    stack.enter_context(patcher)
                projection = build_live_status_projection(root)
                self.assertEqual(projection['roadmap_projection'], [])
                self.assertEqual(projection['roadmap_error'],
                                 'missing_roadmap_archive_table')
                dashboard = _projection(root, None)
                self.assertEqual(dashboard['roadmap_projection'], [])
                self.assertEqual(dashboard['roadmap_error'],
                                 'missing_roadmap_archive_table')


class CLITests(unittest.TestCase):
    def test_sync_without_template_or_auto_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = _cli([
                'docs', 'sync-status', '--root', str(tmp), '--format', 'json'])
            self.assertEqual(code, 1)
            self.assertIn('sync_status_requires_template_or_auto', out + err)

    def test_hook_cli_lifecycle_via_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp) / 'repo')
            code, out, err = _cli([
                'docs', 'hook', 'install', '--root', str(root),
                '--python-executable', sys.executable])
            self.assertEqual(code, 0, out + err)
            self.assertIn('"managed_block_installed": true', out)
            code, out, err = _cli(['docs', 'hook', 'status', '--root', str(root)])
            self.assertEqual(code, 0, out + err)
            self.assertIn('"hook_exists": true', out)
            code, out, err = _cli(['docs', 'hook', 'run', '--root', str(root)])
            self.assertEqual(code, 0, out + err)
            self.assertIn('"status": "ok"', out)
            code, out, err = _cli(['docs', 'hook', 'uninstall', '--root', str(root)])
            self.assertEqual(code, 0, out + err)
            self.assertIn('"status": "uninstalled"', out)

    def test_arch_layer_classification_for_new_modules(self):
        self.assertEqual(classify_module_name('request_archive_compressor'),
                         '5_watchdog_monitor_and_resources')
        self.assertEqual(classify_module_name('post_merge_projection_hook'),
                         '6_doc_governance_and_interfaces')


if __name__ == '__main__':
    unittest.main()
