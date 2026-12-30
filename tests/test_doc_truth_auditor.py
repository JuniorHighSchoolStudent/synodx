"""Contract tests for the doc truth auditor."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.doc_truth_auditor import _prompt_bytes_match_receipt, audit_cli_doc_coverage, audit_code_doc_bindings, audit_links_anchors_and_assets, audit_repository_roadmap_items, compute_code_binding_digest, extract_markdown_headings, extract_roadmap_items_from_markdown, has_repository_roadmap_files, load_repository_roadmap_items, slugify_gfm_heading

HEADER = '| roadmap_item_id | work_ref | coverage | depends_on | requirement |\n'
SEPARATOR = '| --- | --- | --- | --- | --- |\n'
_OMIT_BYTES = object()


def _table(rows):
    body = ''.join(f'| {rid} | {work} | {coverage} | {deps} | {req} |\n'
                   for rid, work, coverage, deps, req in rows)
    return HEADER + SEPARATOR + body


class SlugTests(unittest.TestCase):
    def test_inline_code_and_punctuation(self):
        self.assertEqual(slugify_gfm_heading('  `Flow` Gate: v1.0 (draft)! '),
                         'flow-gate-v10-draft')

    def test_cjk_headings(self):
        self.assertEqual(slugify_gfm_heading('架构 对齐（已完成）'), '架构-对齐已完成')

    def test_duplicate_suffixes_and_fences(self):
        md = '# Intro\n## Intro\n### Intro\n```\n# Hidden\n```\n## 中文 标题\n'
        self.assertEqual(extract_markdown_headings(md),
                         {'intro', 'intro-1', 'intro-2', '中文-标题'})

    def test_tilde_fence_skipped(self):
        self.assertEqual(extract_markdown_headings('~~~\n# Hidden\n~~~\n# Shown\n'), {'shown'})


class RoadmapTests(unittest.TestCase):
    def test_valid_dag(self):
        md = _table([('R-1', 'work-1', 'full_item', '-', '建立基线'),
                     ('R-2', 'work-2', 'bounded_component', '`R-1`', ' 扩展切片 ')])
        rows = extract_roadmap_items_from_markdown(md)
        self.assertEqual([row['roadmap_item_id'] for row in rows], ['R-1', 'R-2'])
        self.assertEqual(rows[0]['depends_on'], [])
        self.assertEqual(rows[1]['depends_on'], ['R-1'])
        self.assertEqual(rows[1]['requirement'], '扩展切片')

    def test_multiple_depends(self):
        md = _table([('R-1', 'w-1', 'full_item', '-', 'a'),
                     ('R-2', 'w-2', 'full_item', '-', 'b'),
                     ('R-3', 'w-3', 'full_item', '`R-1`, `R-2`', 'c')])
        self.assertEqual(extract_roadmap_items_from_markdown(md)[2]['depends_on'], ['R-1', 'R-2'])

    def test_missing_table(self):
        with self.assertRaises(DocGovernanceError) as ctx:
            extract_roadmap_items_from_markdown('# nothing here\n')
        self.assertEqual(ctx.exception.code, 'missing_roadmap_slice_table')

    def test_table_inside_fence_ignored(self):
        with self.assertRaises(DocGovernanceError):
            extract_roadmap_items_from_markdown('```\n' + _table([]) + '```\n')

    def test_cycle_rejected(self):
        md = _table([('R-1', 'w-1', 'full_item', 'R-2', 'a'),
                     ('R-2', 'w-2', 'full_item', 'R-1', 'b')])
        with self.assertRaises(DocGovernanceError) as ctx:
            extract_roadmap_items_from_markdown(md)
        self.assertEqual(ctx.exception.code, 'cyclic_roadmap_dependency')

    def test_unknown_dependency_rejected(self):
        md = _table([('R-1', 'w-1', 'full_item', 'R-9', 'a')])
        with self.assertRaises(DocGovernanceError) as ctx:
            extract_roadmap_items_from_markdown(md)
        self.assertEqual(ctx.exception.code, 'unknown_roadmap_dependency')


class _TempRoot(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def write_bytes(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class RepositoryRoadmapTests(_TempRoot):
    def _audit_error(self, **kwargs):
        with self.assertRaises(DocGovernanceError) as ctx:
            audit_repository_roadmap_items(self.root, **kwargs)
        return ctx.exception.code

    def test_single_active_table_backward_compatible(self):
        self.write('docs/roadmap.md', _table([
            ('R-1', 'w-1', 'full_item', '-', 'a'),
            ('R-2', 'w-2', 'full_item', 'R-1', 'b')]))
        report = audit_repository_roadmap_items(self.root)
        self.assertEqual(report['active_count'], 2)
        self.assertEqual(report['archived_count'], 0)
        self.assertEqual([item['roadmap_item_id'] for item in report['items']],
                         ['R-1', 'R-2'])
        self.assertEqual(load_repository_roadmap_items(self.root), report['items'])
        self.assertTrue(has_repository_roadmap_files(self.root))

    def test_dual_table_merges_archive_prefix_and_cross_file_depends(self):
        self.write('docs/roadmap-archive.md', _table([
            ('A-1', 'w-a1', 'full_item', '-', 'old one'),
            ('A-2', 'w-a2', 'full_item', '`A-1`', 'old two')]))
        self.write('docs/roadmap.md', _table([
            ('B-1', 'w-b1', 'full_item', '`A-2`', 'active')]))
        report = audit_repository_roadmap_items(self.root)
        self.assertEqual((report['active_count'], report['archived_count']), (1, 2))
        self.assertEqual([item['roadmap_item_id'] for item in report['items']],
                         ['A-1', 'A-2', 'B-1'])
        self.assertEqual(load_repository_roadmap_items(self.root), report['items'])
        self.assertEqual(report['items'][2]['depends_on'], ['A-2'])

    def test_inline_code_and_escaped_pipes_preserved_in_cells(self):
        header = (
            '| roadmap_item_id | work_ref | coverage | depends_on | requirement |\n'
            '| --- | --- | --- | --- | --- |\n')
        rows = (
            r'| R-1 | w-1 | full_item | - | `analytics --report --slice-id --format md|json` and a \| b |'
            + '\n'
            r'| R-2 | w-2 | full_item | R-1 | plain |' + '\n')
        self.write('docs/roadmap.md', header + rows)
        parsed = audit_repository_roadmap_items(self.root)['items']
        self.assertEqual([row['roadmap_item_id'] for row in parsed], ['R-1', 'R-2'])
        self.assertEqual(parsed[0]['requirement'],
                         r'`analytics --report --slice-id --format md|json` and a \| b')
        self.assertEqual(parsed[1]['requirement'], 'plain')
        self.write('docs/roadmap.md', header +
                   r'| R-3 | w-3 | full_item | - | left \\| right |' + '\n')
        self.assertEqual(self._audit_error(), 'malformed_roadmap_row')

    def test_strict_five_unique_column_headers_rejected(self):
        cases = {
            'extra_notes_column': (
                '| roadmap_item_id | work_ref | coverage | depends_on | requirement | notes |\n'
                '| --- | --- | --- | --- | --- | --- |\n'
                '| R-1 | w-1 | full_item | - | a | n |\n'),
            'duplicate_depends_on': (
                '| roadmap_item_id | work_ref | coverage | depends_on | depends_on | requirement |\n'
                '| --- | --- | --- | --- | --- | --- |\n'
                '| R-1 | w-1 | full_item | - | - | a |\n'),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                self.write('docs/roadmap.md', text)
                self.assertEqual(self._audit_error(), 'missing_roadmap_slice_table')
                self.write('docs/roadmap.md', _table([
                    ('R-1', 'w-1', 'full_item', '-', 'a')]))
                self.write('docs/roadmap-archive.md', text)
                self.assertEqual(
                    self._audit_error(), 'missing_roadmap_archive_table')
                (self.root / 'docs' / 'roadmap-archive.md').unlink()

    def test_identity_conflicts_across_tables(self):
        cases = [
            ('duplicate_id',
             [('R-1', 'w-a', 'full_item', '-', 'archived')],
             [('R-1', 'w-b', 'full_item', '-', 'active')]),
            ('duplicate_work_ref',
             [('R-A', 'w-shared', 'full_item', '-', 'archived')],
             [('R-B', 'w-shared', 'full_item', '-', 'active')]),
        ]
        for name, archived, active in cases:
            with self.subTest(case=name):
                self.write('docs/roadmap-archive.md', _table(archived))
                self.write('docs/roadmap.md', _table(active))
                self.assertEqual(self._audit_error(), 'roadmap_identity_conflict')

    def test_archived_depends_on_active_precedes_cycle_detection(self):
        self.write('docs/roadmap-archive.md', _table([
            ('A-1', 'w-a1', 'full_item', '`B-1`', 'archive depends active')]))
        self.write('docs/roadmap.md', _table([
            ('B-1', 'w-b1', 'full_item', '`A-1`', 'active closes cycle')]))
        self.assertEqual(self._audit_error(), 'archived_item_depends_on_active')
        self.write('docs/roadmap.md', _table([
            ('B-1', 'w-b1', 'full_item', '-', 'active')]))
        self.assertEqual(self._audit_error(), 'archived_item_depends_on_active')

    def test_cycles_within_active_or_archive_are_rejected(self):
        self.write('docs/roadmap.md', _table([
            ('R-1', 'w-1', 'full_item', '`R-2`', 'a'),
            ('R-2', 'w-2', 'full_item', '`R-1`', 'b')]))
        self.assertEqual(self._audit_error(), 'cyclic_roadmap_dependency')
        self.write('docs/roadmap-archive.md', _table([
            ('A-1', 'w-a1', 'full_item', '`A-2`', 'a'),
            ('A-2', 'w-a2', 'full_item', '`A-1`', 'b')]))
        self.write('docs/roadmap.md', _table([
            ('R-1', 'w-1', 'full_item', '-', 'ok')]))
        self.assertEqual(self._audit_error(), 'cyclic_roadmap_dependency')

    def test_missing_empty_and_malformed_tables(self):
        self.assertEqual(self._audit_error(), 'missing_roadmap_slice_table')
        self.write('docs/roadmap.md', _table([]))
        self.assertEqual(self._audit_error(), 'missing_roadmap_slice_table')
        self.write('docs/roadmap.md', _table([('R-1', 'w-1', 'full_item', '-', 'a')]))
        self.write('docs/roadmap-archive.md', _table([]))
        self.assertEqual(self._audit_error(), 'missing_roadmap_archive_table')
        self.write('docs/roadmap-archive.md', '# no table here\n')
        self.assertEqual(self._audit_error(), 'missing_roadmap_archive_table')
        archive = self.root / 'docs' / 'roadmap-archive.md'
        archive.unlink()
        archive.mkdir()
        self.assertEqual(self._audit_error(), 'missing_roadmap_archive_table')
        archive.rmdir()
        self.write('docs/roadmap-archive.md',
                   HEADER + SEPARATOR + '| A-1 | w-a1 | full_item |\n')
        self.assertEqual(self._audit_error(), 'malformed_roadmap_row')
        self.write('docs/roadmap-archive.md', _table([]))
        self.write('docs/roadmap.md',
                   HEADER + SEPARATOR + '| R-1 | w-1 | full_item |\n')
        self.assertEqual(self._audit_error(), 'malformed_roadmap_row')

    def test_fences_do_not_splice_roadmap_table_blocks(self):
        row = '| R-1 | w-1 | full_item | - | a |\n'
        cases = {
            'header_fence_separator': HEADER + '```\n```\n' + SEPARATOR + row,
            'zero_row_fence_data': (
                HEADER + SEPARATOR + '```\n| ignored |\n```\n' + row),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                self.write('docs/roadmap.md', text)
                self.assertEqual(self._audit_error(), 'missing_roadmap_slice_table')

    def test_escaped_backticks_and_backslash_pipe_parity(self):
        header = (
            '| roadmap_item_id | work_ref | coverage | depends_on | requirement |\n'
            '| --- | --- | --- | --- | --- |\n')
        rows = (
            r'| R1 | w1 | full_item | - | literal \` |' + '\n'
            r'| R2 | w2 | full_item | - | literal \` and \\`a|b\` |' + '\n')
        self.write('docs/roadmap.md', header + rows)
        parsed = audit_repository_roadmap_items(self.root)['items']
        self.assertEqual([row['roadmap_item_id'] for row in parsed],
                         ['R1', 'R2'])
        self.assertEqual(parsed[0]['requirement'], r'literal \`')
        self.assertEqual(parsed[1]['requirement'], r'literal \` and \\`a|b\`')
        self.write('docs/roadmap.md', header +
                   r'| R3 | w3 | full_item | - | left \\| right |' + '\n')
        self.assertEqual(self._audit_error(), 'malformed_roadmap_row')

    def test_invalid_utf8_encoding_reports_stable_code(self):
        self.write('docs/roadmap.md', _table([('R-1', 'w-1', 'full_item', '-', 'a')]))
        self.write_bytes('docs/roadmap-archive.md',
                         b'| roadmap_item_id |\n| --- |\n\xff\xfe\n')
        self.assertEqual(self._audit_error(), 'invalid_roadmap_encoding')
        (self.root / 'docs' / 'roadmap-archive.md').unlink()
        self.write_bytes(
            'docs/roadmap.md',
            b'| r | w | c | d | req |\n|---|---|---|---|---|\n'
            b'| R-1 | w-1 | full_item | - | \xff |\n')
        self.assertEqual(self._audit_error(), 'invalid_roadmap_encoding')

    def test_path_safety_rejections_for_both_table_paths(self):
        self.write('docs/roadmap.md', _table([('R-1', 'w-1', 'full_item', '-', 'a')]))
        invalid = [
            '', '   ', 'docs/bad\x00.md', '/docs/x.md', r'\docs\x.md',
            'C:/docs/x.md', r'c:\docs\x.md', 'C:relative.md',
            str(self.root / 'docs' / 'x.md'), '../outside.md',
            r'..\outside.md', 'docs/../x.md',
        ]
        for bad in invalid:
            with self.subTest(active_path=bad):
                self.assertEqual(
                    self._audit_error(roadmap_rel_path=bad), 'invalid_roadmap_path')
        for bad in invalid:
            with self.subTest(archive_path=bad):
                self.assertEqual(
                    self._audit_error(archive_rel_path=bad), 'invalid_roadmap_path')

    def test_symlink_escape_is_rejected_even_when_target_outside_root(self):
        with tempfile.TemporaryDirectory() as outside_tmp:
            outside = Path(outside_tmp) / 'roadmap-archive.md'
            outside.write_text(
                _table([('X-1', 'w-x', 'full_item', '-', 'outside')]),
                encoding='utf-8')
            self.write('docs/roadmap.md',
                       _table([('R-1', 'w-1', 'full_item', '-', 'a')]))
            archive = self.root / 'docs' / 'roadmap-archive.md'
            try:
                archive.symlink_to(outside)
            except (OSError, NotImplementedError):
                real_resolve = Path.resolve
                outside_resolved = real_resolve(outside, strict=False)

                def fake_resolve(path_self, strict=False):
                    if path_self.as_posix().endswith('/docs/roadmap-archive.md'):
                        return outside_resolved
                    return real_resolve(path_self, strict=strict)

                with mock.patch.object(Path, 'resolve', fake_resolve):
                    self.assertEqual(self._audit_error(), 'invalid_roadmap_path')
            else:
                self.assertEqual(self._audit_error(), 'invalid_roadmap_path')

    def test_has_repository_roadmap_files_invalid_and_absent_paths(self):
        self.assertFalse(has_repository_roadmap_files(self.root))
        for kwargs in ({'roadmap_rel_path': ''}, {'roadmap_rel_path': '../x.md'},
                       {'archive_rel_path': 'C:/x.md'}, {'archive_rel_path': r'\x.md'}):
            with self.subTest(kwargs=kwargs):
                self.assertTrue(has_repository_roadmap_files(self.root, **kwargs))
        self.write('docs/roadmap-archive.md',
                   _table([('A-1', 'w-a', 'full_item', '-', 'a')]))
        self.assertTrue(has_repository_roadmap_files(self.root))

    def test_has_repository_roadmap_files_dangling_archive_returns_true(self):
        self.assertFalse(has_repository_roadmap_files(self.root))
        archive = self.root / 'docs' / 'roadmap-archive.md'
        archive.parent.mkdir(parents=True, exist_ok=True)
        try:
            archive.symlink_to(self.root / 'missing-target.md')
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

            with mock.patch.object(Path, 'exists', fake_exists), \
                    mock.patch.object(Path, 'is_symlink', fake_is_symlink):
                self.assertTrue(has_repository_roadmap_files(self.root))
        else:
            self.assertTrue(has_repository_roadmap_files(self.root))


class LinkAuditTests(_TempRoot):
    def test_all_valid(self):
        self.write('index.md', '# Home\n## 章节\n\n[ok](#home) [ok2](guide.md#setup)\n'
                                '![img](pic.svg)\n```\n[bad](missing.md)\n```\n')
        self.write('guide.md', '# Guide\n## Setup\n')
        self.write('pic.svg', '<svg xmlns="http://www.w3.org/2000/svg"></svg>')
        self.write('page.html', '<a href="guide.md#setup">g</a><img src="pic.svg">\n')
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['markdown_links_checked'], 3)
        self.assertEqual(report['anchors_checked'], 3)
        self.assertEqual(report['svgs_parsed'], 1)
        self.assertEqual(report['failures'], [])

    def test_broken_anchors_files_and_svg(self):
        self.write('index.md', '# Home\n[bad](#nope) [bad2](guide.md#absent) ![m](missing.png)\n')
        self.write('guide.md', '# Guide\n')
        self.write('page.html', '<a href="#ghost">x</a><img src="nope.png">'
                                '<a href="guide.md#absent">y</a>\n')
        self.write('broken.svg', '<svg><oops></svg>')
        report = audit_links_anchors_and_assets(self.root, design_refs=('guide.md#absent', 'nope.md'))
        joined = ' '.join(report['failures'])
        self.assertFalse(report['ok'])
        self.assertIn('missing_link_anchor', joined)
        self.assertIn('missing_link_target', joined)
        self.assertIn('missing_html_id', joined)
        self.assertIn('missing_html_target', joined)
        self.assertIn('invalid_svg', joined)
        self.assertIn('missing_design_ref_anchor', joined)
        self.assertIn('missing_design_ref:', joined)
        self.assertEqual(report['design_refs_checked'], 2)

    def test_hidden_paths_ignored(self):
        self.write('.hidden/secret.md', '[bad](missing.md)\n')
        self.write('ok.md', '# Ok\n')
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['markdown_links_checked'], 0)

    def test_frozen_audit_receipt_absolute_exempt_relative_still_flagged(self):
        self.write('coordination/requests/demo-20261213/audit-r1-SUP-1.md',
                   '[worktree](/D:/work/synodx-wt/old/foo.md)\n'
                   '[broken](missing-relative.md)\n')
        self.write('coordination/requests/demo-20261213/result.md',
                   '[broken](missing.md)\n')
        report = audit_links_anchors_and_assets(self.root)
        joined = ' '.join(report['failures'])
        self.assertNotIn('/D:/work/synodx-wt/old/foo.md', joined)
        self.assertNotIn('audit-r1-SUP-1.md->/D:', joined)
        self.assertIn('missing_link_target:audit-r1-SUP-1.md->missing-relative.md', joined)
        self.assertIn('missing_link_target:result.md->missing.md', joined)

    def test_design_ref_valid(self):
        self.write('design/api.md', '## 接口 契约\n')
        self.write('index.md', '# Index\n')
        report = audit_links_anchors_and_assets(
            self.root, design_refs=('design/api.md#接口-契约',))
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['design_refs_checked'], 1)


class MarkdownCodeStripTests(_TempRoot):
    def test_inline_code_regex_and_link_examples_ignored(self):
        from synodx.interfaces.governance.verification import documentation
        self.write(
            'index.md',
            '# Index\n'
            'Pattern `[x](missing-regex.md)` and ``[y](missing-double.md) with `tick` ``.\n'
            '```python\n'
            're.compile(r"\\[a\\]\\(missing-fenced.md\\)")\n'
            '```\n',
        )
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['markdown_links_checked'], 0)
        failures, count = documentation(self.root)
        self.assertEqual(failures, [])
        self.assertEqual(count, 0)

    def test_tilde_fence_not_closed_by_triple_backticks(self):
        self.write(
            'index.md',
            '# Index\n'
            '~~~\n'
            '```\n'
            '[bad](missing-one.md)\n'
            '```\n'
            '[still-bad](missing-two.md)\n'
            '~~~\n',
        )
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['markdown_links_checked'], 0)

    def test_inline_code_link_label_still_flagged(self):
        from synodx.interfaces.governance.verification import documentation
        self.write('index.md', '# Index\n[`code`](missing-target.md)\n')
        report = audit_links_anchors_and_assets(self.root)
        self.assertFalse(report['ok'])
        self.assertIn('missing_link_target:index.md->missing-target.md', report['failures'])
        failures, count = documentation(self.root)
        self.assertEqual(count, 1)
        self.assertTrue(any('missing link missing-target.md' in item for item in failures))


class CliCoverageTests(_TempRoot):
    def test_documentation_coverage(self):
        self.write('README.md', 'Run `alpha` or synodx beta.\n')
        report = audit_cli_doc_coverage(self.root, ['alpha', 'beta', 'gamma'])
        self.assertFalse(report['ok'])
        self.assertEqual(report['documented'], ['alpha', 'beta'])
        self.assertEqual(report['undocumented'], ['gamma'])

    def test_missing_doc(self):
        with self.assertRaises(DocGovernanceError) as ctx:
            audit_cli_doc_coverage(self.root, ['alpha'])
        self.assertEqual(ctx.exception.code, 'missing_navigation_doc')

    def test_custom_doc_path(self):
        self.write('docs/cli.md', '`alpha`\n`beta`\n')
        report = audit_cli_doc_coverage(self.root, ['alpha', 'beta'], doc_rel_path='docs/cli.md')
        self.assertTrue(report['ok'], report['undocumented'])


class BindingDigestTests(_TempRoot):
    def test_digest_stable_and_order_independent(self):
        self.write('src/a.py', 'A = 1\n')
        self.write('src/b.py', 'B = 2\n')
        first = compute_code_binding_digest(self.root, ['src/a.py', 'src/b.py'])
        second = compute_code_binding_digest(self.root, ['src/b.py', 'src/a.py', 'src/a.py'])
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)

    def test_digest_changes_with_content(self):
        self.write('src/a.py', 'A = 1\n')
        first = compute_code_binding_digest(self.root, ['src/a.py'])
        self.write('src/a.py', 'A = 2\n')
        self.assertNotEqual(first, compute_code_binding_digest(self.root, ['src/a.py']))

    def test_digest_normalizes_crlf_and_lf_for_text_but_preserves_binary(self):
        self.write_bytes('src/a.py', b'A = 1\nB = 2\n')
        lf_digest = compute_code_binding_digest(self.root, ['src/a.py'])
        self.write_bytes('src/a.py', b'A = 1\r\nB = 2\r\n')
        crlf_digest = compute_code_binding_digest(self.root, ['src/a.py'])
        self.assertEqual(lf_digest, crlf_digest)
        self.write_bytes('src/bin.dat', b'\x00\x01\n')
        bin_lf = compute_code_binding_digest(self.root, ['src/bin.dat'])
        self.write_bytes('src/bin.dat', b'\x00\x01\r\n')
        bin_crlf = compute_code_binding_digest(self.root, ['src/bin.dat'])
        self.assertNotEqual(bin_lf, bin_crlf)

    def test_invalid_inputs(self):
        with self.assertRaises(DocGovernanceError) as ctx:
            compute_code_binding_digest(self.root, 'src/a.py')
        self.assertEqual(ctx.exception.code, 'invalid_bound_code_paths')
        with self.assertRaises(DocGovernanceError) as ctx:
            compute_code_binding_digest(self.root, [])
        self.assertEqual(ctx.exception.code, 'invalid_bound_code_paths')

    def test_missing_or_escaping_path(self):
        with self.assertRaises(DocGovernanceError) as ctx:
            compute_code_binding_digest(self.root, ['src/none.py'])
        self.assertEqual(ctx.exception.code, 'missing_bound_code_path')
        with self.assertRaises(DocGovernanceError):
            compute_code_binding_digest(self.root, ['../escape.py'])
        with self.assertRaises(DocGovernanceError):
            compute_code_binding_digest(self.root, ['/absolute.py'])


class CodeBindingAuditTests(_TempRoot):
    def _manifest(self, doc_rel='docs/design.md', code_rel='src/mod.py', headings=('契约',)):
        doc_path = self.write(doc_rel, '# 设计\n## 契约\n')
        self.write(code_rel, 'VALUE = 1\n')
        return {'schema': 'governed-doc-code-bindings/1', 'documents': [{
            'doc_slot': 'design',
            'path': doc_rel,
            'owner_role': 'architect',
            'doc_sha256': hashlib.sha256(doc_path.read_bytes()).hexdigest(),
            'required_headings': list(headings),
            'bound_code_paths': [code_rel],
            'bound_code_digest': compute_code_binding_digest(self.root, [code_rel]),
        }]}

    def test_aligned_manifest(self):
        report = audit_code_doc_bindings(self.root, self._manifest())
        self.assertTrue(report['aligned'], report['violations'])
        self.assertEqual(report['checked_documents'], 1)
        self.assertEqual(report['violations'], [])

    def test_stale_doc_for_code_change(self):
        manifest = self._manifest()
        self.write('src/mod.py', 'VALUE = 2\n')
        report = audit_code_doc_bindings(self.root, manifest)
        self.assertFalse(report['aligned'])
        self.assertIn('stale_doc_for_code_change', [v['code'] for v in report['violations']])

    def test_doc_sha_drift_and_missing_heading(self):
        manifest = self._manifest(headings=('不存在的标题',))
        self.write('docs/design.md', '# 设计\n## 别的\n')
        codes = [v['code'] for v in audit_code_doc_bindings(self.root, manifest)['violations']]
        self.assertIn('doc_sha_drift', codes)
        self.assertIn('missing_required_heading', codes)

    def test_missing_governed_doc(self):
        manifest = self._manifest()
        (self.root / 'docs/design.md').unlink()
        report = audit_code_doc_bindings(self.root, manifest)
        self.assertFalse(report['aligned'])
        self.assertEqual(report['violations'][0]['code'], 'missing_governed_doc')

    def test_invalid_manifest(self):
        for bad in ({}, {'schema': 'other/1', 'documents': []},
                    {'schema': 'governed-doc-code-bindings/1', 'documents': []}):
            with self.assertRaises(DocGovernanceError) as ctx:
                audit_code_doc_bindings(self.root, bad)
            self.assertEqual(ctx.exception.code, 'invalid_bindings_manifest')

    def _manifest_from_sha_bytes(self, doc_rel, sha_bytes):
        self.write('src/mod.py', 'VALUE = 1\n')
        return {'schema': 'governed-doc-code-bindings/1', 'documents': [{
            'doc_slot': 'slot',
            'path': doc_rel,
            'owner_role': 'architect',
            'doc_sha256': hashlib.sha256(sha_bytes).hexdigest(),
            'required_headings': [],
            'bound_code_paths': ['src/mod.py'],
            'bound_code_digest': compute_code_binding_digest(self.root, ['src/mod.py']),
        }]}

    def test_line_ending_tolerance_across_text_suffixes(self):
        text = '# Title\n## Section\n'
        lf = text.encode('utf-8')
        crlf = text.replace('\n', '\r\n').encode('utf-8')
        for suffix in ('.md', '.html', '.svg'):
            doc_rel = f'docs/design{suffix}'
            with self.subTest(suffix=suffix, direction='lf_disk_crlf_manifest'):
                self.write_bytes(doc_rel, lf)
                report = audit_code_doc_bindings(self.root, self._manifest_from_sha_bytes(doc_rel, crlf))
                self.assertTrue(report['aligned'], report['violations'])
                self.assertEqual(report['violations'], [])
            with self.subTest(suffix=suffix, direction='crlf_disk_lf_manifest'):
                self.write_bytes(doc_rel, crlf)
                report = audit_code_doc_bindings(self.root, self._manifest_from_sha_bytes(doc_rel, lf))
                self.assertTrue(report['aligned'], report['violations'])
                self.assertEqual(report['violations'], [])

    def test_real_content_change_still_reports_drift(self):
        lf = '# Title\n## Section\n'.encode('utf-8')
        for suffix in ('.md', '.html', '.svg'):
            with self.subTest(suffix=suffix):
                doc_rel = f'docs/design{suffix}'
                self.write_bytes(doc_rel, b'# Title\n## SectionX\n')
                report = audit_code_doc_bindings(self.root, self._manifest_from_sha_bytes(doc_rel, lf))
                self.assertIn('doc_sha_drift', [v['code'] for v in report['violations']])


class EvidencePromptFallbackTests(_TempRoot):
    PROMPT_REL = 'coordination/requests/req-1/evidence/plan-v1.0-r1-review-1-task.md'
    RECEIPT_REL = 'coordination/requests/req-1/evidence/plan-v1.0-r1-review-1-dispatch.json'
    LINK_MD = '[AGENTS](../../../AGENTS.md#rules-section)\n'

    def _seed_agent_doc(self, root=None):
        path = (root or self.root) / 'AGENTS.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'# AGENTS\n## Rules Section\n')
        return path

    def _write_prompt(self, content, rel=None, root=None):
        path = (root or self.root) / (rel or self.PROMPT_REL)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content if isinstance(content, bytes) else content.encode('utf-8')
        path.write_bytes(data)
        return path

    def _write_receipt(self, payload, rel=None, root=None):
        path = (root or self.root) / (rel or self.RECEIPT_REL)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def _receipt(self, md_path, *, sha=None, schema='dispatch-receipt/1',
                 task_file=None, bytes_value=_OMIT_BYTES):
        raw = md_path.read_bytes()
        prompt = {
            'task_file': task_file or self.PROMPT_REL,
            'sha256': hashlib.sha256(raw).hexdigest() if sha is None else sha,
        }
        if bytes_value is not _OMIT_BYTES:
            prompt['bytes'] = bytes_value
        return {'schema': schema, 'prompt': prompt}

    def _assert_failure(self, report, marker='missing_link_target'):
        self.assertFalse(report['ok'])
        self.assertTrue(
            any(item.startswith(f'{marker}:') for item in report['failures']),
            report['failures'])

    def test_lf_raw_bytes_exact_length_passes(self):
        self._seed_agent_doc()
        md_path = self._write_prompt(self.LINK_MD)
        self._write_receipt(
            self._receipt(md_path, bytes_value=len(md_path.read_bytes())))
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['failures'], [])

    def test_crlf_normalized_sha_without_bytes_passes(self):
        lf = self.LINK_MD.encode('utf-8')
        self._seed_agent_doc()
        md_path = self._write_prompt(lf.replace(b'\n', b'\r\n'))
        self._write_receipt(
            self._receipt(md_path, sha=hashlib.sha256(lf).hexdigest()))
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['failures'], [])

    def test_locked_prompt_bad_anchor_still_fails(self):
        self._seed_agent_doc()
        md_path = self._write_prompt('[AGENTS](../../../AGENTS.md#missing-anchor)\n')
        self._write_receipt(
            self._receipt(md_path, bytes_value=len(md_path.read_bytes())))
        report = audit_links_anchors_and_assets(self.root)
        self._assert_failure(report, 'missing_link_anchor')

    def test_locked_prompt_missing_target_still_fails(self):
        self._seed_agent_doc()
        md_path = self._write_prompt('[Missing](../../../DOES_NOT_EXIST.md)\n')
        self._write_receipt(
            self._receipt(md_path, bytes_value=len(md_path.read_bytes())))
        self._assert_failure(audit_links_anchors_and_assets(self.root))

    def test_locked_prompt_cannot_escape_repo_root(self):
        repo = self.root / 'repo'
        self._seed_agent_doc(repo)
        outside = self.root / 'outside.md'
        outside.write_bytes(b'# Outside\n')
        md_path = self._write_prompt('[Escape](../../../../outside.md)\n', root=repo)
        self._write_receipt(
            self._receipt(md_path, bytes_value=len(md_path.read_bytes())), root=repo)
        self._assert_failure(audit_links_anchors_and_assets(repo))

    def test_missing_dispatch_receipt_disables_fallback(self):
        self._seed_agent_doc()
        self._write_prompt(self.LINK_MD)
        self._assert_failure(audit_links_anchors_and_assets(self.root))

    def test_tampered_or_invalid_receipt_matrix_fails_closed(self):
        self._seed_agent_doc()
        base = '[AGENTS](../../../AGENTS.md#rules-section) alpha\n'
        tampered = '[AGENTS](../../../AGENTS.md#rules-section) omega\n'
        self.assertEqual(len(base.encode('utf-8')), len(tampered.encode('utf-8')))
        md_path = self._write_prompt(base)
        size = len(md_path.read_bytes())
        cases = [
            ('sha_mismatch', self._receipt(md_path, bytes_value=size), tampered),
            ('bytes_length_mismatch', self._receipt(md_path, bytes_value=size + 1), base),
        ]
        for bad in (True, '123', None):
            cases.append((f'bytes_type_{bad!r}',
                          self._receipt(md_path, bytes_value=bad), base))
        cases.append((
            'task_file_mismatch',
            self._receipt(md_path, bytes_value=size,
                          task_file='coordination/requests/req-1/evidence/other-task.md'),
            base))
        cases.append((
            'task_file_dot_slash_prefix',
            self._receipt(md_path, bytes_value=size,
                          task_file=f'./{self.PROMPT_REL}'),
            base))
        cases.append((
            'schema_mismatch',
            self._receipt(md_path, schema='dispatch-receipt/2', bytes_value=size),
            base))
        for name, receipt, content in cases:
            with self.subTest(case=name):
                self._write_prompt(content)
                self._write_receipt(receipt)
                self._assert_failure(audit_links_anchors_and_assets(self.root))

    def test_non_task_markdown_never_gets_fallback(self):
        self._seed_agent_doc()
        rel = 'coordination/requests/req-1/evidence/notes.md'
        md_path = self._write_prompt(self.LINK_MD, rel=rel)
        self._write_receipt(
            self._receipt(md_path, task_file=rel, bytes_value=len(md_path.read_bytes())),
            rel='coordination/requests/req-1/evidence/notes-dispatch.json')
        self._assert_failure(audit_links_anchors_and_assets(self.root))

    def test_symlink_components_are_rejected_deterministically(self):
        self._seed_agent_doc()
        md_path = self._write_prompt(self.LINK_MD)
        self._write_receipt(
            self._receipt(md_path, bytes_value=len(md_path.read_bytes())))
        for rel in (self.PROMPT_REL, self.RECEIPT_REL,
                    'coordination/requests/req-1/evidence'):
            flagged = (self.root / rel).as_posix()
            real = Path.is_symlink

            def fake(path_self, _flagged=flagged, _real=real):
                return True if path_self.as_posix() == _flagged else _real(path_self)

            with self.subTest(component=rel), \
                    mock.patch.object(Path, 'is_symlink', fake):
                self._assert_failure(audit_links_anchors_and_assets(self.root))

    def test_real_or_mocked_symlink_prompt_is_rejected(self):
        self._seed_agent_doc()
        staging = self.root / 'staging-prompt.txt'
        staging.write_bytes(self.LINK_MD.encode('utf-8'))
        self._write_receipt(
            self._receipt(staging, bytes_value=staging.stat().st_size))
        md_path = self.root / self.PROMPT_REL
        md_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            md_path.symlink_to(staging)
        except (OSError, NotImplementedError):
            md_path.write_bytes(staging.read_bytes())
            real = Path.is_symlink
            flagged = md_path.as_posix()

            def fake(path_self, _flagged=flagged, _real=real):
                return True if path_self.as_posix() == _flagged else _real(path_self)

            with mock.patch.object(Path, 'is_symlink', fake):
                report = audit_links_anchors_and_assets(self.root)
        else:
            report = audit_links_anchors_and_assets(self.root)
        self._assert_failure(report)


class PromptSnapshotLineEndingSymmetryTests(_TempRoot):
    PROMPT_REL = 'coordination/requests/req-1/evidence/plan-v1.0-r1-review-1-task.md'
    RECEIPT_REL = 'coordination/requests/req-1/evidence/plan-v1.0-r1-review-1-dispatch.json'
    LINK_MD = '[AGENTS](../../../AGENTS.md#rules-section)\n'

    def _write_receipt(self, prompt):
        self.write(self.RECEIPT_REL,
                   json.dumps({'schema': 'dispatch-receipt/1', 'prompt': prompt}))

    def _seed(self, disk_bytes, receipt_bytes):
        (self.root / 'AGENTS.md').write_bytes(b'# AGENTS\n## Rules Section\n')
        md_path = self.write_bytes(self.PROMPT_REL, disk_bytes)
        prompt = {
            'task_file': self.PROMPT_REL,
            'sha256': hashlib.sha256(receipt_bytes).hexdigest(),
            'bytes': len(receipt_bytes),
        }
        self._write_receipt(prompt)
        return md_path, prompt

    def _assert_fallback_disabled(self, report):
        self.assertFalse(report['ok'])
        self.assertTrue(
            any(item.startswith('missing_link_target:') for item in report['failures']),
            report['failures'])

    def test_crlf_receipt_with_lf_disk_passes_and_resolves_links(self):
        lf = self.LINK_MD.encode('utf-8')
        crlf = lf.replace(b'\n', b'\r\n')
        md_path, prompt = self._seed(lf, crlf)
        self.assertTrue(_prompt_bytes_match_receipt(md_path, prompt))
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['failures'], [])
        self.assertEqual(report['markdown_links_checked'], 1)

    def test_lf_receipt_with_crlf_disk_passes(self):
        lf = self.LINK_MD.encode('utf-8')
        crlf = lf.replace(b'\n', b'\r\n')
        md_path, prompt = self._seed(crlf, lf)
        self.assertTrue(_prompt_bytes_match_receipt(md_path, prompt))
        report = audit_links_anchors_and_assets(self.root)
        self.assertTrue(report['ok'], report['failures'])
        self.assertEqual(report['failures'], [])
        self.assertEqual(report['markdown_links_checked'], 1)

    def test_crlf_sha_with_lf_bytes_or_non_int_bytes_fails_closed(self):
        lf = self.LINK_MD.encode('utf-8')
        crlf = lf.replace(b'\n', b'\r\n')
        md_path, _ = self._seed(lf, crlf)
        cases = (
            ('crlf_sha_with_lf_bytes',
             {'sha256': hashlib.sha256(crlf).hexdigest(), 'bytes': len(lf)}),
            ('bytes_bool_true',
             {'sha256': hashlib.sha256(lf).hexdigest(), 'bytes': True}),
            ('bytes_string',
             {'sha256': hashlib.sha256(lf).hexdigest(), 'bytes': str(len(lf))}),
        )
        for name, override in cases:
            with self.subTest(case=name):
                prompt = {'task_file': self.PROMPT_REL, **override}
                self.assertFalse(_prompt_bytes_match_receipt(md_path, prompt))
                self._write_receipt(prompt)
                self._assert_fallback_disabled(
                    audit_links_anchors_and_assets(self.root))

    def test_modified_content_matching_no_line_ending_fails_closed(self):
        lf = self.LINK_MD.encode('utf-8')
        crlf = lf.replace(b'\n', b'\r\n')
        modified = b'# changed\n[AGENTS](../../../AGENTS.md#rules-section)\n'
        md_path, prompt = self._seed(modified, crlf)
        self.assertFalse(_prompt_bytes_match_receipt(md_path, prompt))
        self._assert_fallback_disabled(
            audit_links_anchors_and_assets(self.root))


if __name__ == '__main__':
    unittest.main()
