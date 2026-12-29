"""Tests for config-driven live model probing."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.evidence.capability_evidence_catalog_cache import global_catalog_cache_path, load_catalog_cache, save_catalog_cache
from synodx.runtime.discovery import runtime_model_probe
from synodx.runtime.discovery.runtime_model_probe import load_probe_specs, probe_all_pools, probe_pool, read_cached_probe_models

_PY = sys.executable
_KEYS = {'pool', 'status', 'error', 'models', 'default_model', 'probed_at', 'duration_ms'}


def _cmd(code, timeout=20):
    return {'kind': 'command', 'argv': [_PY, '-c', code], 'timeout_sec': timeout}


def _ids(result):
    return [row['model_id'] for row in result['models']]


class RuntimeModelProbeTests(unittest.TestCase):
    def test_lines_regex_label_default_and_ansi(self):
        code = (
            'import sys; w = sys.stdout.write; '
            "w(chr(27) + '[31mmodel: alpha-1 Alpha One' + chr(27) + '[0m\\n'); "
            "w('model: beta-2 Beta Two\\r\\n'); "
            "w('default: beta-2\\n')"
        )
        spec = {
            'pool': 'pool-lines',
            'source': _cmd(code),
            'parse': {
                'kind': 'lines_regex',
                'pattern': r'model:\s+(\S+)\s+(.+)$',
                'label_group': 2,
            },
            'default': {'kind': 'same_output_regex', 'pattern': r'default:\s+(\S+)'},
        }
        result = probe_pool(spec)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['default_model'], 'beta-2')
        self.assertEqual(_ids(result), ['alpha-1', 'beta-2'])
        self.assertEqual(result['models'][0]['label'], 'Alpha One')
        self.assertEqual(result['models'][1]['label'], 'Beta Two')
        self.assertNotIn('\x1b', result['models'][0]['label'])
        self.assertEqual(result['models'][0]['model_source'], 'official')
        self.assertTrue(result['probed_at'].endswith('Z'))
        self.assertIsInstance(result['duration_ms'], int)
        self.assertEqual(set(result), _KEYS)

    def test_delimited_block_excludes_prefixes(self):
        spec = {
            'pool': 'pool-block',
            'source': _cmd("print('Supported: (alpha-1, beta-2, local:gamma)')"),
            'parse': {
                'kind': 'delimited_block',
                'start': 'Supported: (',
                'end': ')',
                'separator': ',',
                'exclude_prefixes': ['local:'],
            },
        }
        result = probe_pool(spec)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(_ids(result), ['alpha-1', 'beta-2'])
        self.assertEqual(result['models'][0]['label'], 'alpha-1')
        self.assertNotIn('local:gamma', _ids(result))

    def test_json_list_where_and_json_file_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog, chosen = root / 'models.json', root / 'chosen.json'
            catalog.write_text(json.dumps({'items': [
                {'id': 'm1', 'name': 'One', 'ok': True},
                {'id': 'm2', 'name': 'Two', 'ok': False},
                {'id': '  ', 'name': 'Blank', 'ok': True},
            ]}), encoding='utf-8')
            chosen.write_text(json.dumps({'selected': 'm1'}), encoding='utf-8')
            spec = {
                'pool': 'pool-json',
                'source': {'kind': 'json_file', 'path': str(catalog)},
                'parse': {
                    'kind': 'json_list', 'list_key': 'items', 'id_key': 'id',
                    'label_key': 'name', 'where': {'ok': True},
                },
                'default': {'kind': 'json_file_key', 'path': str(chosen), 'key': 'selected'},
            }
            result = probe_pool(spec)
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(_ids(result), ['m1'])
            self.assertEqual(result['models'][0]['label'], 'One')
            self.assertEqual(result['default_model'], 'm1')

    def test_text_file_regex_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            note = Path(tmp) / 'note.txt'
            note.write_text('current = zeta-9\n', encoding='utf-8')
            spec = {
                'pool': 'pool-text',
                'source': _cmd("print('model: zeta-9')"),
                'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
                'default': {
                    'kind': 'text_file_regex',
                    'path': str(note),
                    'pattern': r'current = (\S+)',
                },
            }
            result = probe_pool(spec)
            self.assertEqual((result['status'], result['default_model']), ('ok', 'zeta-9'))
            spec['default'] = {
                'kind': 'text_file_regex',
                'path': str(Path(tmp) / 'missing.txt'),
                'pattern': r'(\S+)',
            }
            failed = probe_pool(spec)
            self.assertEqual(failed['status'], 'ok')
            self.assertIsNone(failed['default_model'])

    def test_family_and_tier_rules(self):
        code = "print('model: fast-alpha\\nmodel: slow-beta\\nmodel: plain')"
        spec = {
            'pool': 'pool-rules',
            'source': _cmd(code),
            'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
            'family_rules': [
                {'prefix': 'fast-', 'family': 'swift'},
                {'prefix': 'fast-alpha', 'family': 'late'},
                {'prefix': 'slow-', 'family': 'steady'},
            ],
            'tier_rules': [
                {'contains': 'alpha', 'tier': 'tier_high'},
                {'contains': 'beta', 'tier': 'tier_low'},
            ],
        }
        result = probe_pool(spec)
        rows = {row['model_id']: row for row in result['models']}
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(rows['fast-alpha']['origin_family'], 'swift')
        self.assertEqual(rows['fast-alpha']['capability_tier'], 'tier_high')
        self.assertEqual(rows['slow-beta']['origin_family'], 'steady')
        self.assertEqual(rows['slow-beta']['capability_tier'], 'tier_low')
        self.assertEqual(rows['plain']['origin_family'], 'configured-pool')
        self.assertIsNone(rows['plain']['capability_tier'])
        self.assertEqual(rows['plain']['label'], 'plain')

    def test_unmatched_tier_rules_stay_unknown(self):
        spec = {
            'pool': 'pool-unknown-tier',
            'source': _cmd("print('model: mystery-1\\nmodel: alpha-2')"),
            'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
            'tier_rules': [{'contains': 'alpha', 'tier': 'tier_high'}],
        }
        result = probe_pool(spec)
        rows = {row['model_id']: row for row in result['models']}
        self.assertEqual(result['status'], 'ok')
        self.assertIsNone(rows['mystery-1']['capability_tier'])
        self.assertEqual(rows['alpha-2']['capability_tier'], 'tier_high')

    def test_executable_not_found(self):
        spec = {
            'pool': 'missing-pool',
            'source': {'kind': 'command', 'argv': ['no-such-probe-tool-zz']},
            'parse': {'kind': 'lines_regex', 'pattern': r'(.+)'},
        }
        result = probe_pool(spec)
        self.assertEqual(result['status'], 'executable_not_found')
        self.assertEqual(result['models'], [])

    def test_timeout(self):
        spec = {
            'pool': 'slow-pool',
            'source': _cmd('import time; time.sleep(5)', timeout=1),
            'parse': {'kind': 'lines_regex', 'pattern': r'(.+)'},
        }
        result = probe_pool(spec)
        self.assertEqual(result['status'], 'timeout')
        self.assertEqual(result['models'], [])

    def test_no_models(self):
        spec = {
            'pool': 'empty-pool',
            'source': _cmd("print('nothing here')"),
            'parse': {'kind': 'lines_regex', 'pattern': r'model:(\S+)'},
        }
        result = probe_pool(spec)
        self.assertEqual(result['status'], 'no_models')
        self.assertEqual(result['models'], [])
        self.assertIsNone(result['default_model'])

    def test_load_specs_skips_invalid_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_probe_specs(root), [])
            folder = root / '.git' / 'synodx'
            folder.mkdir(parents=True)
            counter = root / 'hits.txt'
            code = (
                'from pathlib import Path; p = Path(%s); '
                'p.write_text((p.read_text(encoding="utf-8") if p.exists() else "") + "x", encoding="utf-8"); '
                'print("model: only-1")'
            ) % json.dumps(str(counter))
            good = {
                'pool': 'cached',
                'source': _cmd(code),
                'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
            }
            bad = [
                {'pool': '', 'source': {'kind': 'command', 'argv': ['x']}, 'parse': {'kind': 'lines_regex'}},
                {'pool': 'no-source', 'parse': {'kind': 'lines_regex'}},
                {'source': {'kind': 'text_file', 'path': 'a'}, 'parse': {'kind': 'lines_regex'}},
                {'pool': 'no-parse', 'source': {'kind': 'text_file', 'path': 'a'}},
                'bad',
            ]
            payload = {'schema': 'model-probes/1', 'probes': [good, *bad]}
            (folder / 'model-probes.json').write_text(json.dumps(payload), encoding='utf-8')
            loaded = load_probe_specs(root)
            self.assertEqual([item['pool'] for item in loaded], ['cached'])
            first = probe_all_pools(root, force=True)
            second = probe_all_pools(root)
            self.assertEqual(counter.read_text(encoding='utf-8'), 'x')
            self.assertEqual(first['cached']['probed_at'], second['cached']['probed_at'])
            self.assertIs(first, second)
            third = probe_all_pools(root, force=True)
            self.assertEqual(counter.read_text(encoding='utf-8'), 'xx')
            self.assertTrue(third is not first or third['cached']['probed_at'] != first['cached']['probed_at'])

    def test_git_root_ignores_in_tree_probe_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            tracked = root / '.synodx'
            tracked.mkdir()
            payload = {'schema': 'model-probes/1', 'probes': [{
                'pool': 'in-tree',
                'source': {'kind': 'command', 'argv': ['echo']},
                'parse': {'kind': 'lines_regex', 'pattern': r'(.+)'},
            }]}
            (tracked / 'model-probes.json').write_text(json.dumps(payload), encoding='utf-8')
            self.assertEqual(load_probe_specs(root), [])

    def _write_specs(self, folder, payload):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'model-probes.json').write_text(json.dumps(payload), encoding='utf-8')

    def _counting_code(self, counter, emit):
        path = json.dumps(str(counter))
        prefix = (
            'from pathlib import Path\n'
            'p = Path(%s)\n'
            'n = len(p.read_text(encoding="utf-8")) if p.exists() else 0\n'
            'p.write_text((p.read_text(encoding="utf-8") if p.exists() else "")'
            ' + "x", encoding="utf-8")\n'
        ) % path
        return prefix + emit

    def _command_spec(self, pool, counter, emit):
        return {
            'pool': pool,
            'source': _cmd(self._counting_code(counter, emit)),
            'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
        }

    def test_probe_all_pools_retries_empty_command_pool_once_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            counter = root / 'hits.txt'
            spec = self._command_spec(
                'flaky-pool', counter, 'if n:\n    print("model: recovered-1")\n')
            self._write_specs(root / '.git' / 'synodx',
                              {'schema': 'model-probes/1', 'probes': [spec]})
            results = probe_all_pools(root, force=True)
            self.assertEqual(results['flaky-pool']['status'], 'ok')
            self.assertEqual(_ids(results['flaky-pool']), ['recovered-1'])
            self.assertEqual(counter.read_text(encoding='utf-8'), 'xx')

    def test_probe_all_pools_persistent_empty_stays_no_models_without_old_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            counter = root / 'hits.txt'
            spec = self._command_spec('empty-pool', counter, '')
            self._write_specs(root / '.git' / 'synodx',
                              {'schema': 'model-probes/1', 'probes': [spec]})
            save_catalog_cache(root, specs=load_probe_specs(root), results={
                'empty-pool': {'pool': 'empty-pool', 'status': 'ok',
                               'models': [{'model_id': 'stale-1'}]}})
            results = probe_all_pools(root, force=True)
            item = results['empty-pool']
            self.assertEqual(item['status'], 'no_models')
            self.assertEqual(item['models'], [])
            self.assertIsNone(item['default_model'])
            self.assertEqual(counter.read_text(encoding='utf-8'), 'xx')
            with mock.patch.dict(runtime_model_probe._CACHE, {}, clear=True):
                live, stale = read_cached_probe_models(root)
            self.assertEqual(
                (live, stale),
                ({'empty-pool': [{'model_id': 'stale-1'}]}, {}),
            )

    def test_probe_all_pools_retry_only_affects_empty_command_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok_counter, empty_counter, blocked_counter = (
                root / 'ok.txt', root / 'empty.txt', root / 'blocked.txt')
            specs = [
                self._command_spec('ok-pool', ok_counter, 'print("model: healthy-1")'),
                self._command_spec('empty-pool', empty_counter, ''),
                self._command_spec('blocked-pool', blocked_counter,
                                   'print("model: hidden-1")'),
            ]
            self._write_specs(root / '.git' / 'synodx',
                              {'schema': 'model-probes/1', 'probes': specs})
            config = {'pool_gates': {'blocked-pool': {'enabled': False}}}
            results = probe_all_pools(root, force=True, effective_config=config)
            self.assertEqual(results['ok-pool']['status'], 'ok')
            self.assertEqual(results['empty-pool']['status'], 'no_models')
            self.assertNotIn('blocked-pool', results)
            self.assertEqual(ok_counter.read_text(encoding='utf-8'), 'x')
            self.assertEqual(empty_counter.read_text(encoding='utf-8'), 'xx')
            self.assertFalse(blocked_counter.exists())

    def test_read_cached_probe_models_never_launches_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            counter = root / 'hits.txt'
            spec = self._command_spec('cached-pool', counter, 'print("model: cached-1")')
            self._write_specs(root / '.git' / 'synodx',
                              {'schema': 'model-probes/1', 'probes': [spec]})
            with mock.patch.dict(runtime_model_probe._CACHE, {}, clear=True):
                self.assertEqual(read_cached_probe_models(root), ({}, {}))
                self.assertFalse(counter.exists())
            probe_all_pools(root, force=True)
            self.assertEqual(counter.read_text(encoding='utf-8'), 'x')
            with mock.patch.dict(runtime_model_probe._CACHE, {}, clear=True):
                live, stale = read_cached_probe_models(root)
            self.assertEqual([m['model_id'] for m in live['cached-pool']], ['cached-1'])
            self.assertEqual(stale, {})
            self.assertEqual(counter.read_text(encoding='utf-8'), 'x')

    def test_load_specs_merges_fallback_pools_and_fails_closed_on_corrupt_local(self):
        shape = {
            'source': {'kind': 'text_file', 'path': 'x'},
            'parse': {'kind': 'lines_regex', 'pattern': r'(.+)'},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / '.git' / 'synodx' / 'model-probes.json'
            global_path = root / 'global' / 'model-probes.json'
            self._write_specs(local.parent, {'schema': 'model-probes/1', 'probes': [
                {'pool': 'pool-a', 'config': 'local', **shape},
            ]})
            self._write_specs(global_path.parent, {'schema': 'model-probes/1', 'probes': [
                {'pool': 'pool-a', 'config': 'global', **shape},
                {'pool': 'pool-b', 'config': 'global', **shape},
            ]})
            merged = load_probe_specs(root, fallback_paths=(str(global_path),))
            self.assertEqual([(s['pool'], s['config']) for s in merged],
                             [('pool-a', 'local'), ('pool-b', 'global')])
            for bad in ('{not json', json.dumps({'schema': 'model-probes/2', 'probes': []})):
                local.write_text(bad, encoding='utf-8')
                self.assertEqual(load_probe_specs(root, fallback_paths=(str(global_path),)), [])

    def test_sharded_refresh_preserves_other_pool_age(self):
        from synodx.runtime.evidence.capability_evidence_catalog_cache import catalog_cache_path, load_sharded_catalog_cache, save_sharded_catalog_cache
        specs = [{'pool': 'A', 'source': {}}, {'pool': 'B', 'source': {}}]
        results = {'A': {'status': 'ok'}, 'B': {'status': 'ok'}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(save_sharded_catalog_cache(root, specs=specs, results=results, now=100))
            changed = [specs[0], {'pool': 'B', 'source': {'version': 2}}]
            self.assertEqual(load_sharded_catalog_cache(root, specs=changed, ttl_sec=100,
                                                        now=150), {'A': results['A']})
            self.assertTrue(save_sharded_catalog_cache(root, specs=changed,
                                                       results={'B': results['B']}, now=150))
            payload = json.loads(catalog_cache_path(root).read_text(encoding='utf-8'))
            self.assertEqual(payload['pools']['A']['cached_at_epoch'], 100)
            self.assertEqual(payload['pools']['B']['cached_at_epoch'], 150)
            self.assertTrue(save_sharded_catalog_cache(root, specs=changed,
                                                       results={'A': results['A']}, now=200))
            payload = json.loads(catalog_cache_path(root).read_text(encoding='utf-8'))
            self.assertEqual(payload['pools']['A']['cached_at_epoch'], 200)
            self.assertEqual(payload['pools']['B']['cached_at_epoch'], 150)

    def test_global_catalog_cache_shared_across_git_repos(self):
        specs = [{'pool': 'p', 'source': {}, 'parse': {}}]
        changed = [{'pool': 'p', 'source': {}, 'parse': {'kind': 'lines_regex'}}]
        results = {'p': {'status': 'ok'}}
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / 'home'
            repo_a = base / 'repo-a'
            repo_b = base / 'repo-b'
            non_git = base / 'non-git'
            for folder in (home, repo_a / '.git', repo_b / '.git', non_git):
                folder.mkdir(parents=True)
            with mock.patch.dict(os.environ, {'HOME': str(home), 'USERPROFILE': str(home)}):
                self.assertTrue(save_catalog_cache(repo_a, specs=specs,
                                                   results=results, now=1000.0))
                self.assertTrue(global_catalog_cache_path(home).is_file())
                self.assertEqual(load_catalog_cache(repo_b, specs=specs,
                                                    ttl_sec=300, now=1100.0), results)
                self.assertIsNone(load_catalog_cache(repo_b, specs=changed,
                                                     ttl_sec=300, now=1100.0))
                self.assertIsNone(load_catalog_cache(repo_b, specs=specs,
                                                     ttl_sec=300, now=1300.0))
                self.assertIsNone(load_catalog_cache(non_git, specs=specs,
                                                     ttl_sec=300, now=1100.0))
                self.assertTrue(save_catalog_cache(non_git, specs=specs,
                                                   results={'p': {'status': 'local'}},
                                                   now=1200.0))
                self.assertEqual(load_catalog_cache(repo_b, specs=specs,
                                                    ttl_sec=300, now=1250.0), results)

    def test_global_catalog_cache_write_oserror_does_not_fail_local_save(self):
        from synodx.runtime.evidence import capability_evidence_catalog_cache as cache_mod

        specs = [{'pool': 'p', 'source': {}, 'parse': {}}]
        results = {'p': {'status': 'ok'}}
        real_write_json = cache_mod.write_json
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / 'home'
            repo_a = base / 'repo-a'
            home.mkdir()
            (repo_a / '.git').mkdir(parents=True)
            with mock.patch.dict(os.environ, {'HOME': str(home), 'USERPROFILE': str(home)}):
                global_path = global_catalog_cache_path(home)

                def fail_global(path, payload):
                    if path == global_path:
                        raise OSError('disk full')
                    return real_write_json(path, payload)

                with mock.patch.object(cache_mod, 'write_json', side_effect=fail_global):
                    self.assertTrue(save_catalog_cache(repo_a, specs=specs,
                                                       results=results, now=1000.0))
                self.assertEqual(load_catalog_cache(repo_a, specs=specs,
                                                    ttl_sec=300, now=1100.0), results)
