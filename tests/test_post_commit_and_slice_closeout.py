"""Tests for post-commit projection hook and atomic slice closeout / bindings refresh."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from synodx.interfaces.cli import cli
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.doc_truth_auditor import audit_code_doc_bindings, compute_code_binding_digest
from synodx.interfaces.governance.post_merge_projection_hook import (
    POST_COMMIT_HOOK_MARKER_BEGIN,
    POST_COMMIT_HOOK_MARKER_END,
    USER_ORIG_DIRNAME,
    get_post_merge_hook_status,
    install_all_projection_hooks,
    install_post_commit_hook,
    uninstall_all_projection_hooks,
    uninstall_post_commit_hook,
)
from synodx.interfaces.governance.slice_closeout import (
    BINDINGS_REFRESH_SCHEMA,
    SLICE_CLOSEOUT_SCHEMA,
    refresh_doc_code_bindings,
    run_slice_closeout,
    update_changelog_unreleased,
    update_roadmap_recent_delivery,
)

_SOURCE_ROOT = Path(__file__).resolve().parent.parent

_ROADMAP = """# 实施路线

## 当前交付

- **近期主线交付**：
  - **基线交付**：初始基线。

### 受管产品切片矩阵

| `roadmap_item_id` | `work_ref` | `coverage` | `depends_on` | `requirement` |
|---|---|---|---|---|
| `SLICE-ONE` | `slice-one` | `full_item` | `—` | Initial slice requirement |
"""

_CHANGELOG = """# Changelog

## [Unreleased]

### Added

- Initial feature.

## [0.1.0] - 2026-12-27

### Added

