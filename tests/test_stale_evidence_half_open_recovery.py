"""Tests for stale half-open recovery, unified hard-fault pre-filter, and leases."""

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from synodx.orchestration.dispatch import dispatch_seats as seats
from synodx.runtime.evidence.capability_evidence_ledger import mark_stale, plan_retests, read_merged_evidence_rows, read_valid_evidence, record_evidence
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy
from synodx.orchestration.dispatch import seat_coverage_probes as probes_mod
from synodx.orchestration.dispatch import seat_probe_cooldown as cooldown_mod
from synodx.orchestration.dispatch import seat_probe_simulation as sim_mod
from synodx.storage.ledgers.store_project_capability_matrix import load_project_capability_matrix, record_project_model_cooldown, record_project_pool_dispatch, release_stale_half_open, save_synced_project_matrix, try_claim_stale_half_open
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_WRITE = 'verified_isolated_write'
_READONLY = 'verified_readonly_invocation'


def _model_row(pool, model, family, tier='tier_e2'):
    return {
        'pool': pool, 'model_id': model, 'runtime': pool,
        'origin_family': family, 'capability_tier': tier,
        'available': True, 'model_source': 'official',
    }


def _executor_row(pool, model, *, argv_suffix='v1'):
    return {
        'pool': pool, 'model_id': model,
        'modes': ['work', 'ask'], 'declared_readonly': False,
        'argv_template': [sys.executable, '-c', f'print("{argv_suffix}")'],
        'stdin_mode': 'prompt',
    }


def _selection_free_first():
    return validate_selection_policy({'cost_balance_mode': 'free_first_weighted'})


def _expected_fp(executors, pool, model, tier=_WRITE):
    from synodx.orchestration.dispatch.seat_catalog_and_targets import _expected_fingerprints
    wanted = [{
        'pool': pool, 'model': model, 'evidence_tier': tier,
        'kind': 'exec' if tier == _WRITE else 'audit',
    }]
    fps, _conflicts = _expected_fingerprints(wanted, executors, None)
    entry = (fps or {}).get((pool, model, tier))
    return entry.get('fingerprint') if isinstance(entry, dict) else entry


class HalfOpenLeaseStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_claim_expiry_ownership_and_preservation_across_mutations(self):
        cid1 = try_claim_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint='fp-1', now_ts=1000, lease_sec=300)
        self.assertTrue(isinstance(cid1, str) and bool(cid1))
        self.assertIsNone(try_claim_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint='fp-1', now_ts=1299, lease_sec=300))

        # Other matrix mutations must preserve half_open_leases.
        record_project_model_cooldown(
            self.root, 'pool-b', 'model-paid', reason='timeout', now_ts=1010)
        record_project_pool_dispatch(
            self.root, exec_pools=['pool-b'], now_ts=1015, attempt_id='att-1')
        save_synced_project_matrix(
            self.root, project_id='proj-1', config_digest='dig-1',
            pools={'pool-a': {'usage_weight': 1.0}}, models={}, now_ts=1020)
        doc = load_project_capability_matrix(self.root)
        self.assertEqual(len(doc['half_open_leases']), 1)

        # Wrong claim_id cannot release; matching claim_id releases.
        self.assertFalse(release_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint='fp-1', claim_id='wrong-id'))
        self.assertTrue(release_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint='fp-1', claim_id=cid1))
        self.assertEqual(load_project_capability_matrix(self.root)['half_open_leases'], {})

        # Lease expiry allows fresh acquisition.
        cid2 = try_claim_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint='fp-1', now_ts=2000, lease_sec=300)
        self.assertIsNotNone(cid2)
        cid3 = try_claim_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint='fp-1', now_ts=2300, lease_sec=300)
        self.assertIsNotNone(cid3)
        self.assertNotEqual(cid2, cid3)


