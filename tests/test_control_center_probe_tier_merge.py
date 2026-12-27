"""Regression: live probes must not erase catalog ``capability_tier``."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.interfaces.dashboard import dashboard_control_center_routes as routes
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.policy.routing.user_selection_policy import ALL_TIERS, validate_selection_policy


def _catalog_row(**overrides):
    row = {'pool': 'pool-a', 'model_id': 'model-a', 'runtime': 'pool-a',
           'origin_family': 'fam-a', 'capability_tier': 'tier_s1',
           'model_source': 'official', 'available': True}
    row.update(overrides)
    return row


class ProbeTierMergeTests(unittest.TestCase):
    def _merged(self, model_id, probe_model, models=None):
        probes = {'pool-a': {'status': 'ok', 'models': [probe_model]}}
        rows, _public = routes._apply_probes(
            models if models is not None else [_catalog_row()], probes)
        return next(row for row in rows if row['model_id'] == model_id)

    def test_live_probe_backfills_catalog_tier(self):
        row = self._merged('model-a', {'model_id': 'model-a', 'label': 'A'})
        self.assertEqual((row['source'], row['capability_tier']), ('live_probe', 'tier_s1'))
        self.assertEqual((row['origin_family'], row['model_source']), ('fam-a', 'official'))

    def test_live_probe_tier_takes_precedence(self):
        row = self._merged('model-a', {'model_id': 'model-a', 'capability_tier': 'tier_e1'})
        self.assertEqual(row['capability_tier'], 'tier_e1')

    def test_unknown_tier_is_backfilled_from_catalog(self):
        row = self._merged('model-a', {'model_id': 'model-a', 'capability_tier': 'unknown'})
        self.assertEqual(row['capability_tier'], 'tier_s1')

    def test_unmatched_model_keeps_unknown_tier(self):
        row = self._merged('model-new', {'model_id': 'model-new'})
        self.assertIsNone(row['capability_tier'])
        self.assertEqual(row['origin_family'], 'configured-pool')


    def test_unknown_probe_tier_falls_back_or_becomes_none(self):
        self.assertNotIn('tier_zzz', ALL_TIERS)
        row = self._merged('model-a', {'model_id': 'model-a', 'capability_tier': 'tier_zzz'})
        self.assertEqual(row['capability_tier'], 'tier_s1')
        orphan = self._merged(
            'model-new', {'model_id': 'model-new', 'capability_tier': 'tier_zzz'})
        self.assertIsNone(orphan['capability_tier'])


class ScanToSeatsEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        folder = self.root / '.git' / 'synodx'
        folder.mkdir(parents=True)
        (folder / 'discovered-models.json').write_text(json.dumps({'models': [
            {'pool': 'pool-a', 'model_id': 'model-exec', 'origin_family': 'fam-a',
             'capability_tier': 'tier_e2', 'model_source': 'official'}]}), encoding='utf-8')

    def _scan(self):
        probes = {'pool-a': {'status': 'ok', 'models': [
            {'model_id': 'model-exec', 'label': 'Exec'}]}}
        with patch.object(routes, 'probe_all_pools', return_value=probes):
            return routes.run_control_center_scan(
                self.root, effective_config={'pool_gates': {}})

    def _select(self, models):
        return select_seats(
            self.root, models=models, selection_policy=validate_selection_policy(None),
            executors=[{'pool': 'pool-a', 'model_id': 'model-exec',
                        'modes': ['work']}],
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=1100,
            quota_evidence={('pool-a', 'model-exec'):
                            {'quota_exhausted': False, 'credit_multiplier': 0.8}},
            prober=lambda items, **_: [])

    def test_scanned_tier_survives_probe_into_seat_selection(self):
        scan = self._scan()
        row = next(item for item in scan['models'] if item['model_id'] == 'model-exec')
        self.assertEqual((row['source'], row['capability_tier']), ('live_probe', 'tier_e2'))
        record_evidence(self.root, pool='pool-a', model='model-exec',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=500)
        result = self._select(scan['models'])
        self.assertEqual(result['skipped']['tier_unknown'], [])
        self.assertTrue(result['ok'])
        self.assertEqual(result['exec_seats'][0]['model'], 'model-exec')

    def test_probe_only_tierless_rows_still_hold_as_regression(self):
        stale = [{'pool': 'pool-a', 'model_id': 'model-exec', 'origin_family': 'fam-a',
                  'capability_tier': None, 'model_source': 'official', 'available': True}]
        record_evidence(self.root, pool='pool-a', model='model-exec',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=500)
        result = self._select(stale)
        self.assertFalse(result['ok'])
        self.assertEqual(result['skipped']['tier_unknown'],
                         [{'pool': 'pool-a', 'model': 'model-exec', 'probed_tier': None}])


if __name__ == '__main__':
    unittest.main()