- Baseline release.
"""


def _git(root: Path, *args: str, env: dict | None = None) -> str:
    proc = subprocess.run(
        ['git', '-C', str(root), *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f'git {args} failed: {proc.stderr.decode("utf-8", "replace")}')
    return proc.stdout.decode('utf-8', 'replace').strip()


def _cli(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _init_governed_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 'test@example.com')
    _git(root, 'config', 'user.name', 'Test User')
    (root / 'docs').mkdir(exist_ok=True)
    (root / '.synodx').mkdir(exist_ok=True)
    (root / 'src').mkdir(exist_ok=True)
    (root / 'src' / 'core.py').write_text('VALUE = 1\n', encoding='utf-8')
    (root / 'docs' / 'roadmap.md').write_text(_ROADMAP, encoding='utf-8')
    (root / 'docs' / 'spec.md').write_text('# Spec\n\n## Contract\n\nBody.\n', encoding='utf-8')
    (root / 'CHANGELOG.md').write_text(_CHANGELOG, encoding='utf-8')
    (root / '.synodx' / 'doc-governance-policy.json').write_text(
        json.dumps({'schema': 'doc-governance-policy/1',
                    'bindings_path': '.synodx/doc-code-bindings.json'}),
        encoding='utf-8',
    )
    bindings = {
        'schema': 'governed-doc-code-bindings/1',
        'documents': [{
            'doc_slot': 'spec_doc',
            'path': 'docs/spec.md',
            'owner_role': 'maintainer',
            'required_headings': ['Spec', 'Contract'],
            'bound_code_paths': ['src/core.py'],
            'doc_sha256': '0' * 64,
            'bound_code_digest': '0' * 64,
        }],
    }
    (root / '.synodx' / 'doc-code-bindings.json').write_text(
        json.dumps(bindings, indent=2) + '\n', encoding='utf-8')
    _git(root, 'add', '.')
    _git(root, 'commit', '-q', '-m', 'init')
    return root


class PostCommitHookTests(unittest.TestCase):
    def test_install_status_uninstall_post_commit_and_all_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_governed_repo(Path(tmp) / 'repo')
            res = install_post_commit_hook(root, python_executable=sys.executable)
            self.assertEqual(res['status'], 'installed')
            self.assertEqual(res['hook_name'], 'post-commit')
            hook_text = (root / '.git' / 'hooks' / 'post-commit').read_text(encoding='utf-8')
            self.assertIn(POST_COMMIT_HOOK_MARKER_BEGIN, hook_text)
            self.assertIn(POST_COMMIT_HOOK_MARKER_END, hook_text)

            status = get_post_merge_hook_status(root)
            self.assertFalse(status['managed_block_installed'])
            self.assertTrue(status['post_commit']['managed_block_installed'])
            self.assertTrue(status['hooks']['post-commit']['managed_block_installed'])

            all_res = install_all_projection_hooks(root, python_executable=sys.executable)
            self.assertEqual(all_res['status'], 'installed')
            status2 = get_post_merge_hook_status(root)
            self.assertTrue(status2['managed_block_installed'])
            self.assertTrue(status2['post_commit']['managed_block_installed'])

            un_pc = uninstall_post_commit_hook(root)
            self.assertEqual(un_pc['status'], 'uninstalled')
            self.assertFalse((root / '.git' / 'hooks' / 'post-commit').exists())
            un_all = uninstall_all_projection_hooks(root)
            self.assertEqual(un_all['status'], 'uninstalled')

    def test_post_commit_hook_chains_existing_user_hook_and_refreshes_projection_on_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_governed_repo(Path(tmp) / 'repo')
            hooks_dir = root / '.git' / 'hooks'
            marker_out = root / '.git' / 'user-hook-ran.txt'
            user_hook = hooks_dir / 'post-commit'
            user_hook.write_text(
                f'#!/bin/sh\necho ran > "{marker_out.as_posix()}"\n', encoding='utf-8')
            os.chmod(user_hook, 0o755)

            code, out, err = _cli([
                'docs', 'hook', 'install', '--root', str(root),
                '--post-commit', '--python-executable', sys.executable,
            ])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertTrue(payload['user_hook_backed_up'])
            self.assertTrue((hooks_dir / USER_ORIG_DIRNAME / 'post-commit').is_file())

            env = dict(os.environ)
            env['PYTHONPATH'] = str(_SOURCE_ROOT)
            (root / 'src' / 'core.py').write_text('VALUE = 2\n', encoding='utf-8')
            _git(root, 'add', 'src/core.py')
            _git(root, 'commit', '-q', '-m', 'direct commit on main', env=env)

            status = get_post_merge_hook_status(root)
            self.assertTrue(status['projection_json_exists'])
            self.assertEqual(status['last_projection_head'], _git(root, 'rev-parse', 'HEAD'))
            self.assertTrue(status['projection_verification']['fresh'])
            self.assertTrue(marker_out.is_file())

            code_un, _out_un, err_un = _cli([
                'docs', 'hook', 'uninstall', '--root', str(root), '--post-commit',
            ])
            self.assertEqual(code_un, 0, err_un)
            self.assertIn('user-hook-ran.txt', user_hook.read_text(encoding='utf-8'))


class SliceCloseoutTests(unittest.TestCase):
    def test_refresh_bindings_dry_run_and_write_aligns_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_governed_repo(Path(tmp) / 'repo')
            dry = refresh_doc_code_bindings(root, dry_run=True)
            self.assertEqual(dry['schema'], BINDINGS_REFRESH_SCHEMA)
            self.assertTrue(dry['dry_run'])
            self.assertTrue(dry['changed'])
            self.assertEqual(dry['updated_slots'], ['spec_doc'])
            before = json.loads((root / '.synodx' / 'doc-code-bindings.json').read_text(encoding='utf-8'))
            self.assertEqual(before['documents'][0]['doc_sha256'], '0' * 64)

            applied = refresh_doc_code_bindings(root, dry_run=False)
            self.assertTrue(applied['changed'])
            after = json.loads((root / '.synodx' / 'doc-code-bindings.json').read_text(encoding='utf-8'))
            audit = audit_code_doc_bindings(root, after)
            self.assertTrue(audit['aligned'], audit)
            self.assertEqual(
                after['documents'][0]['bound_code_digest'],
                compute_code_binding_digest(root, ['src/core.py']),
            )
            noop = refresh_doc_code_bindings(root, dry_run=False)
            self.assertFalse(noop['changed'])
            self.assertEqual(noop['unchanged_slots'], ['spec_doc'])

    def test_refresh_bindings_fails_closed_on_missing_required_heading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_governed_repo(Path(tmp) / 'repo')
            (root / 'docs' / 'spec.md').write_text('# Spec\n\nNo contract heading.\n', encoding='utf-8')
            with self.assertRaises(DocGovernanceError) as ctx:
                refresh_doc_code_bindings(root)
            self.assertEqual(ctx.exception.code, 'missing_required_heading')

    def test_atomic_closeout_updates_changelog_roadmap_bindings_and_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_governed_repo(Path(tmp) / 'repo')
            res = run_slice_closeout(
                root,
                slice_id='SLICE-TEST-1',
                changelog_entry='Added post-commit hook and atomic slice closeout.',
                changelog_section='Added',
                roadmap_note='**切片收口自动化**：补齐 post-commit 与 closeout 原子命令。',
                refresh_bindings=True,
                sync_projection=True,
                run_audit=False,
            )
            self.assertEqual(res['schema'], SLICE_CLOSEOUT_SCHEMA)
            self.assertTrue(res['changelog']['changed'])
            self.assertTrue(res['roadmap']['changed'])
            self.assertTrue(res['bindings']['changed'])
            self.assertEqual(res['projection']['status'], 'ok')
            self.assertIn('Added post-commit hook and atomic slice closeout.',
                          (root / 'CHANGELOG.md').read_text(encoding='utf-8'))
            self.assertIn('切片收口自动化', (root / 'docs' / 'roadmap.md').read_text(encoding='utf-8'))

            # Idempotent replay causes zero duplicate entries
            res2 = run_slice_closeout(
                root,
                slice_id='SLICE-TEST-1',
                changelog_entry='Added post-commit hook and atomic slice closeout.',
                changelog_section='Added',
                roadmap_note='**切片收口自动化**：补齐 post-commit 与 closeout 原子命令。',
                refresh_bindings=True,
                sync_projection=True,
                run_audit=False,
            )
            self.assertFalse(res2['changelog']['changed'])
            self.assertFalse(res2['roadmap']['changed'])
            self.assertFalse(res2['bindings']['changed'])

    def test_closeout_rolls_back_changelog_and_roadmap_when_bindings_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_governed_repo(Path(tmp) / 'repo')
            orig_changelog = (root / 'CHANGELOG.md').read_bytes()
            orig_roadmap = (root / 'docs' / 'roadmap.md').read_bytes()
            (root / 'docs' / 'spec.md').write_text('# Spec\n\nBroken heading.\n', encoding='utf-8')
            with self.assertRaises(DocGovernanceError):
                run_slice_closeout(
                    root,
                    changelog_entry='Should be rolled back.',
                    roadmap_note='Should also be rolled back.',
                    refresh_bindings=True,
                    sync_projection=False,
                    run_audit=False,
                )
            self.assertEqual((root / 'CHANGELOG.md').read_bytes(), orig_changelog)
            self.assertEqual((root / 'docs' / 'roadmap.md').read_bytes(), orig_roadmap)

    def test_cli_refresh_bindings_and_closeout_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_governed_repo(Path(tmp) / 'repo')
            code, out, err = _cli([
                'docs', 'refresh-bindings', '--root', str(root), '--dry-run',
            ])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)['changed'])

            code2, out2, err2 = _cli([
                'docs', 'closeout', '--root', str(root),
                '--changelog-entry', 'Dry run entry',
                '--changelog-section', 'Fixed',
                '--no-audit', '--dry-run',
            ])
            self.assertEqual(code2, 0, err2)
            payload = json.loads(out2)
            self.assertTrue(payload['dry_run'])
            self.assertEqual(payload['projection']['status'], 'dry_run_skipped')
            self.assertNotIn('Dry run entry', (root / 'CHANGELOG.md').read_text(encoding='utf-8'))

    def test_closeout_commit_and_push_advances_branch_and_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / 'remote.git'
            bare.mkdir()
            _git(bare, 'init', '--bare', '-q')
            root = _init_governed_repo(Path(tmp) / 'repo')
            branch = _git(root, 'symbolic-ref', '--short', 'HEAD')
            _git(root, 'remote', 'add', 'origin', str(bare))
            _git(root, 'push', '-q', '-u', 'origin', branch)
            old_head = _git(root, 'rev-parse', 'HEAD')
            (root / 'src' / 'core.py').write_text('VALUE = 42\n', encoding='utf-8')
            with unittest.mock.patch(
                'synodx.interfaces.governance.verification.run_repository_doc_audit',
                return_value={'aligned': True, 'architecture': {'aligned': True},
                              'code_doc_bindings': {'aligned': True},
                              'doc_hygiene': {'ok': True}, 'links': {'ok': True}},
            ):
                code, out, err = _cli([
                    'docs', 'closeout', '--root', str(root),
                    '--changelog-entry', 'Atomic commit and push on closeout.',
                    '--commit-message', 'feat(closeout): atomic commit on slice completion',
                    '--push',
                ])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertTrue(payload['git']['committed'])
            self.assertTrue(payload['git']['pushed'])
            new_head = _git(root, 'rev-parse', 'HEAD')
            self.assertNotEqual(new_head, old_head)
            self.assertEqual(_git(bare, 'rev-parse', branch), new_head)


if __name__ == '__main__':
    unittest.main()
