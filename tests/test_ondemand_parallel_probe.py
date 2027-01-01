"""Unit tests for on-demand, parallel, pool-capped capability probing."""

import threading
import time
import unittest
from unittest import mock

from synodx.interfaces.governance import arch_layer_catalog
from synodx.orchestration.dispatch import dispatch_probe
from synodx.interfaces.governance.arch_layer_catalog import ARCHITECTURE_LAYERS


def _item(pool, model, tier='verified_readonly_invocation'):
    return {'pool': pool, 'model': model, 'evidence_tier': tier,
            'reason': 'missing', 'now_ts': 1000}


class ArchLayerRegistrationTests(unittest.TestCase):
    def test_new_modules_map_to_expected_layers(self):
        self.assertEqual(ARCHITECTURE_LAYERS[1]['layer_id'],
                         '2_scheduler_quorum_and_config')
        self.assertEqual(ARCHITECTURE_LAYERS[2]['layer_id'],
                         '3_store_fencing_and_wal')
        self.assertEqual(
            arch_layer_catalog.classify_module_name('task_complexity_router'),
            ARCHITECTURE_LAYERS[1]['layer_id'])
        self.assertEqual(
            arch_layer_catalog.classify_module_name('dispatch_analytics'),
            ARCHITECTURE_LAYERS[2]['layer_id'])


class ReadonlyPromptTests(unittest.TestCase):
    def test_prompt_uses_neutral_connectivity_wording(self):
        prompt = dispatch_probe._READONLY_PROMPT
        self.assertIn('PROBE-OK', prompt)
        self.assertIn('Connectivity check', prompt)
        self.assertIn('do not read or modify any files', prompt)
        self.assertNotIn('只读', prompt)


class LedgerLockTests(unittest.TestCase):
    def test_probe_one_records_evidence_under_lock(self):
        observed = []

        def fake_record(project_root, **_kwargs):
            observed.append(dispatch_probe._LEDGER_LOCK.locked())

        item = _item('pool-a', 'model-a')
        readonly_ask = {'modes': ['ask'], 'declared_readonly': True}
        with mock.patch.object(dispatch_probe, 'match_executor_profile',
                               return_value=readonly_ask), \
             mock.patch.object(dispatch_probe, 'non_interactive_capability',
                               return_value={'status': 'supported'}), \
             mock.patch.object(dispatch_probe, '_probe_result',
                               return_value=({'ok': True}, {})), \
             mock.patch.object(dispatch_probe, '_semantic_failure', return_value=None), \
             mock.patch.object(dispatch_probe, '_ttl_seconds', return_value=60), \
             mock.patch.object(dispatch_probe, 'record_evidence', side_effect=fake_record):
            result = dispatch_probe.probe_one(
                item, executors=None, project_root='/tmp')

        self.assertTrue(result['ok'])
        self.assertEqual(observed, [True])


class ParallelProbeTests(unittest.TestCase):
    def test_probes_run_concurrently_and_keep_input_order(self):
        items = [_item('pool-a', f'model-{index}') for index in range(4)]

        barrier = threading.Barrier(len(items), timeout=10)
        workers = set()
        lock = threading.Lock()

        def fake_probe(item, **_kwargs):
            with lock:
                workers.add(threading.get_ident())
            barrier.wait()
            return {'ok': True, 'tag': item['model']}

        with mock.patch.object(dispatch_probe, 'probe_one', side_effect=fake_probe):
            rows = dispatch_probe.probe_items(
                items, executors=None, project_root='/tmp', max_workers=4)

        self.assertFalse(barrier.broken)
        self.assertEqual(len(workers), len(items))
        self.assertEqual([row['tag'] for row in rows],
                         [item['model'] for item in items])

    def test_max_workers_one_runs_sequentially(self):
        items = [_item('pool-a', 'model-0'), _item('pool-a', 'model-1')]
        active = {'now': 0, 'peak': 0}
        guard = threading.Lock()

        def fake_probe(item, **_kwargs):
            with guard:
                active['now'] += 1
                active['peak'] = max(active['peak'], active['now'])
            time.sleep(0.02)
            with guard:
                active['now'] -= 1
            return {'ok': True, 'tag': item['model']}

        with mock.patch.object(dispatch_probe, 'probe_one', side_effect=fake_probe):
            rows = dispatch_probe.probe_items(
                items, executors=None, project_root='/tmp', max_workers=1)

        self.assertEqual(active['peak'], 1)
        self.assertEqual([row['tag'] for row in rows], ['model-0', 'model-1'])

    def test_per_pool_semaphore_caps_concurrency(self):
        items = [
            _item('pool-serial', 's0'), _item('pool-serial', 's1'),
            _item('pool-parallel', 'p0'), _item('pool-parallel', 'p1'),
        ]
        active, guard = {'serial': 0, 'parallel': 0,
                         'peak_serial': 0, 'peak_parallel': 0}, threading.Lock()

        def fake_probe(item, **_kwargs):
            key = 'serial' if item['pool'] == 'pool-serial' else 'parallel'
            with guard:
                active[key] += 1
                active['peak_' + key] = max(active['peak_' + key], active[key])
            time.sleep(0.12)
            with guard:
                active[key] -= 1
            return {'ok': True, 'tag': item['model']}

        with mock.patch.object(dispatch_probe, 'probe_one', side_effect=fake_probe):
            rows = dispatch_probe.probe_items(
                items, executors=None, project_root='/tmp', max_workers=4,
                pool_concurrency_limits={'pool-serial': 1})

        self.assertEqual([row['tag'] for row in rows], ['s0', 's1', 'p0', 'p1'])
        self.assertEqual(active['peak_serial'], 1)
        self.assertGreaterEqual(active['peak_parallel'], 2)

    def test_pool_without_explicit_limit_defaults_to_max_workers(self):
        items = [_item('pool-a', 'a0'), _item('pool-a', 'a1')]
        active, guard = {'now': 0, 'peak': 0}, threading.Lock()

        def fake_probe(item, **_kwargs):
            with guard:
                active['now'] += 1
                active['peak'] = max(active['peak'], active['now'])
            time.sleep(0.08)
            with guard:
                active['now'] -= 1
            return {'ok': True, 'tag': item['model']}

        with mock.patch.object(dispatch_probe, 'probe_one', side_effect=fake_probe):
            dispatch_probe.probe_items(
                items, executors=None, project_root='/tmp', max_workers=4,
                pool_concurrency_limits={})

        self.assertEqual(active['peak'], 2)

    def test_failing_probe_does_not_abort_batch(self):
        items = [_item('pool-a', f'model-{index}') for index in range(3)]

        def fake_probe(item, **_kwargs):
            if item['model'] == 'model-1':
                raise RuntimeError('boom')
            return {'ok': True, 'tag': item['model']}

        with mock.patch.object(dispatch_probe, 'probe_one', side_effect=fake_probe):
            rows = dispatch_probe.probe_items(
                items, executors=None, project_root='/tmp', max_workers=3)

        self.assertEqual(len(rows), 3)
        self.assertEqual([row['tag'] for row in rows if row['ok']],
                         ['model-0', 'model-2'])
        self.assertFalse(rows[1]['ok'])
        self.assertIn('boom', rows[1]['failure_reason'])


if __name__ == '__main__':
    unittest.main()