class UnifiedHardFaultPreFilterTests(unittest.TestCase):
    """Covers AC-P0-03: P1, half-open, eager P2/P3, and cross-source fp matrix."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _run_select(self, *, models, executors, quota, now_ts,
                    eager_background_probe=False, refresh_stale=False,
                    exec_roles=('EXEC-E2',), audit_roles=(),
                    evidence_policy=None, package_kwargs=None):
        probed_items = []

        def prober(items, **_kw):
            probed_items.extend(items)
            for item in items:
                fp = _expected_fp(
                    executors, item['pool'], item['model'], item['evidence_tier'])
                record_evidence(
                    self.root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=now_ts,
                    ttl_seconds=3600, executor_fingerprint=fp)
            return [{
                'pool': i['pool'], 'model': i['model'],
                'evidence_tier': i['evidence_tier'], 'ok': True,
                'failure_reason': None,
            } for i in items]

        kwargs = {
            'models': models, 'selection_policy': _selection_free_first(),
            'executors': executors, 'exec_roles': exec_roles,
            'audit_roles': audit_roles, 'now_ts': now_ts,
            'quota_evidence': quota, 'prober': prober,
            'pool_coverage_probe': True, 'probe_budget': 8,
            'eager_background_probe': eager_background_probe,
            'refresh_stale': refresh_stale,
            'evidence_policy': evidence_policy,
        }
        if package_kwargs:
            kwargs.update(package_kwargs)
        result = seats.select_seats(self.root, **kwargs)
        return result, probed_items

    def test_hard_fault_blocked_across_p1_half_open_and_eager_unless_refresh_stale(self):
        models = [_model_row('pool-a', 'model-free', 'fam-a')]
        executors = [_executor_row('pool-a', 'model-free', argv_suffix='v1')]
        fp = _expected_fp(executors, 'pool-a', 'model-free')
        quota = {('pool-a', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0}}
        record_evidence(self.root, pool='pool-a', model='model-free',
                        evidence_tier=_WRITE, now_ts=1000, ttl_seconds=3600,
                        executor_fingerprint=fp)
        mark_stale(self.root, pool='pool-a', model='model-free',
                   reason='failure:auth_failed', now_ts=1100)

        # P1 gap (no other valid candidate): hard fault must NOT probe (0 probes).
        for eager in (False, True):
            with self.subTest(eager=eager):
                res, probed = self._run_select(
                    models=models, executors=executors, quota=quota,
                    now_ts=1500, eager_background_probe=eager)
                self.assertFalse(res['ok'])
                self.assertEqual(probed, [])

        # refresh_stale=True explicitly bypasses the gate and recovers.
        res, probed = self._run_select(
            models=models, executors=executors, quota=quota,
            now_ts=1500, refresh_stale=True)
        self.assertTrue(res['ok'])
        self.assertEqual(len(probed), 1)
        self.assertEqual(probed[0]['pool'], 'pool-a')

    def test_cross_source_fingerprint_truth_table_and_missing_fp(self):
        models = [_model_row('pool-a', 'model-free', 'fam-a')]
        executors_v1 = [_executor_row('pool-a', 'model-free', argv_suffix='v1')]
        executors_v2 = [_executor_row('pool-a', 'model-free', argv_suffix='v2')]
        fp1 = _expected_fp(executors_v1, 'pool-a', 'model-free')
        fp2 = _expected_fp(executors_v2, 'pool-a', 'model-free')
        self.assertNotEqual(fp1, fp2)
        quota = {('pool-a', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0}}

        cases = [
            # (name, row_reason, row_fp, cd_fp, cd_quarantine, cur_exec, expect_probe)
            ('quarantined_same_fp_soft_ev', 'failure:exit_2', fp1, fp1, True, executors_v1, False),
            ('cd_fp_changed_ev_hard_same_fp', 'failure:401', fp2, fp1, True, executors_v2, False),
            ('cd_quarantined_same_fp_ev_fp_changed', 'failure:401', fp1, fp2, True, executors_v2, False),
            ('both_fp_changed_recovers', 'failure:401', fp1, fp1, True, executors_v2, True),
            ('missing_row_fp_no_cd_change_blocked', 'failure:auth_failed', None, None, False, executors_v2, False),
            ('missing_row_fp_cd_fp_changed_allowed', 'failure:auth_failed', None, fp1, True, executors_v2, True),
        ]
        for name, reason, row_fp, cd_fp, cd_q, cur_exec, expect_probe in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as sub:
                    self.root = Path(sub)
                    record_evidence(
                        self.root, pool='pool-a', model='model-free',
                        evidence_tier=_WRITE, now_ts=1000, ttl_seconds=3600,
                        executor_fingerprint=row_fp)
                    mark_stale(self.root, pool='pool-a', model='model-free',
                               reason=reason, now_ts=1100)
                    if cd_q:
                        record_project_model_cooldown(
                            self.root, 'pool-a', 'model-free',
                            reason='probe_failed', now_ts=1100,
                            evidence_tier=_WRITE, fingerprint=cd_fp,
                            quarantine=True)
                    res, probed = self._run_select(
                        models=models, executors=cur_exec, quota=quota,
                        now_ts=1500, eager_background_probe=False)
                    self.assertEqual(bool(probed), expect_probe, name)
                    self.assertEqual(res['ok'], expect_probe, name)

    def test_soft_stale_p1_recovers_immediately_without_duplicate_half_open(self):
        models = [
            _model_row('pool-a', 'model-free', 'fam-a'),
            _model_row('pool-b', 'model-free-2', 'fam-b'),
        ]
        executors = [
            _executor_row('pool-a', 'model-free', argv_suffix='v1'),
            _executor_row('pool-b', 'model-free-2', argv_suffix='v1'),
        ]
        quota = {
            ('pool-a', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-b', 'model-free-2'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        for p, m in (('pool-a', 'model-free'), ('pool-b', 'model-free-2')):
            record_evidence(self.root, pool=p, model=m, evidence_tier=_WRITE,
                            now_ts=1000, ttl_seconds=3600)
            mark_stale(self.root, pool=p, model=m, reason='failure:exit_2', now_ts=1100)
        # Only 10s elapsed (< 300s), base has 0 valid candidates -> P1 probes immediately
        # and increments half_open_used so no second half-open probe runs.
        res, probed = self._run_select(
            models=models, executors=executors, quota=quota,
            now_ts=1110, eager_background_probe=False)
        self.assertTrue(res['ok'])
        self.assertEqual(len(probed), 1)
        self.assertEqual(res['probe_budget']['half_open_used'], 1)


class StaleHalfOpenRecoveryE2ETests(unittest.TestCase):
    """Covers AC-P0-04: real select_seats, cooldown, scope, cost, concurrency, zero-leak."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _setup_free_stale_and_paid_valid(self, *, stale_ts=1000, reason='failure:exit_2', root=None):
        root = self.root if root is None else root
        models = [
            _model_row('pool-a', 'model-free', 'fam-a'),
            _model_row('pool-b', 'model-paid', 'fam-b'),
        ]
        executors = [
            _executor_row('pool-a', 'model-free', argv_suffix='free-v1'),
            _executor_row('pool-b', 'model-paid', argv_suffix='paid-v1'),
        ]
        quota = {
            ('pool-a', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-b', 'model-paid'): {'quota_exhausted': False, 'credit_multiplier': 0.5},
        }
        fp_a = _expected_fp(executors, 'pool-a', 'model-free')
        fp_b = _expected_fp(executors, 'pool-b', 'model-paid')
        record_evidence(root, pool='pool-a', model='model-free',
                        evidence_tier=_WRITE, now_ts=900, ttl_seconds=3600,
                        executor_fingerprint=fp_a)
        mark_stale(root, pool='pool-a', model='model-free',
                   reason=reason, now_ts=stale_ts)
        record_evidence(root, pool='pool-b', model='model-paid',
                        evidence_tier=_WRITE, now_ts=900, ttl_seconds=3600,
                        executor_fingerprint=fp_b)
        return models, executors, quota

    def _recording_prober(self, root, executors, planned):
        def prober(items, **_kw):
            planned.extend(items)
            for item in items:
                fp = _expected_fp(
                    executors, item['pool'], item['model'], item['evidence_tier'])
                record_evidence(
                    root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                    ttl_seconds=3600, executor_fingerprint=fp)
            return [{
                'pool': i['pool'], 'model': i['model'],
                'evidence_tier': i['evidence_tier'], 'ok': True,
                'failure_reason': None,
            } for i in items]
        return prober

    def _run_eager_select(self, root, models, executors, quota, prober, *,
                          now_ts, explicit_now_ts=False, probe_budget=4,
                          probe_budget_state=None, refresh_stale=False):
        return seats.select_seats(
            root, models=models, selection_policy=_selection_free_first(),
            executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=now_ts, explicit_now_ts=explicit_now_ts,
            quota_evidence=quota, prober=prober,
            pool_coverage_probe=True, probe_budget=probe_budget,
            probe_budget_state=probe_budget_state,
            eager_background_probe=True, refresh_stale=refresh_stale)

    def test_cooldown_299s_skips_and_300s_recovers_free_pool(self):
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=1000)
        planned = []

        def prober(items, **_kw):
            planned.extend(items)
            for item in items:
                fp = _expected_fp(
                    executors, item['pool'], item['model'], item['evidence_tier'])
                record_evidence(
                    self.root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                    ttl_seconds=3600, executor_fingerprint=fp)
            return [{
                'pool': i['pool'], 'model': i['model'],
                'evidence_tier': i['evidence_tier'], 'ok': True,
                'failure_reason': None,
            } for i in items]

        # At 1299 (299s): skip half-open, keep paid pool.
        res_299 = seats.select_seats(
            self.root, models=models, selection_policy=_selection_free_first(),
            executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=1299, quota_evidence=quota, prober=prober,
            pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False)
        self.assertTrue(res_299['ok'])
        self.assertEqual(planned, [])
        self.assertEqual(res_299['exec_seats'][0]['pool'], 'pool-b')
        self.assertEqual(res_299['probe_budget']['half_open_used'], 0)

        # Verify plan_retests still reports stale before 300s recovery.
        retests = plan_retests(
            self.root, [('pool-a', 'model-free', _WRITE)], now_ts=1299)
        self.assertEqual([r['reason'] for r in retests], ['stale'])

        # At 1300 (300s): half-open probes pool-a/model-free and recovers it.
        res_300 = seats.select_seats(
            self.root, models=models, selection_policy=_selection_free_first(),
            executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=1300, quota_evidence=quota, prober=prober,
            pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False)
        self.assertTrue(res_300['ok'])
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]['pool'], 'pool-a')
        self.assertEqual(res_300['exec_seats'][0]['pool'], 'pool-a')
        self.assertEqual(res_300['probe_budget']['half_open_used'], 1)
        self.assertIn(('pool-a', 'model-free', _WRITE),
                      read_valid_evidence(self.root, now_ts=1301))

    def test_historical_fp_cooldown_does_not_bypass_current_soft_stale_cooldown(self):
        models = [
            _model_row('pool-a', 'model-free', 'fam-a'),
            _model_row('pool-b', 'model-paid', 'fam-b'),
        ]
        old_executors = [_executor_row('pool-a', 'model-free', argv_suffix='free-v0')]
        executors = [
            _executor_row('pool-a', 'model-free', argv_suffix='free-v1'),
            _executor_row('pool-b', 'model-paid', argv_suffix='paid-v1'),
        ]
        fp_old = _expected_fp(old_executors, 'pool-a', 'model-free')
        fp_cur = _expected_fp(executors, 'pool-a', 'model-free')
        self.assertNotEqual(fp_old, fp_cur)
        quota = {
            ('pool-a', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-b', 'model-paid'): {'quota_exhausted': False, 'credit_multiplier': 0.5},
        }
        record_project_model_cooldown(
            self.root, 'pool-a', 'model-free', reason='probe_failed',
            now_ts=1100, evidence_tier=_WRITE, fingerprint=fp_old,
            quarantine=True)
        record_evidence(self.root, pool='pool-a', model='model-free',
                        evidence_tier=_WRITE, now_ts=900, ttl_seconds=3600,
                        executor_fingerprint=fp_cur)
        mark_stale(self.root, pool='pool-a', model='model-free',
                   reason='failure:empty_reply', now_ts=2000)
        record_evidence(self.root, pool='pool-b', model='model-paid',
                        evidence_tier=_WRITE, now_ts=900, ttl_seconds=3600,
                        executor_fingerprint=_expected_fp(
                            executors, 'pool-b', 'model-paid'))
        planned = []

        def prober(items, **_kw):
            planned.extend(items)
            for item in items:
                fp = _expected_fp(
                    executors, item['pool'], item['model'], item['evidence_tier'])
                record_evidence(
                    self.root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                    ttl_seconds=3600, executor_fingerprint=fp)
            return [{
                'pool': i['pool'], 'model': i['model'],
                'evidence_tier': i['evidence_tier'], 'ok': True,
                'failure_reason': None,
            } for i in items]

        for now_ts in (2001, 2299):
            with self.subTest(now_ts=now_ts):
                res = seats.select_seats(
                    self.root, models=models, selection_policy=_selection_free_first(),
                    executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
                    now_ts=now_ts, quota_evidence=quota, prober=prober,
                    pool_coverage_probe=True, probe_budget=4,
                    eager_background_probe=False)
                self.assertTrue(res['ok'])
                self.assertEqual(planned, [])
                self.assertEqual(res['exec_seats'][0]['pool'], 'pool-b')
                self.assertEqual(res['probe_budget']['half_open_used'], 0)
        res_300 = seats.select_seats(
            self.root, models=models, selection_policy=_selection_free_first(),
            executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=2300, quota_evidence=quota, prober=prober,
            pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False)
        self.assertTrue(res_300['ok'])
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]['pool'], 'pool-a')
        self.assertEqual(res_300['exec_seats'][0]['pool'], 'pool-a')
        self.assertEqual(res_300['probe_budget']['half_open_used'], 1)

    def test_scope_package_work_allowed_plan_and_pure_audit_forbidden(self):
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=1000)
        models.append(_model_row('pool-c', 'model-audit', 'fam-c', tier='tier_s1'))
        executors.append(_executor_row('pool-c', 'model-audit', argv_suffix='aud'))
        quota[('pool-c', 'model-audit')] = {'quota_exhausted': False, 'credit_multiplier': 0.5}
        record_evidence(
            self.root, pool='pool-c', model='model-audit',
            evidence_tier=_READONLY, now_ts=900, ttl_seconds=3600,
            executor_fingerprint=_expected_fp(executors, 'pool-c', 'model-audit', _READONLY))

        def run_case(**extra):
            probed = []

            def prober(items, **_kw):
                probed.extend(items)
                return [{
                    'pool': i['pool'], 'model': i['model'],
                    'evidence_tier': i['evidence_tier'], 'ok': False,
                    'failure_reason': 'probe_failed',
                } for i in items]

            seats.select_seats(
                self.root, models=models, selection_policy=_selection_free_first(),
                executors=executors, now_ts=1400, quota_evidence=quota,
                prober=prober, pool_coverage_probe=True, probe_budget=4,
                eager_background_probe=False, **extra)
            return probed

        # Pure audit: 0 half-open probes.
        self.assertEqual(run_case(exec_roles=(), audit_roles=('REVIEW-1',)), [])
        # Package purpose='plan': 0 half-open probes.
        self.assertEqual(run_case(
            exec_roles=(), audit_roles=('REVIEW-1',),
            eligible_exec_roles=('EXEC-E2',), purpose='plan'), [])
        # Package purpose='work': triggers half-open probe for pool-a/model-free.
        work_probed = run_case(
            exec_roles=(), audit_roles=(),
            eligible_exec_roles=('EXEC-E2',), purpose='work')
        self.assertEqual(len(work_probed), 1)
        self.assertEqual(work_probed[0]['pool'], 'pool-a')

    def test_unknown_cost_not_treated_as_zero_and_future_stale_ts_fail_closed(self):
        # Future stale_ts > now_ts must fail-closed (0 probes).
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=2000)
        probed = []
        seats.select_seats(
            self.root, models=models, selection_policy=_selection_free_first(),
            executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=1500, quota_evidence=quota,
            prober=lambda items, **_kw: probed.extend(items) or [],
            pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False)
        self.assertEqual(probed, [])

        # Known 0.0 cost sorts strictly ahead of unknown (None) cost.
        models2 = [
            _model_row('pool-a', 'model-unknown', 'fam-a'),
            _model_row('pool-z', 'model-free', 'fam-z'),
            _model_row('pool-b', 'model-paid', 'fam-b'),
        ]
        executors2 = [
            _executor_row('pool-a', 'model-unknown', argv_suffix='u'),
            _executor_row('pool-z', 'model-free', argv_suffix='f'),
            _executor_row('pool-b', 'model-paid', argv_suffix='p'),
        ]
        quota2 = {
            ('pool-a', 'model-unknown'): {'quota_exhausted': False},
            ('pool-z', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-b', 'model-paid'): {'quota_exhausted': False, 'credit_multiplier': 0.5},
        }
        with tempfile.TemporaryDirectory() as sub:
            sub_root = Path(sub)
            for p, m in (('pool-a', 'model-unknown'), ('pool-z', 'model-free')):
                record_evidence(sub_root, pool=p, model=m, evidence_tier=_WRITE,
                                now_ts=900, ttl_seconds=3600)
                mark_stale(sub_root, pool=p, model=m, reason='failure:exit_2', now_ts=1000)
            record_evidence(sub_root, pool='pool-b', model='model-paid',
                            evidence_tier=_WRITE, now_ts=900, ttl_seconds=3600)
            picked = []
            seats.select_seats(
                sub_root, models=models2, selection_policy=_selection_free_first(),
                executors=executors2, exec_roles=('EXEC-E2',), audit_roles=(),
                now_ts=1400, quota_evidence=quota2,
                prober=lambda items, **_kw: picked.extend(items) or [],
                pool_coverage_probe=True, probe_budget=4,
                eager_background_probe=False)
            self.assertEqual(len(picked), 1)
            self.assertEqual(picked[0]['pool'], 'pool-z')

    def test_two_thread_anti_storm_does_not_probe_second_candidate_and_zero_leak(self):
        models = [
            _model_row('pool-a', 'model-free-1', 'fam-a'),
            _model_row('pool-b', 'model-free-2', 'fam-b'),
            _model_row('pool-c', 'model-paid', 'fam-c'),
        ]
        executors = [
            _executor_row('pool-a', 'model-free-1', argv_suffix='f1'),
            _executor_row('pool-b', 'model-free-2', argv_suffix='f2'),
            _executor_row('pool-c', 'model-paid', argv_suffix='p'),
        ]
        quota = {
            ('pool-a', 'model-free-1'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-b', 'model-free-2'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-c', 'model-paid'): {'quota_exhausted': False, 'credit_multiplier': 0.5},
        }
        for p, m in (('pool-a', 'model-free-1'), ('pool-b', 'model-free-2')):
            record_evidence(self.root, pool=p, model=m, evidence_tier=_WRITE,
                            now_ts=900, ttl_seconds=3600)
            mark_stale(self.root, pool=p, model=m, reason='failure:exit_2', now_ts=1000)
        record_evidence(self.root, pool='pool-c', model='model-paid',
                        evidence_tier=_WRITE, now_ts=900, ttl_seconds=3600)

        entered = threading.Event()
        release = threading.Event()
        seen_by_thread = []

        def blocking_prober(items, **_kw):
            seen_by_thread.append([(i['pool'], i['model']) for i in items])
            entered.set()
            release.wait(timeout=5)
            return [{
                'pool': i['pool'], 'model': i['model'],
                'evidence_tier': i['evidence_tier'], 'ok': False,
                'failure_reason': 'probe_failed',
            } for i in items]

        def call_select():
            seats.select_seats(
                self.root, models=models, selection_policy=_selection_free_first(),
                executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
                now_ts=1400, quota_evidence=quota, prober=blocking_prober,
                pool_coverage_probe=True, probe_budget=4,
                eager_background_probe=False)

        t1 = threading.Thread(target=call_select)
        t1.start()
        self.assertTrue(entered.wait(timeout=5))
        t2 = threading.Thread(target=call_select)
        t2.start()
        t2.join(timeout=5)
        release.set()
        t1.join(timeout=5)

        # Thread 2 must NOT fall through to pool-b/model-free-2!
        self.assertEqual(seen_by_thread, [[('pool-a', 'model-free-1')]])
        # After completion, leases and in-flight set are cleanly released.
        self.assertEqual(cooldown_mod._HALF_OPEN_INFLIGHT, set())
        self.assertEqual(load_project_capability_matrix(self.root)['half_open_leases'], {})

    def test_exception_in_planned_item_or_prober_releases_lease_and_inflight(self):
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=1000)

        def exploding_prober(_items, **_kw):
            raise RuntimeError('prober_boom')

        with self.assertRaises(RuntimeError):
            seats.select_seats(
                self.root, models=models, selection_policy=_selection_free_first(),
                executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
                now_ts=1400, quota_evidence=quota, prober=exploding_prober,
                pool_coverage_probe=True, probe_budget=4,
                eager_background_probe=False)
        self.assertEqual(cooldown_mod._HALF_OPEN_INFLIGHT, set())
        self.assertEqual(load_project_capability_matrix(self.root)['half_open_leases'], {})

        # Pre-existing cross-process lease held by another worker blocks claim and is not stolen.
        fp_a = _expected_fp(executors, 'pool-a', 'model-free')
        external_cid = try_claim_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint=fp_a, now_ts=1400, lease_sec=300)
        self.assertIsNotNone(external_cid)
        probed = []
        seats.select_seats(
            self.root, models=models, selection_policy=_selection_free_first(),
            executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=1400, explicit_now_ts=True, quota_evidence=quota,
            prober=lambda items, **_kw: probed.extend(items) or [],
            pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False)
        self.assertEqual(probed, [])
        doc = load_project_capability_matrix(self.root)
        self.assertEqual(len(doc['half_open_leases']), 1)
        self.assertEqual(
            next(iter(doc['half_open_leases'].values()))['claim_id'],
            external_cid,
        )
        # Release external lease, then verify exception in planned_probe_item_fn releases cleanly.
        self.assertTrue(release_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint=fp_a, claim_id=external_cid))
        with mock.patch.object(
            seats, '_planned_probe_item', side_effect=RuntimeError('plan_boom')
        ):
            with self.assertRaises(RuntimeError):
                seats.select_seats(
                    self.root, models=models, selection_policy=_selection_free_first(),
                    executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
                    now_ts=1400, explicit_now_ts=True, quota_evidence=quota,
                    prober=lambda items, **_kw: [],
                    pool_coverage_probe=True, probe_budget=4,
                    eager_background_probe=False)
        self.assertEqual(cooldown_mod._HALF_OPEN_INFLIGHT, set())
        self.assertEqual(load_project_capability_matrix(self.root)['half_open_leases'], {})

    def test_eager_stale_299s_skipped_and_300s_half_open_no_p23_bypass(self):
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=1000)
        retests = plan_retests(
            self.root, [('pool-a', 'model-free', _WRITE)], now_ts=1299)
        self.assertEqual([r['reason'] for r in retests], ['stale'])
        planned = []
        res_299 = self._run_eager_select(
            self.root, models, executors, quota,
            self._recording_prober(self.root, executors, planned), now_ts=1299)
        self.assertTrue(res_299['ok'])
        self.assertEqual(planned, [])
        self.assertEqual(res_299['exec_seats'][0]['pool'], 'pool-b')
        self.assertEqual(res_299['probe_budget']['half_open_used'], 0)
        self.assertEqual(res_299['probe_budget']['p23_used'], 0)

        res_300 = self._run_eager_select(
            self.root, models, executors, quota,
            self._recording_prober(self.root, executors, planned), now_ts=1300)
        self.assertTrue(res_300['ok'])
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]['pool'], 'pool-a')
        self.assertEqual(res_300['exec_seats'][0]['pool'], 'pool-a')
        self.assertEqual(res_300['probe_budget']['half_open_used'], 1)
        self.assertIn(('pool-a', 'model-free', _WRITE),
                      read_valid_evidence(self.root, now_ts=1301))

    def test_eager_refresh_stale_explicit_still_probes_stale_immediately(self):
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=1000)
        planned = []
        res = self._run_eager_select(
            self.root, models, executors, quota,
            self._recording_prober(self.root, executors, planned),
            now_ts=1299, refresh_stale=True)
        self.assertTrue(res['ok'])
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]['pool'], 'pool-a')
        self.assertEqual(res['probe_budget']['half_open_used'], 0)

    def test_eager_stale_blocked_by_existing_cross_process_lease(self):
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=1000)
        fp_a = _expected_fp(executors, 'pool-a', 'model-free')
        external_cid = try_claim_stale_half_open(
            self.root, pool='pool-a', model_id='model-free',
            evidence_tier=_WRITE, fingerprint=fp_a, now_ts=1300, lease_sec=300)
        self.assertIsNotNone(external_cid)
        planned = []
        res = self._run_eager_select(
            self.root, models, executors, quota,
            self._recording_prober(self.root, executors, planned),
            now_ts=1300, explicit_now_ts=True)
        self.assertTrue(res['ok'])
        self.assertEqual(planned, [])
        self.assertEqual(res['exec_seats'][0]['pool'], 'pool-b')
        self.assertEqual(res['probe_budget']['half_open_used'], 0)
        doc = load_project_capability_matrix(self.root)
        self.assertEqual(len(doc['half_open_leases']), 1)
        self.assertEqual(
            next(iter(doc['half_open_leases'].values()))['claim_id'],
            external_cid)

    def test_eager_stale_blocked_when_half_open_used_or_shared_budget_zero(self):
        cases = [
            ('half_open_used', 4, {'half_open_used': 1}, 1),
            ('remaining_zero', 4, {'remaining': 0}, 0),
            ('probe_budget_zero', 0, None, 0),
        ]
        for name, budget, state, expect_used in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as sub:
                root = Path(sub)
                models, executors, quota = self._setup_free_stale_and_paid_valid(
                    stale_ts=1000, root=root)
                planned = []
                res = self._run_eager_select(
                    root, models, executors, quota,
                    self._recording_prober(root, executors, planned),
                    now_ts=1300, probe_budget=budget,
                    probe_budget_state=state)
                self.assertTrue(res['ok'])
                self.assertEqual(planned, [])
                self.assertEqual(res['exec_seats'][0]['pool'], 'pool-b')
                self.assertEqual(
                    res['probe_budget']['half_open_used'], expect_used)

    def test_eager_non_stale_missing_candidate_still_uses_p23_coverage(self):
        models = [
            _model_row('pool-a', 'model-free', 'fam-a'),
            _model_row('pool-b', 'model-paid', 'fam-b'),
        ]
        executors = [
            _executor_row('pool-a', 'model-free', argv_suffix='free-v1'),
            _executor_row('pool-b', 'model-paid', argv_suffix='paid-v1'),
        ]
        quota = {
            ('pool-a', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-b', 'model-paid'): {'quota_exhausted': False, 'credit_multiplier': 0.5},
        }
        record_evidence(
            self.root, pool='pool-b', model='model-paid', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=3600,
            executor_fingerprint=_expected_fp(executors, 'pool-b', 'model-paid'))
        retests = plan_retests(
            self.root, [('pool-a', 'model-free', _WRITE)], now_ts=1300)
        self.assertEqual([r['reason'] for r in retests], ['missing'])
        planned = []
        res = self._run_eager_select(
            self.root, models, executors, quota,
            self._recording_prober(self.root, executors, planned), now_ts=1300)
        self.assertTrue(res['ok'])
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]['pool'], 'pool-a')
        self.assertEqual(planned[0]['reason'], 'missing')
        self.assertEqual(res['probe_budget']['p23_used'], 1)
        self.assertEqual(res['probe_budget']['half_open_used'], 0)

    def _run_package_work_select(self, root, models, executors, quota, prober, *,
                                 now_ts, probe_budget=4, probe_budget_state=None,
                                 explicit_now_ts=False):
        return seats.select_seats(
            root, models=models, selection_policy=_selection_free_first(),
            executors=executors, exec_roles=(), audit_roles=(),
            eligible_exec_roles=('EXEC-E2',), purpose='work',
            now_ts=now_ts, explicit_now_ts=explicit_now_ts,
            quota_evidence=quota, prober=prober,
            pool_coverage_probe=True, probe_budget=probe_budget,
            probe_budget_state=probe_budget_state,
            eager_background_probe=True, refresh_stale=False)

    def test_package_work_eager_soft_stale_respects_cooldown_and_half_open_single_flight(self):
        models, executors, quota = self._setup_free_stale_and_paid_valid(stale_ts=1000)
        planned = []
        prober = self._recording_prober(self.root, executors, planned)

        # 299s: soft stale must not be promoted to P1; paid pool selected.
        res_299 = self._run_package_work_select(
            self.root, models, executors, quota, prober, now_ts=1299)
        self.assertTrue(res_299['ok'])
        self.assertEqual(planned, [])
        self.assertEqual(res_299['exec_seats'][0]['pool'], 'pool-b')
        self.assertEqual(res_299['probe_budget']['p1_used'], 0)
        self.assertEqual(res_299['probe_budget']['half_open_used'], 0)
        self.assertEqual(res_299['probe_budget']['p23_used'], 0)

        # 300s: claim through half-open path (not P1) and clean up after completion.
        res_300 = self._run_package_work_select(
            self.root, models, executors, quota, prober, now_ts=1300)
        self.assertTrue(res_300['ok'])
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]['pool'], 'pool-a')
        self.assertEqual(planned[0]['reason'], 'stale')
        self.assertEqual(res_300['exec_seats'][0]['pool'], 'pool-a')
        self.assertEqual(res_300['probe_budget']['p1_used'], 0)
        self.assertEqual(res_300['probe_budget']['half_open_used'], 1)
        self.assertEqual(cooldown_mod._HALF_OPEN_INFLIGHT, set())
        self.assertEqual(load_project_capability_matrix(self.root)['half_open_leases'], {})

    def test_package_work_eager_soft_stale_blocked_by_lease_and_shared_half_open_used(self):
        with tempfile.TemporaryDirectory() as sub:
            root = Path(sub)
            models, executors, quota = self._setup_free_stale_and_paid_valid(
                stale_ts=1000, root=root)
            fp_a = _expected_fp(executors, 'pool-a', 'model-free')
            external_cid = try_claim_stale_half_open(
                root, pool='pool-a', model_id='model-free',
                evidence_tier=_WRITE, fingerprint=fp_a, now_ts=1300, lease_sec=300)
            self.assertIsNotNone(external_cid)
            planned = []
            res = self._run_package_work_select(
                root, models, executors, quota,
                self._recording_prober(root, executors, planned),
                now_ts=1300, explicit_now_ts=True)
            self.assertTrue(res['ok'])
            self.assertEqual(planned, [])
            self.assertEqual(res['exec_seats'][0]['pool'], 'pool-b')
            self.assertEqual(res['probe_budget']['p1_used'], 0)
            self.assertEqual(res['probe_budget']['half_open_used'], 0)
            doc = load_project_capability_matrix(root)
            self.assertEqual(len(doc['half_open_leases']), 1)
            self.assertEqual(
                next(iter(doc['half_open_leases'].values()))['claim_id'],
                external_cid)
        with tempfile.TemporaryDirectory() as sub:
            root = Path(sub)
            models, executors, quota = self._setup_free_stale_and_paid_valid(
                stale_ts=1000, root=root)
            planned = []
            res = self._run_package_work_select(
                root, models, executors, quota,
                self._recording_prober(root, executors, planned),
                now_ts=1300, probe_budget_state={'half_open_used': 1})
            self.assertTrue(res['ok'])
            self.assertEqual(planned, [])
            self.assertEqual(res['exec_seats'][0]['pool'], 'pool-b')
            self.assertEqual(res['probe_budget']['p1_used'], 0)
            self.assertEqual(res['probe_budget']['half_open_used'], 1)
            self.assertEqual(cooldown_mod._HALF_OPEN_INFLIGHT, set())
            self.assertEqual(
                (load_project_capability_matrix(root) or {}).get('half_open_leases', {}),
                {})

    def test_package_work_eager_missing_free_p1_and_real_gap_stale_recovers(self):
        with tempfile.TemporaryDirectory() as sub:
            root = Path(sub)
            models = [
                _model_row('pool-a', 'model-free', 'fam-a'),
                _model_row('pool-b', 'model-paid', 'fam-b'),
            ]
            executors = [
                _executor_row('pool-a', 'model-free', argv_suffix='free-v1'),
                _executor_row('pool-b', 'model-paid', argv_suffix='paid-v1'),
            ]
            quota = {
                ('pool-a', 'model-free'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
                ('pool-b', 'model-paid'): {'quota_exhausted': False, 'credit_multiplier': 0.5},
            }
            record_evidence(
                root, pool='pool-b', model='model-paid', evidence_tier=_WRITE,
                now_ts=900, ttl_seconds=3600,
                executor_fingerprint=_expected_fp(executors, 'pool-b', 'model-paid'))
            planned = []
            res = self._run_package_work_select(
                root, models, executors, quota,
                self._recording_prober(root, executors, planned),
                now_ts=1300)
            self.assertTrue(res['ok'])
            self.assertEqual(len(planned), 1)
            self.assertEqual(planned[0]['pool'], 'pool-a')
            self.assertEqual(planned[0]['reason'], 'missing')
            self.assertEqual(res['probe_budget']['p1_used'], 1)
            self.assertEqual(res['probe_budget']['half_open_used'], 0)
            self.assertEqual(res['exec_seats'][0]['pool'], 'pool-a')
        with tempfile.TemporaryDirectory() as sub:
            root = Path(sub)
            models, executors, quota = self._setup_free_stale_and_paid_valid(
                stale_ts=1000, root=root)
            models = [row for row in models if row['pool'] == 'pool-a']
            executors = [row for row in executors if row['pool'] == 'pool-a']
            quota = {key: value for key, value in quota.items() if key[0] == 'pool-a'}
            planned = []
            res = self._run_package_work_select(
                root, models, executors, quota,
                self._recording_prober(root, executors, planned),
                now_ts=1299)
            self.assertTrue(res['ok'])
            self.assertEqual(len(planned), 1)
            self.assertEqual(planned[0]['pool'], 'pool-a')
            self.assertEqual(planned[0]['reason'], 'stale')
            self.assertEqual(res['probe_budget']['p1_used'], 1)
            self.assertEqual(res['probe_budget']['half_open_used'], 1)
            self.assertEqual(res['exec_seats'][0]['pool'], 'pool-a')
            self.assertEqual(cooldown_mod._HALF_OPEN_INFLIGHT, set())
            self.assertEqual(
                (load_project_capability_matrix(root) or {}).get('half_open_leases', {}),
                {})

    def test_budget_summary_exposes_half_open_used(self):
        state = sim_mod._normalize_budget_state(4, {'half_open_used': 1})
        self.assertEqual(state['half_open_used'], 1)
        summary = sim_mod._probe_budget_summary(state)
        self.assertEqual(summary['half_open_used'], 1)
        self.assertEqual(
            sim_mod._normalize_budget_state(4, {'half_open_used': True})['half_open_used'],
            0,
        )


if __name__ == '__main__':
    unittest.main()
