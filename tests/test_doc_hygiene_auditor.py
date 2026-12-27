"""Self-hosting tests for doc hygiene/freshness auditing and auto-discovery."""
import contextlib
import hashlib
import io
import json
import ntpath
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli
from synodx.interfaces.cli.cli_docs_commands import KNOWN_CLI_SUBCOMMANDS
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.doc_hygiene_auditor import _clean_rel_path, _has_outer_pipes, _table_cells, audit_doc_hygiene_and_freshness, is_doc_governance_plugin_enabled, validate_doc_governance_policy
from synodx.interfaces.governance.doc_truth_auditor import _split_table_cells as truth_split_table_cells, compute_code_binding_digest
from synodx.interfaces.governance.verification import doc_governance_checks


class DocHygieneAuditorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def write_json(self, rel, value):
        return self.write(rel, json.dumps(value, ensure_ascii=False))

    def base_policy(self):
        return {'schema': 'doc-governance-policy/1', 'package_dir': 'synodx'}

    def audit_rc(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.main(['docs', 'audit', '--root', str(self.root)])

    def write_roadmap(self):
        self.write('docs/roadmap.md',
                   '| roadmap_item_id | work_ref | coverage | depends_on | requirement |\n'
                   '| --- | --- | --- | --- | --- |\n'
                   '| item-a | work-cap-a | bounded_component | | Example |\n')

    def baseline_repo(self):
        self.write('synodx/__init__.py', '')
        self.write('AGENTS.md', '# 单一事实来源SSOT\n')
        self.write('README.md', ' '.join(f'`{name}`' for name in KNOWN_CLI_SUBCOMMANDS))
        self.write('docs/design.md', '\n'.join('# ' + title for title in (
            '41 角色完全可配置', '53 内核架构六层模块边界', '73 资源与预算',
            '85 工作流推荐协同设计与多方评审', '71 一个项目一个触发权威',
            '78 暂停继续与断续开发', '74 评审和接收', '77 角色握手与交接',
            '72 进程会话和证据分开', '76 状态监控',
            '761 关键受治文档全生命周期管理合同')) + '\n')
        self.write('docs/runtime-adapters.md', '# 根据配置清单与能力推荐\n')
        self.write('docs/diagrams/01.svg', '<svg xmlns="http://www.w3.org/2000/svg"/>')
        self.write('docs/diagrams/06.svg', '<svg xmlns="http://www.w3.org/2000/svg"/>')
        self.write_roadmap()

    def governance_policy(self):
        return {
            'schema': 'doc-governance-policy/1',
            'package_dir': 'synodx',
            'bindings_path': 'coordination/code-bindings.json',
            'forbidden_terms_by_path': {'README.md': ['unrelated-external-system']},
            'stale_phrases_by_path': {'docs/diagrams/06.svg': ['merged_to_main: false']},
        }

    def write_bindings(self):
        doc_sha = hashlib.sha256(
            (self.root / 'docs/design.md').read_bytes()).hexdigest()
        manifest = {
            'schema': 'governed-doc-code-bindings/1',
            'documents': [{
                'doc_slot': 'design',
                'path': 'docs/design.md',
                'owner_role': 'owner',
                'doc_sha256': doc_sha,
                'required_headings': [],
                'bound_code_paths': ['synodx/__init__.py'],
                'bound_code_digest': compute_code_binding_digest(
                    self.root, ['synodx/__init__.py']),
            }],
        }
        self.write_json('coordination/code-bindings.json', manifest)

    def test_detects_unrelated_scope_terms_stale_claims_missing_tokens_and_frontmatter_drift(self):
        self.write('README.md', '# Readme\nunrelated-external-system sync\n')
        self.write('docs/diagrams/06.svg', '<svg/>\nmerged_to_main: false\n')
        self.write('docs/diagrams/01.svg', '<svg/>\n')
        self.write('docs/design.md', '---\nstatus: draft\n---\n# Design\n')
        policy = self.base_policy()
        policy['forbidden_terms_by_path'] = {'README.md': ['unrelated-external-system']}
        policy['stale_phrases_by_path'] = {'docs/diagrams/06.svg': ['merged_to_main: false']}
        policy['required_tokens_by_path'] = {'docs/diagrams/01.svg': ['pool-gate']}
        policy['frontmatter_requirements'] = {'docs/design.md': {'status': 'active'}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertFalse(result['ok'])
        codes = {item['code'] for item in result['violations']}
        self.assertEqual(codes, {
            'unrelated_scope_term_detected', 'stale_status_claim_detected',
            'missing_required_doc_token', 'frontmatter_drift_detected',
        })
        forbidden = next(v for v in result['violations']
                         if v['code'] == 'unrelated_scope_term_detected')
        self.assertEqual(forbidden['path'], 'README.md')
        drift = next(v for v in result['violations']
                     if v['code'] == 'frontmatter_drift_detected')
        self.assertEqual((drift['key'], drift['expected'], drift['actual']),
                         ('status', 'active', 'draft'))
        self.write('README.md', '# Readme\n')
        self.write('docs/diagrams/06.svg', '<svg/>\n')
        self.write('docs/diagrams/01.svg', '<svg/>\npool-gate\n')
        self.write('docs/design.md', '---\nstatus: active\n---\n# Design\n')
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertTrue(result['ok'], result['violations'])

    def test_detects_live_module_and_cli_count_drift_when_codebase_grows(self):
        self.write('synodx/mod_a.py', '')
        self.write('synodx/mod_b.py', '')
        self.write('docs/design.md', '# Design\n2 modules\n')
        self.write('docs/diagrams/06.svg', '<svg/>\n14 CLI commands\n')
        policy = self.base_policy()
        policy['live_metric_assertions'] = [
            {'metric': 'python_module_count', 'paths': ['docs/design.md'],
             'pattern': r'(\d+) modules'},
            {'metric': 'cli_subcommand_count', 'paths': ['docs/diagrams/06.svg'],
             'pattern': r'(\d+) CLI commands'},
        ]
        cli_names = [f'cmd-{index}' for index in range(14)]
        result = audit_doc_hygiene_and_freshness(
            self.root, policy, known_cli_subcommands=cli_names)
        self.assertTrue(result['ok'], result['violations'])
        self.write('synodx/new_feature.py', '')
        result = audit_doc_hygiene_and_freshness(
            self.root, policy, known_cli_subcommands=cli_names)
        self.assertFalse(result['ok'])
        drifts = [v for v in result['violations']
                  if v['code'] == 'live_metric_drift_detected']
        self.assertEqual(len(drifts), 1)
        self.assertEqual((drifts[0]['metric'], drifts[0]['claimed'],
                          drifts[0]['actual']), ('python_module_count', 2, 3))

    def test_missing_live_metric_claim_and_missing_governed_doc(self):
        self.write('docs/design.md', '# Design\nModule count: 2\n')
        policy = self.base_policy()
        policy['live_metric_assertions'] = [
            {'metric': 'python_module_count', 'paths': ['docs/design.md'],
             'pattern': r'(\d+) modules', 'require_match': True},
        ]
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertIs(result['ok'], False)
        self.assertIn(
            {'code': 'missing_live_metric_claim', 'path': 'docs/design.md',
             'metric': 'python_module_count'}, result['violations'])

        policy['live_metric_assertions'][0]['paths'] = ['docs/missing.md']
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertIs(result['ok'], False)
        self.assertIn(
            {'code': 'missing_governed_doc', 'path': 'docs/missing.md'},
            result['violations'])

    def test_verify_and_docs_audit_auto_discover_repo_policy_and_bindings(self):
        self.baseline_repo()
        self.write_json('coordination/doc-governance-policy.json',
                        self.governance_policy())
        self.write_bindings()
        self.assertEqual(self.audit_rc(), 0)
        self.assertEqual(doc_governance_checks(self.root), [])
        self.write('synodx/__init__.py', '# changed\n')
        self.assertEqual(self.audit_rc(), 1)
        failures = doc_governance_checks(self.root)
        self.assertTrue(any('stale_doc_for_code_change' in item
                            for item in failures), failures)
        self.write_bindings()
        self.write('README.md', ' '.join(f'`{name}`' for name in KNOWN_CLI_SUBCOMMANDS)
                   + '\nunrelated-external-system\n')
        self.assertEqual(self.audit_rc(), 1)
        failures = doc_governance_checks(self.root)
        self.assertTrue(any('unrelated_scope_term_detected' in item
                            for item in failures), failures)
        self.write('README.md', ' '.join(f'`{name}`' for name in KNOWN_CLI_SUBCOMMANDS))
        self.write_bindings()
        self.assertEqual(self.audit_rc(), 0)
        self.assertEqual(doc_governance_checks(self.root), [])

    def test_rejects_invalid_policy_schema_and_path_traversal(self):
        invalid = [
            {'schema': 'other/1', 'package_dir': 'synodx'},
            {'schema': 'doc-governance-policy/1', 'package_dir': 'synodx',
             'unknown_key': True},
            {'schema': 'doc-governance-policy/1',
             'forbidden_terms_by_path': {'../outside.md': ['term']}},
            {'schema': 'doc-governance-policy/1', 'package_dir': '../escape'},
            {'schema': 'doc-governance-policy/1',
             'live_metric_assertions': [
                 {'metric': 'python_module_count', 'paths': ['docs/design.md'],
                  'pattern': r'(\d+)(\d+)'}]},
            {'schema': 'doc-governance-policy/1',
             'live_metric_assertions': [
                 {'metric': 'unknown_metric', 'paths': ['docs/design.md'],
                  'pattern': r'(\d+)'}]},
        ]
        for policy in invalid:
            with self.assertRaises(DocGovernanceError):
                validate_doc_governance_policy(policy)

    def test_clean_rel_path_rejects_unsafe_paths_in_strict_maps(self):
        invalid = [
            '/docs/foo.md', r'\docs\foo.md', 'docs/foo\x00.md',
            str(self.root / 'docs' / 'foo.md'), '../outside.md',
            'docs/../foo.md', 'C:/docs/foo.md', r'c:\docs\foo.md',
            '', '   ',
        ]
        for bad in invalid:
            with self.subTest(path=bad):
                with self.assertRaises(DocGovernanceError) as ctx:
                    _clean_rel_path(bad)
                self.assertEqual(ctx.exception.code, 'invalid_doc_governance_policy')
                for key, limits in (
                    ('doc_size_limits_by_path', {'max_bytes': 10}),
                    ('changelog_requirements_by_path', {'require_unreleased': True}),
                ):
                    policy = self.base_policy()
                    policy[key] = {bad: limits}
                    with self.assertRaises(DocGovernanceError) as ctx:
                        validate_doc_governance_policy(policy)
                    self.assertEqual(ctx.exception.code, 'invalid_doc_governance_policy')

    def test_symbolic_link_escape_is_rejected_without_reading_target(self):
        self.write('docs/secret.md', 'TOP-SECRET-CONTENT\n')
        real_resolve = Path.resolve
        outside = real_resolve(self.root.parent / 'outside-secret.md', strict=False)

        def fake_resolve(path_self, strict=False):
            if path_self.as_posix().endswith('/docs/secret.md'):
                return outside
            return real_resolve(path_self, strict=strict)

        real_read_text = Path.read_text

        def guard_read(path_self, *args, **kwargs):
            if path_self.as_posix().endswith('/docs/secret.md'):
                raise AssertionError('escaped governed doc must not be read')
            return real_read_text(path_self, *args, **kwargs)

        for key, limits in (
            ('doc_size_limits_by_path', {'max_bytes': 1000}),
            ('changelog_requirements_by_path', {'require_unreleased': True}),
        ):
            with self.subTest(map_key=key):
                policy = self.base_policy()
                policy[key] = {'docs/secret.md': limits}
                policy['forbidden_terms_by_path'] = {
                    'docs/secret.md': ['TOP-SECRET-CONTENT']}
                with mock.patch.object(Path, 'resolve', fake_resolve), \
                        mock.patch.object(Path, 'read_text', guard_read):
                    result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertFalse(result['ok'])
                self.assertEqual(result['violations'], [{
                    'code': 'doc_path_escapes_repo_root',
                    'path': 'docs/secret.md'}])

    def test_doc_size_limits_invalid_config_rejected(self):
        bad_limits = [
            {},
            {'unknown': 1},
            {'max_bytes': True},
            {'max_bytes': 0},
            {'max_bytes': -1},
            {'max_bytes': 1.5},
            {'max_bytes': '10'},
            {'max_line_chars': False},
            {'max_table_cell_chars': 0},
        ]
        for limits in bad_limits:
            with self.subTest(limits=limits):
                policy = self.base_policy()
                policy['doc_size_limits_by_path'] = {'docs/a.md': limits}
                with self.assertRaises(DocGovernanceError) as ctx:
                    validate_doc_governance_policy(policy)
                self.assertEqual(ctx.exception.code, 'invalid_doc_governance_policy')

    def test_doc_size_max_bytes_counts_lf_normalized_utf8_bytes(self):
        text = 'héllo\nworld\n'
        expected_bytes = len(text.encode('utf-8'))
        for label, payload in (('lf', text), ('crlf', text.replace('\n', '\r\n'))):
            with self.subTest(line_endings=label):
                path = self.root / 'docs' / 'size.md'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload.encode('utf-8'))
                policy = self.base_policy()
                policy['doc_size_limits_by_path'] = {
                    'docs/size.md': {'max_bytes': expected_bytes}}
                self.assertTrue(
                    audit_doc_hygiene_and_freshness(self.root, policy)['ok'])
                policy['doc_size_limits_by_path']['docs/size.md']['max_bytes'] = (
                    expected_bytes - 1)
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertEqual(result['violations'], [{
                    'code': 'doc_max_bytes_exceeded', 'path': 'docs/size.md',
                    'actual': expected_bytes, 'limit': expected_bytes - 1}])

    def test_doc_size_max_line_chars_reports_one_based_line(self):
        long_line = 'x' * 12
        self.write('docs/lines.md', f'ok\nexactly10!\n{long_line}\nok\n')
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/lines.md': {'max_line_chars': 10}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'doc_max_line_chars_exceeded', 'path': 'docs/lines.md',
            'line': 3, 'actual': 12, 'limit': 10}])

    def test_table_cell_limit_columns_alignment_and_outer_pipes(self):
        text = (
            '| Name | Value |\n'
            '| :--------- | :---------: |\n'
            '| a | xxxxxxxxxx |\n'
            '\n'
            'Name | Value\n'
            '--------- | ---------\n'
            'ok | yyyyyyy\n'
        )
        self.write('docs/table.md', text)
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/table.md': {'max_table_cell_chars': 5}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [
            {'code': 'doc_max_table_cell_chars_exceeded', 'path': 'docs/table.md',
             'line': 3, 'column': 2, 'actual': 10, 'limit': 5},
            {'code': 'doc_max_table_cell_chars_exceeded', 'path': 'docs/table.md',
             'line': 7, 'column': 2, 'actual': 7, 'limit': 5},
        ])

    def test_single_column_gfm_table_reports_long_data_cell(self):
        long_cell = 'x' * 201
        text = (
            '| Col |\n'
            '|---|\n'
            f'| {long_cell} |\n'
        )
        self.write('docs/single.md', text)
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/single.md': {'max_table_cell_chars': 200}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'doc_max_table_cell_chars_exceeded',
            'path': 'docs/single.md',
            'line': 3, 'column': 1, 'actual': 201, 'limit': 200,
        }])

    def test_single_column_gfm_table_stops_at_rows_without_outer_pipes(self):
        long_cell = 'x' * 201
        long_tail = 'y' * 201
        cases = [
            ('missing_leading_pipe',
             '| Col |\n|---|\n' + f'{long_cell} |\n| {long_tail} |\n'),
            ('escaped_trailing_pipe',
             '| Col |\n|---|\n' + f'| {long_cell} \\|\n| {long_tail} |\n'),
        ]
        for name, text in cases:
            with self.subTest(case=name):
                self.write('docs/single.md', text)
                policy = self.base_policy()
                policy['doc_size_limits_by_path'] = {
                    'docs/single.md': {'max_table_cell_chars': 200}}
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertTrue(result['ok'], result['violations'])
                self.assertEqual(
                    [v for v in result['violations']
                     if v['code'] == 'doc_max_table_cell_chars_exceeded'],
                    [], result['violations'])

    def test_single_column_gfm_table_within_limit_is_ok(self):
        text = (
            '| Col |\n'
            '|---|\n'
            '| short |\n'
        )
        self.write('docs/single.md', text)
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/single.md': {'max_table_cell_chars': 200}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertTrue(result['ok'], result['violations'])

    def test_single_pipe_lines_without_outer_pipes_not_recognized(self):
        long_cell = 'y' * 201
        data_row = f'| {long_cell} |\n'
        cases = [
            ('header_missing_leading_pipe',
             'foo |\n|---|\n' + data_row),
            ('header_missing_trailing_pipe',
             '| foo\n|---|\n' + data_row),
            ('header_trailing_pipe_escaped',
             r'| col \|' + '\n|---|\n' + data_row),
            ('separator_missing_leading_pipe',
             '| Col |\n--- |\n' + data_row),
        ]
        for name, text in cases:
            with self.subTest(case=name):
                self.write('docs/single.md', text)
                policy = self.base_policy()
                policy['doc_size_limits_by_path'] = {
                    'docs/single.md': {'max_table_cell_chars': 200}}
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertTrue(result['ok'], result['violations'])
                self.assertEqual(
                    [v for v in result['violations']
                     if v['code'] == 'doc_max_table_cell_chars_exceeded'],
                    [], result['violations'])

    def test_has_outer_pipes_matches_unescaped_trailing_pipe_rule(self):
        self.assertTrue(_has_outer_pipes('| Col |'))
        self.assertTrue(_has_outer_pipes('  |---|  '))
        self.assertTrue(_has_outer_pipes(r'| p \\|'))
        self.assertFalse(_has_outer_pipes('foo |'))
        self.assertFalse(_has_outer_pipes('| foo'))
        self.assertFalse(_has_outer_pipes(r'| col \|'))
        self.assertFalse(_has_outer_pipes('--- |'))
        self.assertFalse(_has_outer_pipes('|'))
        self.assertFalse(_has_outer_pipes(''))

    def test_table_cell_limit_escapes_and_inline_code_pipes(self):
        cases = [
            ('escaped_pipe', r'| a \| b | ok |' + '\n', 4,
             {'line': 3, 'column': 1, 'actual': 6}),
            ('inline_code_pipe', '| `a|b` | ok |\n', 4,
             {'line': 3, 'column': 1, 'actual': 5}),
            ('even_backslashes_split', r'| p \\| q |' + '\n', 2,
             {'line': 3, 'column': 1, 'actual': 4}),
        ]
        for name, row, limit, expected in cases:
            with self.subTest(case=name):
                self.write('docs/table.md', 'H1 | H2\n---|---\n' + row)
                policy = self.base_policy()
                policy['doc_size_limits_by_path'] = {
                    'docs/table.md': {'max_table_cell_chars': limit}}
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertEqual(result['violations'], [dict(
                    code='doc_max_table_cell_chars_exceeded', path='docs/table.md',
                    limit=limit, **expected)])

    def test_table_cell_limit_commonmark_fences_and_real_line_numbers(self):
        long_in_fence = 'TOO-LONG-IN-FENCE'
        long_real = 'TOO-LONG-REAL'
        long_tilde = 'TOO-LONG-TILDE'
        long_after = 'TOO-LONG-AFTER-TILDE'
        long_unclosed = 'TOO-LONG-UNCLOSED'
        text = (
            '````\n'
            '| H | V |\n'
            '|---|---|\n'
            f'| a | {long_in_fence} |\n'
            '```\n'
            '| b | STILL-INSIDE |\n'
            '````\n'
            '| H | V |\n'
            '|---|---|\n'
            f'| a | {long_real} |\n'
            '~~~\n'
            '| H | V |\n'
            '|---|---|\n'
            f'| c | {long_tilde} |\n'
            '~~~\n'
            '| H | V |\n'
            '|---|---|\n'
            f'| d | {long_after} |\n'
            '```\n'
            '| H | V |\n'
            '|---|---|\n'
            f'| e | {long_unclosed} |\n'
        )
        self.write('docs/fences.md', text)
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/fences.md': {'max_table_cell_chars': 5}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(
            [(v['line'], v['column'], v['actual']) for v in result['violations']],
            [(10, 2, len(long_real)), (18, 2, len(long_after))])

    def test_table_cell_limit_separates_tables_across_fences(self):
        text = (
            '| H1 | H2 |\n'
            '| --- | --- |\n'
            '| a | b |\n'
            '```\n'
            '| inside | fence |\n'
            '```\n'
            '| H1 | H2 |\n'
            '| :--------- | :--------- |\n'
            '| c | d |\n'
        )
        self.write('docs/table.md', text)
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/table.md': {'max_table_cell_chars': 5}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertTrue(result['ok'], result['violations'])
        self.assertEqual(result['violations'], [])

    def test_table_cell_limit_atx_heading_terminates_table_scan(self):
        text = (
            'a|b\n'
            '---|---\n'
            'x|y\n'
            '## Support `md|json` format\n'
            '| H1 | H2 |\n'
            '| --- | --- |\n'
            '| c | TOO-LONG-DATA |\n'
        )
        self.write('docs/table.md', text)
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/table.md': {'max_table_cell_chars': 5}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'doc_max_table_cell_chars_exceeded', 'path': 'docs/table.md',
            'line': 7, 'column': 2, 'actual': len('TOO-LONG-DATA'),
            'limit': 5,
        }])

    def test_table_cell_limit_table_after_heading_with_inline_code_pipe(self):
        text = (
            '## Support `md|json` format\n'
            '| H1 | H2 |\n'
            '| --- | --- |\n'
            '| a | TOO-LONG-DATA |\n'
        )
        self.write('docs/table.md', text)
        policy = self.base_policy()
        policy['doc_size_limits_by_path'] = {
            'docs/table.md': {'max_table_cell_chars': 5}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'doc_max_table_cell_chars_exceeded', 'path': 'docs/table.md',
            'line': 4, 'column': 2, 'actual': len('TOO-LONG-DATA'),
            'limit': 5,
        }])

    def test_escaped_backtick_row_matches_truth_cell_parser(self):
        cases = [
            (r'| R1 | w1 | full_item | - | literal \` | \`note\` |',
             ['R1', 'w1', 'full_item', '-', r'literal \`', r'\`note\`']),
            (r'| R1 | w1 | full_item | - | literal \` | `note` |',
             ['R1', 'w1', 'full_item', '-', r'literal \`', '`note`']),
            (r'| R1 | w1 | full_item | - | literal \` and \\`a|b\` |',
             ['R1', 'w1', 'full_item', '-',
              r'literal \` and \\`a|b\`']),
            (r'| p \\| q |', ['p \\\\', 'q']),
            (r'| p \| q |', [r'p \| q']),
        ]
        for row, expected in cases:
            with self.subTest(row=row):
                self.assertEqual(_table_cells(row), expected)
                self.assertEqual(truth_split_table_cells(row), expected)

    def test_doc_size_missing_governed_doc(self):
        for key, limits in (
            ('doc_size_limits_by_path', {'max_bytes': 10}),
            ('changelog_requirements_by_path', {'require_unreleased': True}),
        ):
            with self.subTest(map_key=key):
                policy = self.base_policy()
                policy[key] = {'docs/missing.md': limits}
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertFalse(result['ok'])
                self.assertIn(
                    {'code': 'missing_governed_doc', 'path': 'docs/missing.md'},
                    result['violations'])

    def test_changelog_requirements_invalid_config_rejected(self):
        bad_requirements = [
            {},
            {'unknown_key': True},
            {'require_unreleased': 'yes'},
            {'require_unreleased': 1},
            {'require_dated_section': None},
            {'require_reverse_chronological': 0},
            {'allowed_change_types': []},
            {'allowed_change_types': 'Added'},
            {'allowed_change_types': ['']},
        ]
        for requirements in bad_requirements:
            with self.subTest(requirements=requirements):
                policy = self.base_policy()
                policy['changelog_requirements_by_path'] = {
                    'CHANGELOG.md': requirements}
                with self.assertRaises(DocGovernanceError) as ctx:
                    validate_doc_governance_policy(policy)
                self.assertEqual(ctx.exception.code, 'invalid_doc_governance_policy')

    def test_changelog_keep_a_changelog_compliant_returns_ok(self):
        text = (
            '# Changelog\n\n'
            '## [Unreleased]\n\n'
            '### Added\n- new\n\n'
            '#### Details\n- subheading ignored\n\n'
            ' ### Changed\n'
            '  ### Deprecated\n'
            '### Removed\n'
            '### Fixed\n'
            '   ### Security\n\n'
            '```markdown\n'
            '## [Bad Date]\n'
            '### NotAllowed\n'
            '```\n\n'
            '## [1.1.0] - 2026-12-20\n'
            '### Added ###\n- release\n'
            '   ### Fixed\n- indented three spaces\n\n'
            '## [1.0.1] - 2026-12-20\n'
            '### Security\n- same day\n\n'
            '## [1.0.0] - 2026-12-19 [YANKED]\n'
            '### Removed\n- yanked\n'
        )
        self.write('CHANGELOG.md', text)
        policy = self.base_policy()
        policy['changelog_requirements_by_path'] = {'CHANGELOG.md': {
            'require_unreleased': True,
            'require_dated_section': True,
            'require_reverse_chronological': True,
            'allowed_change_types': [
                'Added', 'Changed', 'Deprecated', 'Removed', 'Fixed', 'Security'],
        }}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertTrue(result['ok'], result['violations'])

    def test_changelog_required_section_codes(self):
        cases = [
            ('missing_unreleased',
             '# Changelog\n## [1.0.0] - 2026-12-20\n### Added\n',
             {'require_unreleased': True}, 'changelog_missing_unreleased'),
            ('duplicate_unreleased',
             '## [Unreleased]\n### Added\n## [Unreleased]\n### Added\n',
             {'require_unreleased': True}, 'changelog_duplicate_unreleased'),
            ('unreleased_not_first',
             '## [1.0.0] - 2026-12-20\n### Added\n## [Unreleased]\n### Added\n',
             {'require_unreleased': True}, 'changelog_unreleased_not_first'),
            ('missing_dated',
             '# Changelog\n## [Unreleased]\n### Added\n',
             {'require_unreleased': True, 'require_dated_section': True},
             'changelog_missing_dated_section'),
        ]
        for name, text, requirements, code in cases:
            with self.subTest(case=name):
                self.write('CHANGELOG.md', text)
                policy = self.base_policy()
                policy['changelog_requirements_by_path'] = {
                    'CHANGELOG.md': requirements}
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                codes = [v['code'] for v in result['violations']]
                self.assertEqual(codes, [code], result['violations'])

    def test_changelog_invalid_dates_close_section(self):
        texts = [
            f'## [Unreleased]\n### Added\n## [0.1.0] - {value}\n### Custom\n'
            for value in ('20261220', '2026-W51-7', '2026-02-30')
        ]
        texts.append('## [Unreleased]\n### Added\n## [0.1.0]\n### Custom\n')
        for text in texts:
            with self.subTest(heading=text.splitlines()[2]):
                self.write('CHANGELOG.md', text)
                policy = self.base_policy()
                policy['changelog_requirements_by_path'] = {'CHANGELOG.md': {
                    'require_unreleased': True,
                    'allowed_change_types': ['Added'],
                }}
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                codes = [v['code'] for v in result['violations']]
                self.assertEqual(codes, ['changelog_invalid_date'],
                                 result['violations'])

    def test_changelog_reverse_chronological_violation(self):
        text = (
            '# Changelog\n'
            '## [Unreleased]\n### Added\n'
            '## [1.0.0] - 2026-12-19\n### Added\n'
            '## [1.1.0] - 2026-12-20\n### Added\n'
            '## [1.0.5] - 2026-12-20\n### Added\n'
        )
        self.write('CHANGELOG.md', text)
        policy = self.base_policy()
        policy['changelog_requirements_by_path'] = {'CHANGELOG.md': {
            'require_unreleased': True,
            'require_dated_section': True,
            'require_reverse_chronological': True,
            'allowed_change_types': ['Added'],
        }}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'changelog_date_order_violation', 'path': 'CHANGELOG.md',
            'line': 6, 'date': '2026-12-20', 'previous_date': '2026-12-19'}])

    def test_changelog_invalid_change_type_and_non_release_heading(self):
        text = (
            '# Changelog\n'
            '## [Unreleased]\n'
            '### Added\n- ok\n'
            '### Added#\n- bad\n'
            '## Notes\n'
            '### Custom\n- ignored\n'
        )
        self.write('CHANGELOG.md', text)
        policy = self.base_policy()
        policy['changelog_requirements_by_path'] = {
            'CHANGELOG.md': {'allowed_change_types': ['Added']}}
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'changelog_invalid_change_type', 'path': 'CHANGELOG.md',
            'line': 5, 'heading': 'Added#'}])

    def test_doc_size_limits_by_glob_enforces_all_limits_and_records_checked_paths(self):
        self.write(
            'docs/design/console/trace.md',
            '# Trace\n'
            + ('x' * 40) + '\n'
            + '| Col | Value |\n| --- | --- |\n| a | TOO-LONG-CELL-VALUE |\n',
        )
        policy = self.base_policy()
        policy['doc_size_limits_by_glob'] = {
            'docs/design/**/*.md': {
                'max_bytes': 20,
                'max_line_chars': 30,
                'max_table_cell_chars': 8,
            },
        }
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertFalse(result['ok'])
        self.assertIn('docs/design/console/trace.md', result['checked_paths'])
        codes = {v['code'] for v in result['violations']}
        self.assertEqual(codes, {
            'doc_max_bytes_exceeded',
            'doc_max_line_chars_exceeded',
            'doc_max_table_cell_chars_exceeded',
        })

    def test_exact_path_overrides_glob_per_field_and_policy_validation_rules(self):
        payload = ('a' * 100 + '\n') * 200  # ~20.2 KB, 100 chars per line
        self.write('docs/design/legacy.md', payload)
        for variant in ('./docs/design/legacy.md', 'docs//design/./legacy.md'):
            with self.subTest(exact_key=variant):
                policy = self.base_policy()
                policy['doc_size_limits_by_glob'] = {
                    'docs/design/**/*.md': {
                        'max_bytes': 1024,
                        'max_line_chars': 80,
                    },
                }
                policy['doc_size_limits_by_path'] = {
                    variant: {'max_bytes': 24576},
                }
                norm1 = validate_doc_governance_policy(policy)
                self.assertEqual(norm1, validate_doc_governance_policy(norm1))
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                codes = {v['code'] for v in result['violations']}
                self.assertEqual(codes, {'doc_max_line_chars_exceeded'})

        collision = self.base_policy()
        collision['doc_size_limits_by_path'] = {
            './docs/a.md': {'max_bytes': 100},
            'docs/a.md': {'max_bytes': 200},
        }
        with self.assertRaises(DocGovernanceError) as ctx:
            validate_doc_governance_policy(collision)
        self.assertEqual(ctx.exception.code, 'invalid_doc_governance_policy')

        bad_depth = self.base_policy()
        bad_depth['design_index_reachability'] = {
            'root_index': 'docs/design.md',
            'managed_dir': 'docs/design',
            'max_depth': True,
        }
        with self.assertRaises(DocGovernanceError) as ctx:
            validate_doc_governance_policy(bad_depth)
        self.assertEqual(ctx.exception.code, 'invalid_doc_governance_policy')

    def test_windows_case_variant_globs_merge_by_cmp_key_and_exact_path_overrides(self):
        self.write('docs/roadmap.md', 'x' * 99 + '\n')
        policy = self.base_policy()
        policy['doc_size_limits_by_glob'] = {
            'DOCS/road*.md': {'max_bytes': 10},
            'docs/road*.md': {'max_line_chars': 9000},
        }
        policy['doc_size_limits_by_path'] = {
            'docs/roadmap.md': {'max_bytes': 16384}}
        with mock.patch('synodx.interfaces.governance.doc_hygiene_auditor.os.path.normcase',
                        ntpath.normcase):
            result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertTrue(result['ok'], result['violations'])
        self.assertIn('docs/roadmap.md', result['checked_paths'])
        self.write('docs/roadmap.md', 'y' * 9001 + '\n')
        with mock.patch('synodx.interfaces.governance.doc_hygiene_auditor.os.path.normcase',
                        ntpath.normcase):
            result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'doc_max_line_chars_exceeded', 'path': 'docs/roadmap.md',
            'line': 1, 'actual': 9001, 'limit': 9000}])

    def scandir_deny(self, *denied_suffixes):
        real_scandir = os.scandir

        def fake_scandir(path):
            if Path(path).as_posix().endswith(denied_suffixes):
                raise PermissionError('denied')
            return real_scandir(path)

        return mock.patch(
            'synodx.interfaces.governance.doc_hygiene_auditor.os.scandir',
            side_effect=fake_scandir)

    def test_doc_size_glob_scan_failure_is_reported_and_never_silently_ok(self):
        self.write('docs/roadmap.md', 'ok\n')
        self.write('docs/sub/a.md', 'ok\n')
        policy = self.base_policy()
        policy['doc_size_limits_by_glob'] = {
            'docs/**/*.md': {'max_bytes': 1000}}
        for denied, expected_path in (
            ('/docs', 'docs'),
            ('/docs/sub', 'docs/sub'),
        ):
            with self.subTest(denied=denied):
                with self.scandir_deny(denied):
                    result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertFalse(result['ok'])
                self.assertEqual(result['violations'], [{
                    'code': 'doc_tree_scan_failed',
                    'path': expected_path,
                    'error': 'PermissionError',
                }])
                self.assertIn(expected_path, result['checked_paths'])

    def test_design_reachability_scan_failure_is_reported_and_never_silently_ok(self):
        self.write('docs/design.md', '# Design\n')
        self.write('docs/design/sub/a.md', '# A\n')
        policy = self.base_policy()
        policy['design_index_reachability'] = {
            'root_index': 'docs/design.md',
            'managed_dir': 'docs/design',
        }
        for denied, expected_path in (
            ('/docs/design', 'docs/design'),
            ('/docs/design/sub', 'docs/design/sub'),
        ):
            with self.subTest(denied=denied):
                with self.scandir_deny(denied):
                    result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertFalse(result['ok'])
                self.assertEqual(result['violations'], [{
                    'code': 'doc_tree_scan_failed',
                    'path': expected_path,
                    'error': 'PermissionError',
                }])
                self.assertIn(expected_path, result['checked_paths'])

    def test_invalid_globs_rejected_and_dot_parent_repo_scanned(self):
        bad_globs = [
            '../outside/*.md', '/abs/*.md', 'C:/docs/*.md', '*.md',
            '**/*.md', './**/*.md', '.hidden/*.md', 'docs/a**b/*.md',
        ]
        for pattern in bad_globs:
            with self.subTest(pattern=pattern):
                policy = self.base_policy()
                policy['doc_size_limits_by_glob'] = {pattern: {'max_bytes': 10}}
                with self.assertRaises(DocGovernanceError) as ctx:
                    validate_doc_governance_policy(policy)
                self.assertEqual(
                    ctx.exception.code, 'invalid_doc_governance_policy')

        dot_root = self.root / '.worktrees' / 'repo'
        target = dot_root / 'docs' / 'design' / 'big.md'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('x' * 50 + '\n', encoding='utf-8')
        policy = self.base_policy()
        policy['doc_size_limits_by_glob'] = {
            'docs/design/**/*.md': {'max_bytes': 10}}
        result = audit_doc_hygiene_and_freshness(dot_root, policy)
        self.assertFalse(result['ok'])
        self.assertEqual(result['violations'], [{
            'code': 'doc_max_bytes_exceeded',
            'path': 'docs/design/big.md', 'actual': 51, 'limit': 10}])

    def test_escaped_subdir_blocks_cross_referenced_variants_without_reading(self):
        self.write('docs/evil/secret.md', 'FORBIDDEN-SECRET\n')
        real_resolve = Path.resolve
        outside = real_resolve(self.root.parent / 'outside-evil', strict=False)

        def fake_resolve(path_self, strict=False):
            if path_self.as_posix().endswith('/docs/evil'):
                return outside
            return real_resolve(path_self, strict=strict)

        real_read = Path.read_text

        def guard_read(path_self, *args, **kwargs):
            if 'evil' in path_self.as_posix().lower():
                raise AssertionError('escaped subdir file must not be read')
            return real_read(path_self, *args, **kwargs)

        policy = self.base_policy()
        policy['doc_size_limits_by_glob'] = {
            'docs/**/*.md': {'max_bytes': 1000}}
        policy['forbidden_terms_by_path'] = {
            'docs/./evil/secret.md': ['FORBIDDEN-SECRET'],
            'docs//evil/secret.md': ['FORBIDDEN-SECRET'],
            'DOCS/EVIL/Secret.md': ['FORBIDDEN-SECRET'],
        }
        with mock.patch('synodx.interfaces.governance.doc_hygiene_auditor.os.path.normcase',
                        ntpath.normcase), \
                mock.patch.object(Path, 'resolve', fake_resolve), \
                mock.patch.object(Path, 'read_text', guard_read):
            result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertFalse(result['ok'])
        self.assertEqual(result['violations'], [{
            'code': 'doc_path_escapes_repo_root', 'path': 'docs/evil'}])

    def test_managed_dir_absent_or_empty_protects_root_index_and_skips_md_dir(self):
        self.write('docs/design.md', '# Design\nsecret-term\n')
        for label, create_empty_dir in (('absent', False), ('empty', True)):
            with self.subTest(managed_dir_state=label):
                managed = self.root / 'docs' / 'design'
                if create_empty_dir:
                    managed.mkdir(parents=True, exist_ok=True)
                    (managed / 'fake.md').mkdir(exist_ok=True)
                policy = self.base_policy()
                policy['design_index_reachability'] = {
                    'root_index': 'docs/design.md',
                    'managed_dir': 'docs/design',
                }
                policy['forbidden_terms_by_path'] = {
                    'docs/design.md': ['secret-term']}
                result = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertEqual([v['code'] for v in result['violations']],
                                 ['unrelated_scope_term_detected'])

                outside = (self.root.parent / 'outside-design.md').resolve(
                    strict=False)
                real_resolve = Path.resolve
                real_read = Path.read_text

                def fake_resolve(path_self, strict=False):
                    if path_self.as_posix().endswith('/docs/design.md'):
                        return outside
                    return real_resolve(path_self, strict=strict)

                def guard_read(path_self, *args, **kwargs):
                    if path_self.as_posix().endswith('/docs/design.md'):
                        raise AssertionError('escaped root_index read')
                    return real_read(path_self, *args, **kwargs)

                policy['required_tokens_by_path'] = {
                    './docs/design.md': ['MUST-EXIST']}
                with mock.patch.object(Path, 'resolve', fake_resolve), \
                        mock.patch.object(Path, 'read_text', guard_read):
                    escaped = audit_doc_hygiene_and_freshness(self.root, policy)
                self.assertEqual(escaped['violations'], [{
                    'code': 'doc_path_escapes_repo_root',
                    'path': './docs/design.md'}])

    def test_missing_root_index_with_nonempty_managed_docs_reports_single_missing(self):
        self.write('docs/design/a.md', '# A\n')
        self.write('docs/design/b.md', '# B\n')
        (self.root / 'docs/design/sub.md').mkdir(parents=True, exist_ok=True)
        policy = self.base_policy()
        policy['design_index_reachability'] = {
            'root_index': 'docs/design.md',
            'managed_dir': 'docs/design/',
        }
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'missing_governed_doc', 'path': 'docs/design.md'}])

    def test_reachability_absent_empty_and_invalid_managed_dir(self):
        policy = self.base_policy()
        policy['design_index_reachability'] = {
            'root_index': 'docs/design.md',
            'managed_dir': 'docs/design/',
        }
        real_read = Path.read_text

        def forbid_root_read(path_self, *args, **kwargs):
            if path_self.as_posix().endswith('/docs/design.md'):
                raise AssertionError('root_index should not be read')
            return real_read(path_self, *args, **kwargs)

        with mock.patch.object(Path, 'read_text', forbid_root_read):
            self.assertTrue(
                audit_doc_hygiene_and_freshness(self.root, policy)['ok'])
            (self.root / 'docs/design').mkdir(parents=True, exist_ok=True)
            self.assertTrue(
                audit_doc_hygiene_and_freshness(self.root, policy)['ok'])

        (self.root / 'docs/design').rmdir()
        self.write('docs/design', 'not a directory\n')
        res_file = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(res_file['violations'], [{
            'code': 'invalid_design_managed_dir', 'path': 'docs/design'}])

        (self.root / 'docs/design').unlink()
        real_is_symlink = Path.is_symlink

        def fake_is_symlink(path_self):
            if path_self.as_posix().endswith('/docs/design'):
                return True
            return real_is_symlink(path_self)

        with mock.patch.object(Path, 'is_symlink', fake_is_symlink):
            res_dangling = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(res_dangling['violations'], [{
            'code': 'invalid_design_managed_dir', 'path': 'docs/design'}])

    def test_reachability_two_hop_angle_brackets_empty_targets_and_exclusions(self):
        self.write(
            'docs/design.md',
            '# Root\n'
            '- [`scheduler/index.md`](<design/scheduler/index.md#top> "Sched")\n'
            '- [A](   ) [B]() [C](<   >) [D](design/%00a.md)\n'
            '- ![示意图](design/img-only.md)\n'
            '- <!-- [Single](design/comment-single.md) -->\n'
            '<!--\n[Multi](design/comment-multi.md)\n-->\n'
            '```md\n[Code](design/code-only.md)\n```\n',
        )
        self.write('docs/design/scheduler/index.md', '[wal](wal.md)\n')
        self.write('docs/design/scheduler/wal.md', '# WAL\n')
        self.write('docs/design/img-only.md', '# Img\n')
        self.write('docs/design/comment-single.md', '# C1\n')
        self.write('docs/design/comment-multi.md', '# C2\n')
        self.write('docs/design/code-only.md', '# Code\n')
        self.write('docs/design/island-a.md', '[b](island-b.md)\n')
        self.write('docs/design/island-b.md', '[a](island-a.md)\n')
        policy = self.base_policy()
        policy['design_index_reachability'] = {
            'root_index': 'docs/design.md',
            'managed_dir': 'docs/design',
            'max_depth': 2,
        }
        result = audit_doc_hygiene_and_freshness(self.root, policy)
        orphans = sorted(
            v['path'] for v in result['violations']
            if v['code'] == 'orphan_design_doc_detected'
        )
        self.assertEqual(orphans, [
            'docs/design/code-only.md',
            'docs/design/comment-multi.md',
            'docs/design/comment-single.md',
            'docs/design/img-only.md',
            'docs/design/island-a.md',
            'docs/design/island-b.md',
        ])
        self.write(
            'docs/design.md',
            '# Root\n'
            '- [`scheduler/index.md`](<design/scheduler/index.md#top> "Sched")\n'
            '- [Img](design/img-only.md)\n'
            '- [C1](design/comment-single.md)\n'
            '- [C2](design/comment-multi.md)\n'
            '- [Code](design/code-only.md)\n'
            '- [Island](design/island-a.md)\n',
        )
        ok_res = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertTrue(ok_res['ok'], ok_res['violations'])

    def test_reachability_symlink_alias_ancestor_cycle_and_depth_limit(self):
        self.write(
            'docs/design.md',
            '[a](design/a.md)\n'
            '[alias](design/alias/b.md)\n'
            '[real](design/real/b.md)\n'
            '[deep](design/l1/l2/deep.md)\n',
        )
        self.write('docs/shared/a.md', '# Shared A\n')
        self.write('docs/design/a.md', '# Logical A\n')
        self.write('docs/design/alias/b.md', '# Alias B\n')
        self.write('docs/design/real/b.md', '# Real B\n')
        self.write('docs/design/real/loop/c.md', '# Loop C\n')
        self.write('docs/design/l1/l2/deep.md', '# Deep\n')
        real_resolve = Path.resolve
        shared_a = real_resolve(self.root / 'docs/shared/a.md')
        real_dir = real_resolve(self.root / 'docs/design/real')

        def fake_resolve(path_self, strict=False):
            posix = path_self.as_posix()
            if posix.endswith('/docs/design/a.md'):
                return shared_a
            if posix.endswith('/docs/design/alias'):
                return real_dir
            if posix.endswith('/docs/design/real/loop'):
                return real_dir
            return real_resolve(path_self, strict=strict)

        policy = self.base_policy()
        policy['design_index_reachability'] = {
            'root_index': 'docs/design.md',
            'managed_dir': 'docs/design',
            'max_depth': 2,
        }
        with mock.patch.object(Path, 'resolve', fake_resolve):
            result = audit_doc_hygiene_and_freshness(self.root, policy)
        self.assertEqual(result['violations'], [{
            'code': 'design_doc_max_depth_exceeded',
            'path': 'docs/design/l1/l2/deep.md',
            'actual': 3, 'limit': 2,
        }])

    def test_soft_plugin_boundary_skips_audit_when_disabled_in_external_project(self):
        self.write('docs/design/orphan.md', 'x' * 500 + '\n')
        self.write_json(
            '.synodx/config.json',
            {'enabled_plugins': [], 'plugin_configs': {}},
        )
        self.assertFalse(is_doc_governance_plugin_enabled(self.root))
        self.assertEqual(doc_governance_checks(self.root), [])


if __name__ == '__main__':
    unittest.main()
