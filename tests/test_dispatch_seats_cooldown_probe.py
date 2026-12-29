"""Unit tests for seat cooldown avoidance and on-demand probe filtering."""

import tempfile
import unittest
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_NOW = 12345
_AUDIT_TIERS = {'tier_s1', 'tier_s', 'tier_s2'}


def _model(pool, model, family, tier):
    return {'pool': pool, 'model_id': model, 'runtime': pool,
            'origin_family': family, 'capability_tier': tier}


def _executors(models):
    return [{'pool': m['pool'], 'model_id': m['model_id'], 'modes': ['ask', 'work'],
             'argv_template': ['run'], 'stdin_mode': 'prompt',
             'declared_readonly': m['capability_tier'] in _AUDIT_TIERS} for m in models]


def _quota(models):
    return {(m['pool'], m['model_id']): {'quota_exhausted': False,
                                         'credit_multiplier': 0.5} for m in models}


class CooldownProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _select(self, models, *, exec_roles=('EXEC-E2',), audit_roles=(),
                author_families=(), prober=None, active_cooldowns=None,
                ondemand_probe=True, probe_max_workers=4, pool_concurrency_limits=None,
                advisory_seats_enabled=None):
        kwargs = {'prober': prober} if prober is not None else {}
        if advisory_seats_enabled is not None:
            kwargs['advisory_seats_enabled'] = advisory_seats_enabled
        return select_seats(
            self.root, models=models, selection_policy=validate_selection_policy(None),
            executors=_executors(models), exec_roles=exec_roles, audit_roles=audit_roles,
            author_families=author_families, now_ts=_NOW, quota_evidence=_quota(models),
            active_cooldowns=active_cooldowns, ondemand_probe=ondemand_probe,
            probe_max_workers=probe_max_workers,
            pool_concurrency_limits=pool_concurrency_limits, **kwargs)

    @staticmethod
    def _recording_prober(calls):
        def prober(items, **_kwargs):
            calls.extend((item['pool'], item['model'], item['evidence_tier']) for item in items)
            return [{'pool': item['pool'], 'model': item['model'],
                     'evidence_tier': item['evidence_tier'], 'ok': True} for item in items]
        return prober

    def _seed(self, pool, model, tier, *, now_ts=None, ttl=1000):
        record_evidence(self.root, pool=pool, model=model, evidence_tier=tier,
                        now_ts=_NOW - 100 if now_ts is None else now_ts, ttl_seconds=ttl)

    def test_cooldown_model_skipped_with_visible_reason_and_healthy_fallback(self):
        cooled = _model('pool-cooled', 'model-cooled', 'fam-cooled', 'tier_e2')
        healthy = [_model('pool-h1', 'model-h1', 'fam-h1', 'tier_e2'),
                   _model('pool-h2', 'model-h2', 'fam-h2', 'tier_e2')]
        for model in healthy:
            self._seed(model['pool'], model['model_id'], 'verified_isolated_write')
        cooldowns = {('pool-cooled', 'model-cooled'): {
            'cooldown_until': _NOW + 120, 'cooldown_reason': 'timeout',
            'remaining_sec': 120}}
        result = self._select([cooled, *healthy], active_cooldowns=cooldowns)
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertIn({'pool': 'pool-cooled', 'model': 'model-cooled',
                       'reason': 'model_in_cooldown:timeout:120s',
                       'cooldown_until': _NOW + 120, 'remaining_sec': 120},
                      result['skipped']['cooldown'])
        self.assertIn(result['exec_seats'][0]['model'], ('model-h1', 'model-h2'))

    def test_ondemand_probe_filters_tainted_audit_and_low_rank_exec(self):
        models = [
            _model('pool-e2', 'model-e2', 'fam-e2', 'tier_e2'),
            _model('pool-e3', 'model-e3', 'fam-e3', 'tier_e3'),
            _model('pool-audit-t', 'model-audit-t', 'fam-tainted', 'tier_s1'),
            _model('pool-audit-t2', 'model-audit-t2', 'fam-tainted', 'tier_s2'),
            _model('pool-audit-c', 'model-audit-c', 'fam-clean', 'tier_s1'),
        ]
        calls = []
        self._select(models, exec_roles=('EXEC-E2',), audit_roles=('SUP-1',),
                     author_families={'fam-tainted'}, prober=self._recording_prober(calls),
                     advisory_seats_enabled=False)
        probed = {(pool, model) for pool, model, _tier in calls}
        self.assertIn(('pool-e2', 'model-e2'), probed)
        self.assertIn(('pool-audit-c', 'model-audit-c'), probed)
        self.assertNotIn(('pool-e3', 'model-e3'), probed)
        self.assertNotIn(('pool-audit-t', 'model-audit-t'), probed)
        self.assertNotIn(('pool-audit-t2', 'model-audit-t2'), probed)

        adv_calls = []
        self._select(models, exec_roles=('EXEC-E2',), audit_roles=('SUP-1',),
                     author_families={'fam-tainted'}, prober=self._recording_prober(adv_calls),
                     advisory_seats_enabled=True)
        adv_probed = {(pool, model) for pool, model, _tier in adv_calls}
        self.assertIn(('pool-audit-t', 'model-audit-t'), adv_probed)
        self.assertNotIn(('pool-audit-t2', 'model-audit-t2'), adv_probed)

    def test_sufficient_evidence_avoids_probing_surplus_expired_models(self):
        models = [
            _model('pool-v1', 'model-v1', 'fam-v1', 'tier_e2'),
            _model('pool-v2', 'model-v2', 'fam-v2', 'tier_e2'),
            _model('pool-exp', 'model-exp', 'fam-exp', 'tier_e2'),
        ]
        for model in models[:2]:
            self._seed(model['pool'], model['model_id'], 'verified_isolated_write')
        self._seed('pool-exp', 'model-exp', 'verified_isolated_write',
                   now_ts=_NOW - 2000, ttl=1000)
        calls = []
        result = self._select(models, prober=self._recording_prober(calls))
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual(calls, [])
        self.assertIn(result['exec_seats'][0]['model'], ('model-v1', 'model-v2'))

    def test_parallel_options_forwarded_only_to_accepting_probers(self):
        models = [_model('pool-e2', 'model-e2', 'fam-e2', 'tier_e2')]
        modern_seen = []

        def modern(items, *, executors, project_root, evidence_policy, ttl_seconds,
                   max_workers=None, pool_concurrency_limits=None):
            modern_seen.append((max_workers, pool_concurrency_limits))
            return []

        limits = {'pool-e2': 2}
        self._select(models, prober=modern, probe_max_workers=7,
                     pool_concurrency_limits=limits)
        self.assertEqual(modern_seen, [(7, limits)])

        def legacy(items, *, executors, project_root, evidence_policy, ttl_seconds):
            return []

        self._select(models, prober=legacy, probe_max_workers=7,
                     pool_concurrency_limits=limits)


if __name__ == '__main__':
    unittest.main()
