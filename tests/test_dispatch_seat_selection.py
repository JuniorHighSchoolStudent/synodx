"""Unit tests for ``dispatch_seats.select_seats`` evidence/quota/probe gates.

Split from ``tests/test_dispatch_command.py`` (CLI receipt coverage) because
seat-selection contracts and the CLI subcommand are distinct reader tasks;
both remain in the dispatch (WP-R3-B) maintenance scope.
"""

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_ledger import mark_stale, read_valid_evidence, record_evidence
from synodx.orchestration.dispatch.dispatch_executor_profile import match_executor_profile
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.dispatch_prompt import reply_record, write_reply
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_WRITE_PROBE = (
    'import re, sys\n'
    'prompt = sys.stdin.buffer.read().decode("utf-8")\n'
    'match = re.search(r"PROBE-ARTIFACT:(\\S+)", prompt)\n'
    'if match:\n'
    '    open(match.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
    'sys.stdout.write("PROBE-OK")\n'
)
_WRITE_PROBE_FALSE_POSITIVE = (
    'import re, sys\n'
    'prompt = sys.stdin.buffer.read().decode("utf-8")\n'
    'match = re.search(r"PROBE-ARTIFACT:(\\S+)", prompt)\n'
    'if match:\n'
    '    open(match.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
    'sys.stdout.write("approval request failed")\n'
)
_NOW = 12345


class SelectSeatsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _models(self, audit_count=1):
        rows = [{'pool': 'pool-exec', 'model_id': 'model-exec',
                 'origin_family': 'fam-exec', 'capability_tier': 'tier_e2'}]
        rows.extend({'pool': f'pool-r{index}', 'model_id': f'model-r{index}',
                     'origin_family': f'fam-r{index}', 'capability_tier': 'tier_s1'}
                    for index in range(audit_count))
        return rows

    def _executors(self, script_text=_WRITE_PROBE):
        script = self.root / 'probe-executor.py'
        script.write_text(script_text, encoding='utf-8')
        return [
            # 真实工作执行器：显式 work，不得声明只读。
            {'pool': 'pool-exec', 'model_id': 'model-exec', 'modes': ['work'],
             'argv_template': [sys.executable, str(script)],
             'stdin_mode': 'prompt'},
            # 模拟审监执行器：真实只读申报，ask + declared_readonly。
            {'pool': 'pool-r0', 'model_id': 'model-r0',
             'modes': ['ask'], 'declared_readonly': True,
             'argv_template': [sys.executable, str(script)],
             'stdin_mode': 'prompt'},
        ]

    @staticmethod
    def _quota(exhausted=frozenset()):
        return {(pool, model): {'quota_exhausted': pool in exhausted,
                                'credit_multiplier': 0.8}
                for pool, model in (('pool-exec', 'model-exec'),
                                    ('pool-r0', 'model-r0'))}

    def _select(self, *, prober='default', audit_roles=(), refresh_stale=False,
                ttl_seconds=None, evidence_policy=None, executors=None,
                models=None, quota_evidence='default'):
        kwargs = {} if prober == 'default' else {'prober': prober}
        quota = self._quota() if quota_evidence == 'default' else quota_evidence
        return select_seats(
            self.root, models=models if models is not None else self._models(),
            selection_policy=validate_selection_policy(None),
            executors=executors if executors is not None else self._executors(),
            exec_roles=('EXEC-E2',),
            audit_roles=audit_roles, now_ts=_NOW, refresh_stale=refresh_stale,
            ttl_seconds=ttl_seconds, evidence_policy=evidence_policy,
            quota_evidence=quota, **kwargs)

    @staticmethod
    def _recording_prober(calls):
        def prober(items, **_kwargs):
            calls.extend((item['pool'], item['model'], item['evidence_tier'],
                          item['reason']) for item in items)
            return [{'pool': item['pool'], 'model': item['model'],
                     'evidence_tier': item['evidence_tier'], 'ok': True,
                     'failure_reason': None} for item in items]
        return prober

    def test_default_retests_missing_and_stale(self):
        record_evidence(self.root, pool='pool-r0', model='model-r0',
                        evidence_tier='verified_readonly_invocation', now_ts=12000,
                        ttl_seconds=3600)
        mark_stale(self.root, pool='pool-r0', model='model-r0',
                   reason='failure:probe', now_ts=12001)
        calls = []
        self._select(prober=self._recording_prober(calls))
        self.assertEqual(calls, [
            ('pool-exec', 'model-exec', 'verified_isolated_write', 'missing'),
            ('pool-r0', 'model-r0', 'verified_readonly_invocation', 'stale')])

    def test_refresh_stale_retests_only_stale_and_expired(self):
        record_evidence(self.root, pool='pool-r0', model='model-r0',
                        evidence_tier='verified_readonly_invocation', now_ts=12000,
                        ttl_seconds=3600)
        mark_stale(self.root, pool='pool-r0', model='model-r0',
                   reason='failure:probe', now_ts=12001)
        calls = []
        result = self._select(prober=self._recording_prober(calls),
                              refresh_stale=True)
        self.assertEqual(calls, [('pool-r0', 'model-r0',
                                 'verified_readonly_invocation', 'stale')])
        skipped = result['skipped']['probe_or_evidence']
        self.assertIn({'pool': 'pool-exec', 'model': 'model-exec',
                       'reason': 'not_retested:missing'}, skipped)

    def test_refresh_due_evidence_stays_consumable(self):
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier='verified_isolated_write', now_ts=10000,
                        ttl_seconds=3600)
        calls = []
        result = self._select(prober=self._recording_prober(calls),
                              models=[self._models()[0]],
                              evidence_policy={'refresh_sec': 2000})
        self.assertEqual(calls, [])
        self.assertEqual(result['retests'][0]['reason'], 'refresh_due')
        self.assertIs(result['retests'][0]['probed'], False)
        self.assertTrue(result['ok'])
        self.assertEqual(result['exec_seats'][0]['model'], 'model-exec')
        self.assertEqual(result['exec_seats'][0]['evidence']['recorded_at'], 10000)
        self.assertNotIn({'pool': 'pool-exec', 'model': 'model-exec',
                          'reason': 'not_retested:refresh_due'},
                         result['skipped']['probe_or_evidence'])

    def test_fresh_write_probe_records_and_allocates(self):
        result = self._select(ttl_seconds=600)
        self.assertTrue(result['ok'])
        self.assertEqual(result['cost_routing'],
                         {'max_credit_multiplier': {'value': 0.85, 'source': 'allocate_default'},
                          'config_credit_entries': 0})
        self.assertEqual(result['retests'][0]['probe'], {'ok': True,
                                                         'failure_reason': None})
        seat = result['exec_seats'][0]
        self.assertEqual(seat['model'], 'model-exec')
        self.assertEqual(seat['evidence'], {
            'evidence_tier': 'verified_isolated_write', 'recorded_at': _NOW,
            'expires_at': _NOW + 600, 'source': 'fresh'})

    def test_seats_forward_credit_multiplier_and_cost_source(self):
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier='verified_isolated_write', now_ts=12000,
                        ttl_seconds=3600)
        record_evidence(self.root, pool='pool-r0', model='model-r0',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=12000, ttl_seconds=3600)
        quota = {
            ('pool-exec', 'model-exec'): {'quota_exhausted': False,
                                          'credit_multiplier': 0.0},
            ('pool-r0', 'model-r0'): {'quota_exhausted': False,
                                      'credit_multiplier': 0.8},
        }
        result = self._select(quota_evidence=quota,
                              audit_roles=('SUP-1',))
        self.assertTrue(result['ok'])
        exec_seat = result['exec_seats'][0]
        audit_seat = result['audit_seats'][0]
        self.assertEqual(exec_seat['credit_multiplier'], 0.0)
        self.assertEqual(exec_seat['cost_source'], 'declared')
        self.assertEqual(audit_seat['credit_multiplier'], 0.8)
        self.assertEqual(audit_seat['cost_source'], 'declared')

    def test_probe_without_ttl_stays_unusable(self):
        result = self._select(ttl_seconds=None)
        self.assertFalse(result['ok'])
        self.assertEqual(result['retests'][0]['probe'], {'ok': True,
                                                         'failure_reason': None})
        self.assertIn({'pool': 'pool-exec', 'model': 'model-exec',
                        'reason': 'evidence_ttl_unknown'},
                       result['skipped']['probe_or_evidence'])

    def test_unknown_probed_tier_never_enters_audit_seats(self):
        rows = self._models()
        rows[1]['capability_tier'] = None
        result = self._select(models=rows, ttl_seconds=600,
                              audit_roles=('SUP-1',))
        self.assertFalse(result['ok'])
        self.assertEqual(result['skipped']['tier_unknown'],
                         [{'pool': 'pool-r0', 'model': 'model-r0',
                           'probed_tier': None}])
        self.assertEqual(result['hold']['code'],
                         'insufficient_distinct_audit_families')

    def _assert_probe_refused_and_unrecorded(self, result, reason):
        self.assertEqual(result['retests'][0]['probe'],
                         {'ok': False, 'failure_reason': reason})
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})

    def test_probe_refuses_non_interactive_unsupported(self):
        executors = self._executors()
        executors[0]['non_interactive'] = 'unsupported'
        # 本例只核验工作探测拒绝：限定到工作模型，避免只读探测另行记账。
        result = self._select(executors=executors, ttl_seconds=600,
                              models=[self._models()[0]])
        self._assert_probe_refused_and_unrecorded(
            result, 'non_interactive_unsupported')

    def test_probe_semantic_false_positive_not_recorded(self):
        executors = self._executors(_WRITE_PROBE_FALSE_POSITIVE)
        executors[0]['semantic_failure_patterns'] = ['approval request failed']
        result = self._select(executors=executors, ttl_seconds=600)
        self._assert_probe_refused_and_unrecorded(result, 'semantic_error')

    def test_write_reply_preserves_exact_utf8_bytes_matching_reply_record(self):
        output_file = self.root / 'reply.txt'
        reply_text = 'first line\n第二行\nthird line\n'
        write_reply(output_file, reply_text)
        record = reply_record(reply_text, output_file)
        raw = output_file.read_bytes()
        self.assertNotIn(b'\r\n', raw)
        self.assertEqual(len(raw), record['bytes'])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), record['sha256'])

    def test_match_executor_profile_prefers_mode_and_blocks_declared_readonly_work(self):
        pool = 'pool-exec'
        both = [
            {'pool': pool, 'model_id': 'model-ask', 'modes': ['ask'],
             'declared_readonly': True},
            {'pool': pool, 'model_id': 'model-work', 'modes': ['work']},
        ]
        self.assertEqual(
            match_executor_profile(both, pool, 'model-work', mode='work')
            ['model_id'], 'model-work')
        self.assertEqual(
            match_executor_profile(both, pool, 'model-ask', mode='ask')
            ['model_id'], 'model-ask')
        readonly = [{'pool': pool, 'model_id': 'shared', 'modes': ['ask'],
                     'declared_readonly': True}]
        self.assertIsNone(
            match_executor_profile(readonly, pool, 'shared', mode='work'))
        legacy = [{'pool': pool, 'model_id': 'model-exec', 'modes': ['ask']}]
        self.assertEqual(
            match_executor_profile(legacy, pool, 'model-exec', mode='work')
            ['model_id'], 'model-exec')


