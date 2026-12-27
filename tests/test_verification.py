"""verification 门禁的独立失败用例；构造临时违规源/文档，验证 source_limits 与 documentation 确实检出。"""
import tempfile
import unittest
from pathlib import Path


class SourceLimitsGateTests(unittest.TestCase):
    def test_flags_function_exceeding_100_lines(self):
        from synodx.interfaces.governance.verification import source_limits
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'synodx').mkdir()
            source = 'def oversized():\n' + '\n'.join('    pass' for _ in range(101)) + '\n'
            (root / 'synodx' / 'oversized.py').write_text(source, encoding='utf-8')
            failures, _targets = source_limits(root)
            self.assertTrue(any('> 100' in message for message in failures))

    def test_cohesive_large_file_with_small_functions_is_clean(self):
        from synodx.interfaces.governance.verification import source_limits
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'synodx').mkdir()
            lines = []
            for index in range(7):
                lines.append(f'def small_{index}():')
                lines.extend('    pass' for _ in range(80))
            source = '\n'.join(lines) + '\n'
            (root / 'synodx' / 'cohesive.py').write_text(source, encoding='utf-8')
            self.assertGreater(len(source.splitlines()), 500)
            failures, targets = source_limits(root)
            self.assertFalse(failures)
            self.assertEqual(targets, [])


class DocumentationGateTests(unittest.TestCase):
    def test_flags_missing_relative_link(self):
        from synodx.interfaces.governance.verification import documentation
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'README.md').write_text(
                '[missing](does-not-exist.md)\n', encoding='utf-8')
            failures, _count = documentation(root)
            self.assertTrue(any('missing link' in message for message in failures))

    def test_ignores_remote_urls_and_existing_targets(self):
        from synodx.interfaces.governance.verification import documentation
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'README.md').write_text(
                '[remote](https://example.com/x)\n[local](present.md)\n', encoding='utf-8')
            (root / 'present.md').write_text('# present\n', encoding='utf-8')
            failures, count = documentation(root)
            self.assertFalse(failures)
            self.assertEqual(count, 1)


if __name__ == '__main__':
    unittest.main()
