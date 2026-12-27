"""Claude Code / Codex 只读导入适配器测试：零正文、敏感排除、指针与错误诚实性。"""
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from synodx.claude_codex_import_adapter import (
    ClaudeCodeImportAdapter,
    CodexImportAdapter,
    is_sensitive_relative_path,
    register_builtin_import_adapters,
)

SECRET_BODY = 'TOP-SECRET-CONVERSATION-BODY'


def iso_days_ago(days):
    """生成 days 天前的 UTC ISO-8601 时间戳（Z 结尾）。"""
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.isoformat().replace('+00:00', 'Z')


def jsonl(*records):
    """把记录序列编码为 JSONL 文本。"""
    return ''.join(json.dumps(record) + '\n' for record in records)


class ImportAdapterTests(unittest.TestCase):
    """构造模拟宿主目录，验证安全排除、正文零泄露与指针诚实性。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / 'home'
        self.project = self.root / 'repo-one'
        self.claude = self.home / '.claude'
        self.codex = self.home / '.codex'
        self.sessions_dir = self.claude / 'projects' / 'encoded-repo-one'
        self.rollout_dir = self.codex / 'sessions' / '2026' / '12' / '13'
        for directory in (self.project, self.sessions_dir, self.rollout_dir):
            directory.mkdir(parents=True)
        self.make_claude_fixture()
        self.make_codex_fixture()

    def write(self, path, text):
        """写入文本并返回路径。"""
        path.write_text(text, encoding='utf-8')
        return path

    def make_claude_fixture(self):
        """构造 Claude 近/旧/缺失指针/损坏 JSONL 与顶层敏感文件。"""
        self.write(self.sessions_dir / 'recent.jsonl', jsonl(
            {'type': 'summary', 'sessionId': 'sid-recent', 'cwd': str(self.project),
             'timestamp': iso_days_ago(5), 'version': '2.1.296',
             'gitBranch': 'main', 'slug': 'demo',
             'message': {'role': 'user', 'content': SECRET_BODY}},
            {'type': 'assistant', 'message': {'content': SECRET_BODY}}))
        self.write(self.sessions_dir / 'old.jsonl', jsonl(
            {'sessionId': 'sid-old', 'cwd': str(self.project),
             'timestamp': iso_days_ago(40), 'version': '2.1.296'}))
        self.write(self.sessions_dir / 'missing.jsonl', jsonl(
            {'sessionId': 'sid-missing', 'cwd': str(self.root / 'ghost-repo'),
             'timestamp': iso_days_ago(1), 'version': '2.1.296'}))
        self.claude_future = iso_days_ago(-3)
        self.write(self.sessions_dir / 'future.jsonl', jsonl(
            {'sessionId': 'sid-future', 'cwd': str(self.project),
             'timestamp': self.claude_future, 'version': '2.1.296'}))
        self.write(self.sessions_dir / 'corrupt.jsonl', '{not valid json\n')
        self.write(self.claude / '.credentials.json', json.dumps({'token': SECRET_BODY}))
        self.write(self.claude / 'settings.json', json.dumps({'content': SECRET_BODY}))

    def make_codex_fixture(self):
        """构造 Codex 索引、session_meta 正文行与顶层敏感文件。"""
        self.codex_updated = iso_days_ago(2)
        self.write(self.codex / 'session_index.jsonl', jsonl(
            {'id': 'codex-recent', 'thread_name': 'demo',
             'updated_at': self.codex_updated},
            {'id': 'codex-index-only', 'thread_name': 'ghost', 'updated_at': iso_days_ago(1)}))
        self.write(self.rollout_dir / 'rollout-recent.jsonl', jsonl(
            {'type': 'session_meta',
             'payload': {'session_id': 'codex-recent', 'id': 'codex-recent',
                         'timestamp': iso_days_ago(3), 'cwd': str(self.project),
                         'cli_version': '0.177.3', 'git': {'branch': 'main'},
                         'instructions': SECRET_BODY}},
            {'type': 'response_item', 'payload': {'content': SECRET_BODY}}))
        self.write(self.codex / 'config.toml', 'model = "' + SECRET_BODY + '"\n')
        self.write(self.codex / 'state_5.sqlite', SECRET_BODY)
        self.write(self.codex / 'auth.json', json.dumps({'content': SECRET_BODY}))

    def guarded_scan(self, adapter):
        """扫描期间拦截 Path.open：敏感文件若被打开立即失败，返回结果与已打开路径。"""
        opened = []
        original = Path.open

        def guarded(path, *args, **kwargs):
            opened.append(path.as_posix())
            if is_sensitive_relative_path(path.name):
                raise AssertionError(f'sensitive file opened: {path}')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'open', guarded):
            result = adapter.scan(self.home)
        return result, opened

    def by_id(self, result):
        """按 session_id 索引会话指针。"""
        return {session['session_id']: session for session in result['sessions']}

    def excluded(self, result, status):
        """取指定状态的排除条目路径集合。"""
        return {entry['path'] for entry in result['excluded_entries']
                if entry['status'] == status}

    def test_claude_zero_body_leak_and_sensitive_exclusion(self):
        result, opened = self.guarded_scan(ClaudeCodeImportAdapter())
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(SECRET_BODY, serialized)
        self.assertNotIn('"content"', serialized)
        self.assertEqual(result['source_id'], 'claude-code')
        self.assertEqual(result['capability_state'], 'supported')
        self.assertEqual(result['format_fingerprint'], 'claude-jsonl-meta/1')
        self.assertIn('projects', result['allowlist_paths'])
        self.assertTrue({'.credentials.json', 'settings.json'}
                        <= self.excluded(result, 'excluded_sensitive'))
        self.assertFalse(any(is_sensitive_relative_path(Path(item).name) for item in opened))

    def test_claude_recency_and_missing_project_pointer(self):
        result, _ = self.guarded_scan(ClaudeCodeImportAdapter())
        sessions = self.by_id(result)
        self.assertTrue(sessions['sid-recent']['default_selected'])
        self.assertFalse(sessions['sid-old']['default_selected'])
        self.assertEqual(sessions['sid-recent']['resume_strategy'], 'native_argv')
        self.assertEqual(sessions['sid-recent']['resume_argv'],
                         ['claude', '-p', '--resume', 'sid-recent'])
        self.assertEqual(sessions['sid-recent']['pointer_status'], 'valid')
        self.assertEqual(sessions['sid-missing']['pointer_status'], 'pointer_missing')
        missing = [item for item in result['projects']
                   if item['project_root'] == str(self.root / 'ghost-repo')]
        self.assertEqual(missing[0]['pointer_status'], 'pointer_missing')

    def test_future_timestamp_session_not_default_selected(self):
        result, _ = self.guarded_scan(ClaudeCodeImportAdapter())
        future = self.by_id(result)['sid-future']
        self.assertFalse(future['default_selected'])
        self.assertEqual(future['updated_at'], self.claude_future)

    def test_session_pointer_exposes_worktree_root(self):
        result, _ = self.guarded_scan(ClaudeCodeImportAdapter())
        for session in result['sessions']:
            self.assertIn('worktree_root', session)
        self.assertIsNone(self.by_id(result)['sid-recent']['worktree_root'])

    def test_claude_corrupt_jsonl_reports_parse_error(self):
        result, _ = self.guarded_scan(ClaudeCodeImportAdapter())
        errors = {entry['path'] for entry in result['parse_errors']}
        self.assertIn('projects/encoded-repo-one/corrupt.jsonl', errors)
        self.assertNotIn('corrupt', self.by_id(result))

    def make_escape_link(self, link, target):
        """创建越界链接；Windows 无符号链接权限时退回目录联接，返回是否成功。"""
        try:
            os.symlink(target, link, target_is_directory=True)
            return True
        except (OSError, NotImplementedError):
            pass
        if os.name == 'nt':
            done = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                                  capture_output=True, text=True, errors='replace')
            return done.returncode == 0
        return False

    def test_claude_symlink_escape_excluded(self):
        outside = self.root / 'outside'
        outside.mkdir()
        self.write(outside / 'leaked.jsonl', jsonl(
            {'sessionId': 'sid-escaped', 'cwd': str(self.project)}))
        link = self.sessions_dir / 'escape-link'
        if not self.make_escape_link(link, outside):
            self.skipTest('symlink/junction creation unavailable on this host')
        result, opened = self.guarded_scan(ClaudeCodeImportAdapter())
        escaped = self.excluded(result, 'excluded_symlink_escape')
        self.assertIn('projects/encoded-repo-one/escape-link', escaped)
        self.assertNotIn('sid-escaped', self.by_id(result))
        self.assertFalse(any(item.endswith('leaked.jsonl') for item in opened))

    def test_codex_meta_allowlist_and_exclusions(self):
        result, opened = self.guarded_scan(CodexImportAdapter())
        sessions = self.by_id(result)
        session = sessions['codex-recent']
        self.assertEqual(session['resume_argv'], ['codex', 'exec', 'resume', 'codex-recent'])
        self.assertEqual(session['pointer_status'], 'valid')
        self.assertTrue(session['default_selected'])
        self.assertEqual(session['updated_at'], self.codex_updated)
        self.assertEqual(result['format_fingerprint'], 'codex-session-meta/1')
        self.assertEqual(result['cli_version'], '0.177.3')
        self.assertIn('session_index.jsonl', result['allowlist_paths'])
        self.assertTrue({'config.toml', 'state_5.sqlite', 'auth.json'}
                        <= self.excluded(result, 'excluded_sensitive'))
        self.assertNotIn(SECRET_BODY, json.dumps(result, ensure_ascii=False))
        self.assertFalse(any(is_sensitive_relative_path(Path(item).name) for item in opened))

    def test_index_only_session_is_pointer_missing(self):
        result, _ = self.guarded_scan(CodexImportAdapter())
        session = self.by_id(result)['codex-index-only']
        self.assertEqual(session['pointer_status'], 'pointer_missing')
        self.assertIsNone(session['transcript_path'])

    def test_codex_corrupt_index_line_reported_with_path(self):
        self.write(self.codex / 'session_index.jsonl',
                   '{not valid json\n' + jsonl(
                       {'id': 'codex-index-only', 'updated_at': iso_days_ago(1)}))
        result, _ = self.guarded_scan(CodexImportAdapter())
        self.assertTrue(all(isinstance(entry, dict) and {'path', 'error'} <= set(entry)
                            for entry in result['parse_errors']))
        self.assertIn({'path': 'session_index.jsonl', 'error': 'invalid_jsonl_line'},
                      result['parse_errors'])
        self.assertEqual(self.by_id(result)['codex-index-only']['pointer_status'],
                         'pointer_missing')

    def test_not_detected_when_source_dirs_absent(self):
        empty = self.root / 'empty-home'
        empty.mkdir()
        for adapter in (ClaudeCodeImportAdapter(), CodexImportAdapter()):
            result = adapter.scan(empty)
            self.assertEqual(result['capability_state'], 'not_detected')
            self.assertEqual(result['sessions'], [])
            self.assertEqual(result['projects'], [])

    def test_register_builtin_adapters(self):
        registry = {}
        register_builtin_import_adapters(
            lambda source_id, adapter: registry.setdefault(source_id, adapter))
        self.assertEqual(set(registry), {'claude-code', 'codex'})
        self.assertIsInstance(registry['claude-code'], ClaudeCodeImportAdapter)
        self.assertIsInstance(registry['codex'], CodexImportAdapter)

    def test_allowlist_spec_resolves_before_scan_snapshot_targets(self):
        claude_root, claude_paths = ClaudeCodeImportAdapter().allowlist_spec(self.home)
        codex_root, codex_paths = CodexImportAdapter().allowlist_spec(self.home)
        self.assertEqual(claude_root, self.home / '.claude')
        self.assertEqual(claude_paths, ('projects',))
        self.assertEqual(codex_root, self.home / '.codex')
        self.assertEqual(codex_paths, ('session_index.jsonl', 'sessions'))


if __name__ == '__main__':
    unittest.main()