class PackageSeatSelectionTests(SelectSeatsTests):
    """WP-Z4: package calls expand candidates by real executor mode and share Z1."""

    def _package_models(self, *, exec_tiers=('tier_e1', 'tier_e2', 'tier_e3'),
                        audit_count=2):
        rows = [
            {'pool': f'pool-e{index}', 'model_id': f'model-e{index}',
             'origin_family': f'fam-e{index}', 'capability_tier': tier}
            for index, tier in enumerate(exec_tiers)]
        rows.extend({'pool': f'pool-r{index}', 'model_id': f'model-r{index}',
                     'origin_family': f'fam-r{index}', 'capability_tier': 'tier_s1'}
                    for index in range(audit_count))
        return rows

    def _package_executors(self, models, *, work_indices=(0, 1, 2),
                           ask_indices=(), dual_indices=(), readonly_indices=()):
        script = self.root / 'probe-executor.py'
        script.write_text(_WRITE_PROBE, encoding='utf-8')
        entries = []
        for index, model in enumerate(models):
            pool, model_id = model['pool'], model['model_id']
            if index in work_indices or index in dual_indices:
                entries.append({
                    'pool': pool, 'model_id': model_id, 'modes': ['work'],
                    'declared_readonly': index in readonly_indices,
                    'argv_template': [sys.executable, str(script)],
                    'stdin_mode': 'prompt'})
            if index in ask_indices or index in dual_indices:
                entries.append({
                    'pool': pool, 'model_id': model_id, 'modes': ['ask'],
                    'declared_readonly': True,
                    'argv_template': [sys.executable, str(script)],
                    'stdin_mode': 'prompt'})
        return entries

    def _package_quota(self, models):
        return {(model['pool'], model['model_id']): {
            'quota_exhausted': False, 'credit_multiplier': 0.8}
            for model in models}

    def _evidence_prober(self, *, calls=None, batches=None):
        """Prober that records real ledger evidence so probes become usable."""
        def prober(items, **kwargs):
            if calls is not None:
                calls.extend((item['pool'], item['model'], item['evidence_tier'],
                              item['reason']) for item in items)
            if batches is not None:
                batches.append(list(items))
            for item in items:
                record_evidence(
                    kwargs['project_root'], pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=_NOW,
                    ttl_seconds=kwargs.get('ttl_seconds'))
            return [{'pool': item['pool'], 'model': item['model'],
                     'evidence_tier': item['evidence_tier'], 'ok': True,
                     'failure_reason': None} for item in items]
        return prober

    def _select_package(self, *, models, executors, eligible, purpose='work',
                        audit_roles=(), prober=None, probe_budget=None,
                        probe_budget_state=None, pool_coverage_probe=False,
                        ttl_seconds=600, quota_evidence=None,
                        selection_policy=None, **kwargs):
        return select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy(selection_policy),
            executors=executors, exec_roles=(), audit_roles=audit_roles,
            now_ts=_NOW,
            quota_evidence=(quota_evidence if quota_evidence is not None
                            else self._package_quota(models)),
            eligible_exec_roles=eligible, purpose=purpose,
            probe_budget=probe_budget, probe_budget_state=probe_budget_state,
            pool_coverage_probe=pool_coverage_probe, ttl_seconds=ttl_seconds,
            prober=prober if prober is not None else self._evidence_prober(),
            **kwargs)

    def _stale_write(self, pool, model):
        record_evidence(self.root, pool=pool, model=model,
                        evidence_tier='verified_isolated_write', now_ts=_NOW - 100,
                        ttl_seconds=3600)
        mark_stale(self.root, pool=pool, model=model, reason='failure:probe',
                   now_ts=_NOW - 50)

    @staticmethod
    def _budget_state(remaining=1):
        return {'remaining': remaining, 'probed_keys': set(), 'failed_pools': set(),
                'p1_used': 0, 'p23_used': 0}

    @staticmethod
    def _failing_prober(calls=None, failures=()):
        def prober(items, **_kwargs):
            if calls is not None:
                calls.extend((item['pool'], item['model'], item['evidence_tier'],
                              item['reason']) for item in items)
            failed = set(failures)
            return [{'pool': item['pool'], 'model': item['model'],
                     'evidence_tier': item['evidence_tier'],
                     'ok': item['pool'] not in failed,
                     'failure_reason': 'probe_failed'
                     if item['pool'] in failed else None} for item in items]
        return prober

    def test_package_work_uses_declared_modes_and_z1_routing(self):
        models = self._package_models()
        executors = self._package_executors(
            models, work_indices=(0, 1, 2), ask_indices=(3, 4))
        result = self._select_package(
            models=models, executors=executors,
            eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            audit_roles=('REVIEW-1', 'SUP-1'))
        self.assertTrue(result['ok'])
        routing = result['allocation']['package_routing']
        self.assertEqual(routing['purpose'], 'work')
        self.assertIn(routing['selected_role'], ('EXEC-E1', 'EXEC-E2', 'EXEC-E3'))
        self.assertEqual(len(result['exec_seats']), 1)
        self.assertEqual(len(result['audit_seats']), 2)
        work_pools = {seat['pool'] for seat in result['exec_seats']}
        audit_pools = {seat['pool'] for seat in result['audit_seats']}
        self.assertTrue(work_pools.isdisjoint(audit_pools))

    def test_package_ask_only_s1_cannot_execute_work(self):
        models = [{'pool': 'pool-s1', 'model_id': 'model-s1',
                   'origin_family': 'fam-s1', 'capability_tier': 'tier_s1'}]
        executors = self._package_executors(models, work_indices=(), ask_indices=(0,))
        result = self._select_package(
            models=models, executors=executors, eligible=('EXEC-E1',))
        self.assertFalse(result['ok'])
        self.assertIn(result['hold']['code'],
                      ('execution_pool_starved_or_quorum_conflict',
                       'insufficient_exec_candidate'))

    def test_package_dual_mode_profile_never_self_audits(self):
        models = self._package_models(
            exec_tiers=('tier_s1',), audit_count=1)
        executors = self._package_executors(
            models, dual_indices=(0,), ask_indices=(1,))
        result = self._select_package(
            models=models, executors=executors, eligible=('EXEC-E1',),
            audit_roles=('SUP-1',))
        self.assertTrue(result['ok'])
        self.assertEqual(result['exec_seats'][0]['pool'], 'pool-e0')
        self.assertEqual(len(result['audit_seats']), 1)
        self.assertEqual(result['audit_seats'][0]['pool'], 'pool-r0')

    def test_package_empty_catalog_holds_without_dispatch(self):
        result = self._select_package(
            models=[], executors=[], eligible=('EXEC-E1',))
        self.assertFalse(result['ok'])
        self.assertEqual(result.get('exec_seats', []), [])

    def test_package_readonly_declared_profile_refuses_work(self):
        models = [{'pool': 'pool-e', 'model_id': 'model-e',
                   'origin_family': 'fam-e', 'capability_tier': 'tier_e2'}]
        executors = self._package_executors(
            models, work_indices=(0,), readonly_indices=(0,))
        result = self._select_package(
            models=models, executors=executors, eligible=('EXEC-E2',))
        self.assertFalse(result['ok'])

    def test_package_shared_probe_budget_across_eligible_roles(self):
        """FFR-R2-01: N eligible roles probe once and share a single budget."""
        models = self._package_models()
        executors = self._package_executors(
            models, work_indices=(0, 2), ask_indices=(3, 4), dual_indices=(1,))
        batches = []
        budget_state = {'remaining': 5, 'probed_keys': set(), 'failed_pools': set(),
                        'p1_used': 0, 'p23_used': 0}
        result = self._select_package(
            models=models, executors=executors,
            eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            audit_roles=('REVIEW-1', 'SUP-1'),
            prober=self._evidence_prober(batches=batches),
            probe_budget=5, probe_budget_state=budget_state,
            pool_coverage_probe=True)
        self.assertTrue(result['ok'])
        self.assertEqual(len(batches), 1, 'probe must run once for all roles')
        self.assertEqual(result['probe_budget']['remaining'],
                         budget_state['remaining'])
        self.assertEqual(result['probe_budget']['p1_used'],
                         budget_state['p1_used'])
        self.assertEqual(result['probe_budget']['p23_used'],
                         budget_state['p23_used'])
        self.assertGreaterEqual(result['probe_budget']['remaining'], 0)
        self.assertLessEqual(result['probe_budget']['p1_used']
                             + result['probe_budget']['p23_used'], 5)
        self.assertEqual(result['allocation']['package_routing']['purpose'], 'work')

    def test_package_plan_mode_requires_empty_eligible_roles(self):
        models = [{'pool': 'pool-flag', 'model_id': 'model-flag',
                   'origin_family': 'fam-flag', 'capability_tier': 'tier_s1'}]
        executors = self._package_executors(models, ask_indices=(0,))
        result = self._select_package(
            models=models, executors=executors, eligible=(), purpose='plan',
            audit_roles=('PLAN',))
        self.assertTrue(result['ok'])
        routing = result['allocation']['package_routing']
        self.assertEqual(routing['purpose'], 'plan')
        self.assertEqual(routing['selected_role'], 'PLAN')

    def test_package_free_first_probes_free_work_across_swapped_pool_weights(self):
        cases = (
            ('pool-a-paid', 'pool-z-free', 10.0, 1.0, False),
            ('pool-z-paid', 'pool-a-free', 1.0, 10.0, True),
        )
        for paid_pool, free_pool, paid_w, free_w, audit in cases:
            with self.subTest(paid=paid_pool, free=free_pool, audit=audit):
                models = [
                    {'pool': paid_pool, 'model_id': 'model-paid',
                     'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
                    {'pool': free_pool, 'model_id': 'model-free',
                     'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
                ]
                quota = {
                    (paid_pool, 'model-paid'): {
                        'quota_exhausted': False, 'credit_multiplier': 0.8},
                    (free_pool, 'model-free'): {
                        'quota_exhausted': False, 'credit_multiplier': 0.0},
                }
                ask_indices = ()
                if audit:
                    models.append({
                        'pool': 'pool-r0', 'model_id': 'model-audit',
                        'origin_family': 'fam-audit', 'capability_tier': 'tier_s1'})
                    quota[('pool-r0', 'model-audit')] = {
                        'quota_exhausted': False, 'credit_multiplier': 0.0}
                    record_evidence(
                        self.root, pool='pool-r0', model='model-audit',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=_NOW - 100, ttl_seconds=3600)
                    ask_indices = (2,)
                executors = self._package_executors(
                    models, work_indices=(0, 1), ask_indices=ask_indices)
                for model in models[:2]:
                    self._stale_write(model['pool'], model['model_id'])
                calls, state = [], self._budget_state()
                result = self._select_package(
                    models=models, executors=executors,
                    eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
                    audit_roles=('REVIEW-1',) if audit else (),
                    quota_evidence=quota,
                    prober=self._evidence_prober(calls=calls),
                    probe_budget=1, probe_budget_state=state,
                    pool_coverage_probe=True,
                    selection_policy={
                        'cost_balance_mode': 'free_first_weighted',
                        'pool_usage_weights': {paid_pool: paid_w, free_pool: free_w}})
                self.assertTrue(result['ok'], result.get('hold'))
                self.assertEqual(calls, [
                    (free_pool, 'model-free', 'verified_isolated_write', 'stale')])
                seat = result['exec_seats'][0]
                self.assertEqual((seat['pool'], seat['model']),
                                 (free_pool, 'model-free'))
                self.assertEqual(seat['credit_multiplier'], 0.0)
                self.assertEqual(result['probe_budget'], {
                    'remaining': 0, 'p1_used': 1, 'p23_used': 0,
                    'half_open_used': 1, 'probed_count': 1,
                    'failed_pools': []})

    def test_package_free_first_resolved_config_cost_primes_free_probe(self):
        models = [
            {'pool': 'pool-a-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-z-free', 'model_id': 'model-free',
             'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
        ]
        executors = self._package_executors(models, work_indices=(0, 1))
        quota = {
            ('pool-a-paid', 'model-paid'): {'quota_exhausted': False},
            ('pool-z-free', 'model-free'): {'quota_exhausted': False},
        }
        for model in models:
            self._stale_write(model['pool'], model['model_id'])
        calls, state = [], self._budget_state()
        result = self._select_package(
            models=models, executors=executors,
            eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            quota_evidence=quota,
            model_credit_multipliers={'model-paid': 0.8, 'model-free': 0.0},
            prober=self._evidence_prober(calls=calls),
            probe_budget=1, probe_budget_state=state, pool_coverage_probe=True,
            selection_policy={
                'cost_balance_mode': 'free_first_weighted',
                'pool_usage_weights': {'pool-a-paid': 10.0, 'pool-z-free': 0.5}})
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual(calls, [
            ('pool-z-free', 'model-free', 'verified_isolated_write', 'stale')])
        seat = result['exec_seats'][0]
        self.assertEqual((seat['pool'], seat['model']), ('pool-z-free', 'model-free'))
        self.assertEqual((seat['credit_multiplier'], seat['cost_source']),
                         (0.0, 'config_model'))

    def test_package_free_first_probes_free_when_paid_base_and_readonly_cover_pool(self):
        models = [
            {'pool': 'pool-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-free', 'model_id': 'model-free',
             'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
            {'pool': 'pool-free', 'model_id': 'model-audit',
             'origin_family': 'fam-audit', 'capability_tier': 'tier_s1'},
        ]
        executors = self._package_executors(
            models, work_indices=(0, 1), ask_indices=(2,))
        quota = {
            ('pool-paid', 'model-paid'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8},
            ('pool-free', 'model-free'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-free', 'model-audit'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        record_evidence(self.root, pool='pool-paid', model='model-paid',
                        evidence_tier='verified_isolated_write',
                        now_ts=_NOW - 100, ttl_seconds=3600)
        record_evidence(self.root, pool='pool-free', model='model-audit',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=_NOW - 100, ttl_seconds=3600)
        record_evidence(self.root, pool='pool-free', model='model-free',
                        evidence_tier='verified_isolated_write',
                        now_ts=_NOW - 401, ttl_seconds=3600)
        mark_stale(self.root, pool='pool-free', model='model-free',
                   reason='failure:probe', now_ts=_NOW - 301)
        calls, state = [], self._budget_state()
        result = self._select_package(
            models=models, executors=executors,
            eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            audit_roles=('REVIEW-1',), quota_evidence=quota,
            prober=self._evidence_prober(calls=calls),
            probe_budget=1, probe_budget_state=state, pool_coverage_probe=True,
            selection_policy={
                'cost_balance_mode': 'free_first_weighted',
                'pool_usage_weights': {'pool-paid': 10.0, 'pool-free': 1.0}})
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual(calls, [
            ('pool-free', 'model-free', 'verified_isolated_write', 'stale')])
        self.assertEqual(result['exec_seats'][0]['pool'], 'pool-free')
        self.assertEqual(result['exec_seats'][0]['credit_multiplier'], 0.0)
        self.assertEqual(result['audit_seats'][0]['pool'], 'pool-free')

    def test_package_free_first_failed_probe_is_not_usable_or_replaced_by_stale(self):
        models = [
            {'pool': 'pool-a-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-z-free', 'model_id': 'model-free',
             'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
        ]
        executors = self._package_executors(models, work_indices=(0, 1))
        quota = {
            ('pool-a-paid', 'model-paid'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8},
            ('pool-z-free', 'model-free'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        for model in models:
            self._stale_write(model['pool'], model['model_id'])
        calls, state = [], self._budget_state()
        result = self._select_package(
            models=models, executors=executors,
            eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            quota_evidence=quota,
            prober=self._failing_prober(calls=calls, failures=('pool-z-free',)),
            probe_budget=1, probe_budget_state=state, pool_coverage_probe=True,
            selection_policy={
                'cost_balance_mode': 'free_first_weighted',
                'pool_usage_weights': {'pool-a-paid': 10.0, 'pool-z-free': 1.0}})
        self.assertFalse(result['ok'])
        self.assertEqual([call[0] for call in calls], ['pool-z-free'])
        self.assertEqual(result.get('exec_seats', []), [])
        self.assertEqual(result['probe_budget']['remaining'], 0)
        self.assertEqual(result['probe_budget']['p1_used'], 1)
        valid = read_valid_evidence(self.root, now_ts=_NOW + 1)
        self.assertNotIn(('pool-z-free', 'model-free',
                          'verified_isolated_write'), valid)
        self.assertIn('probe_failed:probe_failed', {
            row['reason'] for row in result['skipped']['probe_or_evidence']})

    def test_package_free_first_failed_probe_keeps_valid_paid_base(self):
        models = [
            {'pool': 'pool-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-free', 'model_id': 'model-free',
             'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
        ]
        executors = self._package_executors(models, work_indices=(0, 1))
        quota = {
            ('pool-paid', 'model-paid'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8},
            ('pool-free', 'model-free'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        record_evidence(self.root, pool='pool-paid', model='model-paid',
                        evidence_tier='verified_isolated_write',
                        now_ts=_NOW - 100, ttl_seconds=3600)
        record_evidence(self.root, pool='pool-free', model='model-free',
                        evidence_tier='verified_isolated_write',
                        now_ts=_NOW - 401, ttl_seconds=3600)
        mark_stale(self.root, pool='pool-free', model='model-free',
                   reason='failure:probe', now_ts=_NOW - 301)
        calls, state = [], self._budget_state()
        result = self._select_package(
            models=models, executors=executors,
            eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            quota_evidence=quota,
            prober=self._failing_prober(calls=calls, failures=('pool-free',)),
            probe_budget=1, probe_budget_state=state, pool_coverage_probe=True,
            selection_policy={
                'cost_balance_mode': 'free_first_weighted',
                'pool_usage_weights': {'pool-paid': 10.0, 'pool-free': 1.0}})
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual([call[0] for call in calls], ['pool-free'])
        seat = result['exec_seats'][0]
        self.assertEqual((seat['pool'], seat['model']), ('pool-paid', 'model-paid'))
        self.assertEqual(seat['credit_multiplier'], 0.8)
        self.assertEqual(result['probe_budget']['remaining'], 0)

    def test_package_free_first_skips_ineligible_free_work_candidates(self):
        paid_pool, free_pool = 'pool-a-paid', 'pool-z-free'

        def run_case(case):
            models = [
                {'pool': paid_pool, 'model_id': 'model-paid',
                 'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
                {'pool': free_pool, 'model_id': 'model-free',
                 'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
            ]
            policy = {'cost_balance_mode': 'free_first_weighted',
                      'pool_usage_weights': {paid_pool: 10.0, free_pool: 1.0}}
            policy.update(case.get('policy', {}))
            quota = {
                (paid_pool, 'model-paid'): {
                    'quota_exhausted': False, 'credit_multiplier': 0.8},
                (free_pool, 'model-free'): case.get('free_quota', {
                    'quota_exhausted': False, 'credit_multiplier': 0.0}),
            }
            for model in models:
                self._stale_write(model['pool'], model['model_id'])
            calls, state = [], self._budget_state()
            result = self._select_package(
                models=models,
                executors=self._package_executors(models, work_indices=(0, 1)),
                eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
                quota_evidence=quota, prober=self._evidence_prober(calls=calls),
                probe_budget=1, probe_budget_state=state,
                pool_coverage_probe=True, selection_policy=policy,
                min_exec_rank=case.get('min_exec_rank', 1))
            self.assertTrue(result['ok'], (case['name'], result.get('hold')))
            self.assertEqual([call[0] for call in calls], [paid_pool],
                             case['name'])
            self.assertEqual(result['exec_seats'][0]['pool'], paid_pool,
                             case['name'])

        cases = (
            {'name': 'disabled',
             'policy': {'pool_gates': {free_pool: False}}},
            {'name': 'binding',
             'policy': {'role_model_bindings': {'EXEC-E3': 'model-paid'}}},
            {'name': 'capability', 'min_exec_rank': 2},
            {'name': 'quota',
             'free_quota': {'quota_exhausted': True, 'credit_multiplier': 0.0}},
            {'name': 'unknown_price',
             'free_quota': {'quota_exhausted': False}},
        )
        for case in cases:
            with self.subTest(case=case['name']):
                run_case(case)

    def test_package_free_first_skips_free_that_cannot_join_audit_family(self):
        models = [
            {'pool': 'pool-a-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-z-free', 'model_id': 'model-free',
             'origin_family': 'fam-shared', 'capability_tier': 'tier_e3'},
            {'pool': 'pool-r0', 'model_id': 'model-audit',
             'origin_family': 'fam-shared', 'capability_tier': 'tier_s1'},
        ]
        executors = self._package_executors(
            models, work_indices=(0, 1), ask_indices=(2,))
        quota = {
            ('pool-a-paid', 'model-paid'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8},
            ('pool-z-free', 'model-free'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-r0', 'model-audit'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        record_evidence(self.root, pool='pool-r0', model='model-audit',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=_NOW - 100, ttl_seconds=3600)
        for model in models[:2]:
            self._stale_write(model['pool'], model['model_id'])
        calls, state = [], self._budget_state()
        result = self._select_package(
            models=models, executors=executors,
            eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            audit_roles=('REVIEW-1',), quota_evidence=quota,
            prober=self._evidence_prober(calls=calls),
            probe_budget=1, probe_budget_state=state, pool_coverage_probe=True,
            selection_policy={
                'cost_balance_mode': 'free_first_weighted',
                'pool_usage_weights': {'pool-a-paid': 10.0, 'pool-z-free': 1.0}})
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual([call[0] for call in calls], ['pool-a-paid'])
        self.assertEqual(result['exec_seats'][0]['pool'], 'pool-a-paid')

    def test_other_cost_modes_keep_legacy_probe_order(self):
        models = [
            {'pool': 'pool-a-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-z-free', 'model_id': 'model-free',
             'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
        ]
        quota = {
            ('pool-a-paid', 'model-paid'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8},
            ('pool-z-free', 'model-free'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        for mode in ('weighted_then_cost', 'cost_first'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                saved_root, self.root = self.root, Path(temp)
                try:
                    executors = self._package_executors(
                        models, work_indices=(0, 1))
                    for model in models:
                        self._stale_write(model['pool'], model['model_id'])
                    calls, state = [], self._budget_state()
                    result = self._select_package(
                        models=models, executors=executors,
                        eligible=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
                        quota_evidence=quota,
                        prober=self._evidence_prober(calls=calls),
                        probe_budget=1, probe_budget_state=state,
                        pool_coverage_probe=True,
                        selection_policy={
                            'cost_balance_mode': mode,
                            'pool_usage_weights': {'pool-a-paid': 10.0,
                                                   'pool-z-free': 1.0}})
                    self.assertTrue(result['ok'], result.get('hold'))
                    self.assertEqual([call[0] for call in calls],
                                     ['pool-a-paid'])
                finally:
                    self.root = saved_root

    def test_plan_mode_keeps_legacy_probe_order(self):
        models = [
            {'pool': 'pool-a-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_s1'},
            {'pool': 'pool-z-free', 'model_id': 'model-free',
             'origin_family': 'fam-free', 'capability_tier': 'tier_s1'},
        ]
        executors = self._package_executors(
            models, work_indices=(), ask_indices=(0, 1))
        quota = {
            ('pool-a-paid', 'model-paid'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8},
            ('pool-z-free', 'model-free'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        for model in models:
            record_evidence(self.root, pool=model['pool'], model=model['model_id'],
                            evidence_tier='verified_readonly_invocation',
                            now_ts=_NOW - 100, ttl_seconds=3600)
            mark_stale(self.root, pool=model['pool'], model=model['model_id'],
                       reason='failure:probe', now_ts=_NOW - 50)
        calls, state = [], self._budget_state()
        result = self._select_package(
            models=models, executors=executors, eligible=(), purpose='plan',
            audit_roles=('PLAN',), quota_evidence=quota,
            prober=self._evidence_prober(calls=calls), probe_budget=1,
            probe_budget_state=state, pool_coverage_probe=True,
            selection_policy={
                'cost_balance_mode': 'free_first_weighted',
                'pool_usage_weights': {'pool-a-paid': 10.0, 'pool-z-free': 1.0}})
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual([call[0] for call in calls], ['pool-a-paid'])

    def test_non_package_free_first_keeps_legacy_probe_order(self):
        models = [
            {'pool': 'pool-a-paid', 'model_id': 'model-paid',
             'origin_family': 'fam-paid', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-z-free', 'model_id': 'model-free',
             'origin_family': 'fam-free', 'capability_tier': 'tier_e3'},
        ]
        script = self.root / 'probe-executor.py'
        script.write_text(_WRITE_PROBE, encoding='utf-8')
        executors = [
            {'pool': model['pool'], 'model_id': model['model_id'],
             'modes': ['work'], 'argv_template': [sys.executable, str(script)],
             'stdin_mode': 'prompt'}
            for model in models
        ]
        quota = {
            ('pool-a-paid', 'model-paid'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8},
            ('pool-z-free', 'model-free'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
        }
        for model in models:
            self._stale_write(model['pool'], model['model_id'])
        calls, state = [], self._budget_state()
        result = select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy({
                'cost_balance_mode': 'free_first_weighted',
                'pool_usage_weights': {'pool-a-paid': 10.0, 'pool-z-free': 1.0}}),
            executors=executors, exec_roles=('EXEC-E3',), audit_roles=(),
            now_ts=_NOW, quota_evidence=quota, ttl_seconds=600,
            pool_coverage_probe=True, probe_budget=1, probe_budget_state=state,
            prober=self._evidence_prober(calls=calls))
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual([call[0] for call in calls], ['pool-a-paid'])
        self.assertEqual(result['exec_seats'][0]['pool'], 'pool-a-paid')


if __name__ == '__main__':
    unittest.main()
