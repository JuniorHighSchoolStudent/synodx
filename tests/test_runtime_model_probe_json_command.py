"""Tests for json_list parsing of noisy command output and dotted list keys."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

from synodx.runtime.discovery.runtime_model_probe import probe_pool

_PY = sys.executable

_NESTED = {
    'type': 'result',
    'result': {
        'models': [
            {'id': 'Fast-Alpha', 'display': 'Alpha'},
            {'id': 'Auto'},
            {'id': 'slow-beta', 'display': 'Beta'},
        ],
    },
}


def _cmd(code):
    return {'kind': 'command', 'argv': [_PY, '-c', code], 'timeout_sec': 20}


def _ids(result):
    return [row['model_id'] for row in result['models']]


class JsonListCommandTests(unittest.TestCase):
    def test_command_logs_to_stderr_nested_dotted_key_and_rules(self):
        code = (
            'import sys\n'
            "sys.stderr.write('INFO probing models\\n')\n"
            "sys.stderr.write('DEBUG payload {not json}\\n')\n"
            'sys.stdout.write(%r + "\\n")\n' % json.dumps(_NESTED)
        )
        spec = {
            'pool': 'command-json',
            'source': _cmd(code),
            'parse': {
                'kind': 'json_list', 'list_key': 'result.models', 'id_key': 'id',
                'label_key': 'display', 'exclude_ids': ['Auto'],
            },
            'family_rules': [{'prefix': 'FAST-', 'family': 'swift'}],
            'tier_rules': [{'contains': 'ALPHA', 'tier': 'tier_high'}],
        }
        result = probe_pool(spec)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(_ids(result), ['Fast-Alpha', 'slow-beta'])
        rows = {row['model_id']: row for row in result['models']}
        self.assertEqual(rows['Fast-Alpha']['label'], 'Alpha')
        self.assertEqual(rows['Fast-Alpha']['origin_family'], 'swift')
        self.assertEqual(rows['Fast-Alpha']['capability_tier'], 'tier_high')
        self.assertEqual(rows['slow-beta']['origin_family'], 'configured-pool')
        self.assertIsNone(rows['slow-beta']['capability_tier'])

    def test_json_file_single_level_key_still_compatible(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'models.json'
            path.write_text(json.dumps({'models': [
                {'id': 'm1', 'name': 'One'},
                {'id': 'm2'},
            ]}), encoding='utf-8')
            spec = {
                'pool': 'plain-json',
                'source': {'kind': 'json_file', 'path': str(path)},
                'parse': {'kind': 'json_list', 'list_key': 'models', 'id_key': 'id', 'label_key': 'name'},
            }
            result = probe_pool(spec)
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(_ids(result), ['m1', 'm2'])
            self.assertEqual(result['models'][0]['label'], 'One')
            self.assertEqual(result['models'][1]['label'], 'm2')

    def test_non_json_command_output_fails_closed(self):
        spec = {
            'pool': 'junk-command',
            'source': _cmd("print('no json objects here')"),
            'parse': {'kind': 'json_list', 'list_key': 'models'},
        }
        result = probe_pool(spec)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['models'], [])
        self.assertTrue(result['error'])

    def test_text_file_with_json_list_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'models.json'
            path.write_text(json.dumps({'models': [{'id': 'm1'}]}), encoding='utf-8')
            spec = {
                'pool': 'text-json',
                'source': {'kind': 'text_file', 'path': str(path)},
                'parse': {'kind': 'json_list', 'list_key': 'models'},
            }
            result = probe_pool(spec)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['models'], [])


if __name__ == '__main__':
    unittest.main()
