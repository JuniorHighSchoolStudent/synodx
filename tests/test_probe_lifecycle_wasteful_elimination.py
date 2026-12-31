"""Focused regressions for dispatch accounting and selection handoff."""

import json
import sys
import threading
import time
import unittest
import tempfile
from concurrent.futures import Future
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synodx.runtime.evidence import capability_evidence_catalog_cache as cache
from synodx.interfaces.cli import dispatch_audit_wave as wave
from synodx.interfaces.cli import dispatch_command as dispatch
from synodx.orchestration.dispatch import dispatch_seats as seats
from synodx.interfaces.cli import dispatch_wave
from synodx.orchestration.dispatch import business_dag_orchestrator as dag
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.storage.ledgers.store_project_capability_matrix import load_project_pool_deficits, load_project_pool_usage, mark_project_model_quota, record_project_pool_dispatch, resolve_project_matrix_path
from synodx.policy.routing.user_selection_policy import validate_selection_policy
from tests import test_readonly_repo_tool_access as audit_fixture


class DispatchLifecycleTests(unittest.TestCase):
    def test_wave_records_explicit_and_synthesized_advisory_sources(self):
        entry = {
            'spec': {}, 'requests': {}, 'sample_req': object(),
            'expected_roles': [], 'advisory_roles': ['ADVISORY-1'],
            'effective': {}, 'advisory_seats_enabled': True,
            'advisory_seat_count': 2, 'author_families': set(),
            'selection_policy': {}, 'effective_policy_digest': 'digest',
            'shortage_strategy': 'strict_hold', 'pool_concurrency_limits': {},
        }

        def synthesize(_wp, _requests, _sample, roles, _effective, _seen):
            roles.add('ADVISORY-2')

        with patch.object(wave, '_add_auto_advisory_requests', side_effect=synthesize), \
             patch.object(wave, '_build_role_requirements', return_value={}), \
             patch.object(wave.dc, '_audit_capability_policy', return_value={}):
            state = wave._build_wave_state('wp', entry, set())
        self.assertEqual(state['advisory_role_sources'], {
            'ADVISORY-1': 'explicit_required', 'ADVISORY-2': 'optional',
        })

    def test_stage_trait_forwarded_without_cascade(self):
        orchestrator = object.__new__(dag.BusinessDagOrchestrator)
        orchestrator.audit_seats = ()
        stage = {'min_exec_rank': 1, 'task_trait': 'analysis',
                 'eligible_exec_roles': ('EXEC-E2',), 'tainted': {'families': []}}
        with patch.object(dag, 'allocate_package_topology', return_value={}) as allocate:
            orchestrator._allocate_stage(stage, [], now_ts=1, max_credit_multiplier=None,
                recent_records=(), public_prior=None, project_id=None, failed=[],
                busy=set(), avail={}, policy_kwargs={})
        self.assertEqual(allocate.call_args.kwargs['task_trait'], 'analysis')

    def test_wave_scoped_and_legacy_cooldown(self):
        rows = [{'pool': 'p', 'model': 'm', 'evidence_tier': tier,
                 'executor_fingerprint': fingerprint}
                for tier, fingerprint in [('read', 'a'), ('write', 'a'), ('read', 'b')]]
        scoped = {('p', 'm', 'read', 'a'): {'evidence_tier': 'read', 'fingerprint': 'a'}}
        self.assertEqual(dispatch_wave._filter_cooled_candidates(rows, scoped), rows[1:])
        self.assertEqual(dispatch_wave._filter_cooled_candidates(rows, {('p', 'm'): {}}), [])

    def test_deficit_half_life_survives_reload_for_single_pool(self):
        with tempfile.TemporaryDirectory() as root:
            record_project_pool_dispatch(
                root, exec_pools=['B'], attempt_id='first', now_ts=100,
                exec_deficit_step={'eligible_pools': ['A', 'B'], 'selected_pool': 'B'})
            record_project_pool_dispatch(
                root, exec_pools=['B'], attempt_id='second', now_ts=100,
                exec_deficit_step={'eligible_pools': ['A', 'B'], 'selected_pool': 'B'})
            record_project_pool_dispatch(
                root, exec_pools=['A'], attempt_id='third', now_ts=86500,
                exec_deficit_step={'eligible_pools': ['A'], 'selected_pool': 'A'})
            deficits = load_project_pool_deficits(root, kind='exec')
            self.assertAlmostEqual(deficits['A']['deficit'], 0.5)

    def test_started_audit_is_idempotent_and_uses_seat_competitors(self):
        with tempfile.TemporaryDirectory() as root:
            step = {'eligible_pools': ['B', 'C'], 'selected_pool': 'B'}
            for _ in range(2):
                record_project_pool_dispatch(
                    root, audit_pools=['B'], attempt_id='review-attempt', now_ts=100,
                    audit_deficit_step=step, weights={'B': 1, 'C': 1, 'D': 1})
            usage = load_project_pool_usage(root, kind='audit')
            deficits = load_project_pool_deficits(root, kind='audit')
            self.assertEqual(usage['B'], 1)
            self.assertAlmostEqual(deficits['B']['deficit'], -0.5)
            self.assertAlmostEqual(deficits['C']['deficit'], 0.5)
            self.assertNotIn('D', deficits)

    def test_reservation_does_not_record_audit_usage(self):
        args = SimpleNamespace(no_record_usage=False, prior_pool_usage=None, now_ts=10)
        seat = {'pool': 'A', 'role': 'EXEC-E2', 'model': 'm'}
        result = {'exec_usage': {'A': 1}, 'audit_usage': {}}
        with patch.object(dispatch, 'record_project_pool_dispatch', return_value=result) as record:
            dispatch._pre_record(args, '.', seat, ['B'], attempt_id='attempt-1')
        self.assertEqual(record.call_args.kwargs['audit_reservations'], ['B'])
        self.assertNotIn('audit_pools', record.call_args.kwargs)
        self.assertEqual(record.call_args.kwargs['attempt_id'], 'attempt-1')

    def test_family_tokens_split_and_empty_list_is_allowed(self):
        self.assertEqual(dispatch._normalize_audit_families(['a,b', ' c ']), {'a', 'b', 'c'})
        self.assertEqual(dispatch._normalize_audit_families([]), set())
        with self.assertRaises(ValueError):
            dispatch._normalize_audit_families(['a,,b'])

    def test_wave_passes_winning_role_competitors_to_request(self):
        seat = {'role': 'REVIEW-1', 'pool': 'B', 'model': 'm'}
        mapping = {'REVIEW-1': ['B', 'C'], 'SUP-1': ['D']}
        result = {'ok': True, 'allocation': {'eligible_competing_pools_by_seat': mapping},
                  'audit_seats': [seat]}
        state = {'sample_req': SimpleNamespace(), 'role_excluded_profiles': {}}
        with patch.object(wave, '_select_remaining', return_value=result):
            selected = wave._select_for_state(state, ['REVIEW-1'], set(), set(), {})
        cloned = wave._clone_request_for_seat(SimpleNamespace(), 'REVIEW-1',
                                              selected['audit_seats'][0])
        self.assertEqual(cloned._eligible_competing_pools_by_seat, mapping)
        self.assertEqual(dispatch._deficit_step_for_seat(
            {'eligible_competing_pools_by_seat': mapping}, 'REVIEW-1', 'B'),
            {'eligible_pools': ['B', 'C'], 'selected_pool': 'B'})

    def _invoke_audit_attempt(self, root, args, executor_fn):
        fields = {'role': 'REVIEW-1', 'pool': 'B', 'model': 'm',
                  'slice_id': 's1', 'wp_id': 'wp1',
                  '_eligible_competing_pools_by_seat': None}
        with patch.object(dispatch, 'run_declarative_executor',
                          side_effect=executor_fn), \
             patch.object(dispatch, '_audit_emit_telemetry'), \
             patch.object(dispatch, '_audit_after_run', return_value=({'ok': True}, 0)):
            return dispatch._run_audit_single_attempt(
                args, root, {'effective': {}}, {}, 'digest', fields,
                'family-x', {}, 'prompt', None, 'task.txt', 100)

    def test_audit_accounting_only_after_spawn_with_stable_attempt_id(self):
        def raise_before_spawn(*_a, **_kw):
            raise OSError('spawn failed')

        def not_started(*_a, **_kw):
            return {'process_spawned': False, 'ok': False,
                    'error_code': 'executor_not_started'}

        def started(*_a, **_kw):
            return {'process_spawned': True, 'ok': True,
                    'reply_text': 'ok', 'exit_code': 0}

        with tempfile.TemporaryDirectory() as root:
            args = SimpleNamespace(no_record_usage=False, now_ts=100,
                                   evidence_ttl_seconds=None,
                                   _audit_attempt_id='stable-audit-1')
            self._invoke_audit_attempt(root, args, raise_before_spawn)
            self._invoke_audit_attempt(root, args, not_started)
            self.assertEqual(load_project_pool_usage(root, kind='audit'), {})
            self.assertEqual(load_project_pool_deficits(root, kind='audit'), {})
            self._invoke_audit_attempt(root, args, started)
            self._invoke_audit_attempt(root, args, started)
            self.assertEqual(load_project_pool_usage(root, kind='audit').get('B'), 1)

    def test_audit_generates_and_caches_stable_attempt_id(self):
        def started(*_a, **_kw):
            return {'process_spawned': True, 'ok': True,
                    'reply_text': 'ok', 'exit_code': 0}

        with tempfile.TemporaryDirectory() as root:
            args = SimpleNamespace(no_record_usage=False, now_ts=100,
                                   evidence_ttl_seconds=None)
            self._invoke_audit_attempt(root, args, started)
            generated = getattr(args, '_audit_attempt_id', None)
            self.assertTrue(isinstance(generated, str) and generated.strip())
            self._invoke_audit_attempt(root, args, started)
            self.assertEqual(getattr(args, '_audit_attempt_id', None), generated)
            self.assertEqual(load_project_pool_usage(root, kind='audit').get('B'), 1)

    def test_audit_receipt_and_result_report_spawn_state(self):
        with tempfile.TemporaryDirectory() as root:
            ids = set()
            for spawned in (True, False):
                args = SimpleNamespace(no_record_usage=True, now_ts=100,
                                       evidence_ttl_seconds=None)
                outcome = {'process_spawned': spawned, 'ok': spawned}
                receipt, _, result, _, _ = self._invoke_audit_attempt(
                    root, args, lambda *_a, **_kw: outcome)
                self.assertIs(receipt['process_spawned'], spawned)
                self.assertIs(result['process_spawned'], spawned)
                self.assertTrue(isinstance(receipt['attempt_id'], str)
                                and receipt['attempt_id'].strip())
                self.assertEqual(receipt['attempt_id'], result['attempt_id'])
                ids.add(receipt['attempt_id'])
            self.assertEqual(len(ids), 2)

    def test_concurrent_sharded_cache_saves_preserve_all_pools(self):
        specs = [{'pool': 'pool-a', 'cmd': 'a'}, {'pool': 'pool-b', 'cmd': 'b'}]
        stamps = {'pool-a': 1000.0, 'pool-b': 2000.0}
        real_merge = cache._merge_shards

        def slow_merge(*a, **kw):
            time.sleep(0.03)
            return real_merge(*a, **kw)

        with tempfile.TemporaryDirectory() as root:
            barrier = threading.Barrier(2)
            saved = []

            def save(pool):
                barrier.wait()
                saved.append(cache.save_sharded_catalog_cache(
                    root, specs=specs, results={pool: {'ok': True}},
                    now=stamps[pool]))

            with patch.object(cache, '_merge_shards', side_effect=slow_merge):
                threads = [threading.Thread(target=save, args=(pool,))
                           for pool in ('pool-a', 'pool-b')]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)
            self.assertEqual(saved, [True, True])
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            payload = json.loads(
                cache.catalog_cache_path(root).read_text(encoding='utf-8'))
            pools = payload['pools']
            self.assertEqual(set(pools), {'pool-a', 'pool-b'})
            for pool, stamp in stamps.items():
                self.assertEqual(pools[pool]['cached_at_epoch'], stamp)
                self.assertEqual(pools[pool]['result'], {'ok': True})

    def test_s2_3_r1_01_tier_s1_work_candidate_enters_coverage_probe(self):
        self.assertTrue(seats._coverage_item_allowed(
            {'kind': 'exec', 'tier': 'tier_s1'}, {'exec_roles': ('EXEC-E1',)}))
        self.assertTrue(seats._coverage_item_allowed(
            {'kind': 'exec', 'tier': 'tier_s2'}, {'exec_roles': ('EXEC-E2',)}))
        self.assertTrue(seats._coverage_item_allowed(
            {'kind': 'exec', 'tier': 'tier_s3'}, {'exec_roles': ('EXEC-E3',)}))
        models = [{'pool': 'pool-s', 'model_id': 'm-s', 'runtime': 'pool-s',
                   'origin_family': 'fam-s', 'capability_tier': 'tier_s1',
                   'available': True, 'model_source': 'official'}]
        executors = [{'pool': 'pool-s', 'model_id': 'm-s',
                      'modes': ['work', 'ask'], 'declared_readonly': False,
                      'argv_template': [sys.executable, '-c', 'pass'],
                      'stdin_mode': 'prompt'}]
        planned = []

        def prober(items, **_kwargs):
            planned.extend(items)
            for item in items:
                record_evidence(root, pool=item['pool'], model=item['model'],
                                evidence_tier=item['evidence_tier'],
                                now_ts=100, ttl_seconds=3600)
            return [{'pool': i['pool'], 'model': i['model'],
                     'evidence_tier': i['evidence_tier'], 'ok': True,
                     'failure_reason': None} for i in items]

        with tempfile.TemporaryDirectory() as root, \
             patch.object(seats, '_run_allocation', wraps=seats._run_allocation) as allocate:
            result = seats.select_seats(
                root, models=models, selection_policy=validate_selection_policy(None),
                executors=executors, exec_roles=('EXEC-E1',), audit_roles=(),
                now_ts=100, quota_evidence={('pool-s', 'm-s'): {
                    'quota_exhausted': False, 'credit_multiplier': 0.5}},
                prober=prober, pool_coverage_probe=True, probe_budget=12,
                formal_expected_cost=10.0, advisory_budget_remaining=1.5,
                require_advisory=False)
        forwarded = allocate.call_args.args[1]
        self.assertEqual(forwarded['formal_expected_cost'], 10.0)
        self.assertEqual(forwarded['advisory_budget_remaining'], 1.5)
        self.assertIs(forwarded['require_advisory'], False)
        self.assertTrue(any(i['tier'] == 'tier_s1'
                            and i['evidence_tier'] == 'verified_isolated_write'
                            for i in planned), planned)
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual(result['exec_seats'][0]['pool'], 'pool-s')

    def test_int_01_disabled_auto_call_pool_binding_cannot_be_borrowed(self):
        models = [{'pool': 'pool-a', 'model_id': 'm1', 'runtime': 'pool-a',
                   'origin_family': 'fam-a', 'capability_tier': 'tier_e2',
                   'available': True, 'model_source': 'official'},
                  {'pool': 'pool-b', 'model_id': 'm2', 'runtime': 'pool-b',
                   'origin_family': 'fam-b', 'capability_tier': 'tier_e2',
                   'available': True, 'model_source': 'official'}]
        executors = [{'pool': r['pool'], 'model_id': r['model_id'],
                      'modes': ['work', 'ask'], 'declared_readonly': False,
                      'argv_template': [sys.executable, '-c', 'pass'],
                      'stdin_mode': 'prompt'} for r in models]
        policy = validate_selection_policy({
            'pool_model_controls': {'pool-a': {'default_auto_call': False}},
            'role_model_bindings': {'EXEC-E1': 'profile:pool-a:m1'}})
        quota = {(r['pool'], r['model_id']): {'quota_exhausted': False,
                                             'credit_multiplier': 0.5}
                 for r in models}
        with tempfile.TemporaryDirectory() as root:
            for row in models:
                record_evidence(root, pool=row['pool'], model=row['model_id'],
                                evidence_tier='verified_isolated_write',
                                now_ts=100, ttl_seconds=3600)
            result = seats.select_seats(
                root, models=models, selection_policy=policy, executors=executors,
                exec_roles=('EXEC-E2',), audit_roles=(), now_ts=100,
                quota_evidence=quota)
        self.assertTrue(result['ok'], result.get('hold'))
        chosen = result['exec_seats'][0]
        self.assertEqual((chosen['pool'], chosen['model']), ('pool-b', 'm2'))

    def _audit_deficit_fixture(self, root, *, seed_evidence=True):
        now = int(time.time())
        config_dir = Path(root) / 'coordination'
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / 'project-config.json').write_text(json.dumps({
            'schema': 'project-coop-config/1', 'project_id': 'p1',
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
            'model_credit_multipliers': {'pool-a:m-a': 0.5, 'pool-b:m-b': 0.5},
            'cost_balance_mode': 'weighted_then_cost',
        }), encoding='utf-8')
        pairs = (('pool-a', 'm-a', 'fam-a'), ('pool-b', 'm-b', 'fam-b'))
        models = [{'pool': p, 'model_id': m, 'runtime': p, 'origin_family': f,
                   'capability_tier': 'tier_s1', 'available': True,
                   'model_source': 'official'} for p, m, f in pairs]
        executors = [{'pool': p, 'model_id': m, 'modes': ['ask'],
                      'declared_readonly': True,
                      'argv_template': [sys.executable, '-c', 'pass'],
                      'stdin_mode': 'prompt'} for p, m, _f in pairs]
        for p, m, _f in pairs:
            if seed_evidence:
                record_evidence(root, pool=p, model=m,
                                evidence_tier='verified_readonly_invocation',
                                now_ts=now - 10, ttl_seconds=3600)
            mark_project_model_quota(root, p, m, quota_exhausted=False,
                                     source='verified_evidence', now_ts=now - 10)
        return models, executors, now

    def _record_audit_deficit(self, root, pool, model, now, rnd):
        record_project_pool_dispatch(
            root, audit_pools=[pool], role='REVIEW-1', model=model,
            now_ts=now + 10 * rnd, attempt_id=f'audit-attempt-{rnd}',
            audit_deficit_step={'eligible_pools': ['pool-a', 'pool-b'],
                                'selected_pool': pool},
            weights={'pool-a': 1.0, 'pool-b': 1.0})

    def _set_audit_deficits(self, root, values, now):
        path = resolve_project_matrix_path(root)
        document = json.loads(path.read_text(encoding='utf-8'))
        document['pool_deficits']['audit'] = {
            pool: {'deficit': deficit, 'updated_at': now}
            for pool, deficit in values.items()}
        path.write_text(json.dumps(document), encoding='utf-8')

    def test_s2_3_r1_02_audit_wave_consumes_persisted_audit_deficits(self):
        with tempfile.TemporaryDirectory() as root:
            models, executors, now = self._audit_deficit_fixture(root)
            req = SimpleNamespace(project_root=root, policy=None, probe_budget=12)
            picks, decayed = [], []
            for rnd in range(3):
                if rnd == 2:
                    self._set_audit_deficits(
                        root, {'pool-a': 1.0, 'pool-b': -1.0}, now)
                with patch.object(dispatch, '_scan_project', return_value={'models': models}), \
                     patch.object(dispatch, '_load_executors', return_value=executors), \
                     patch.object(wave.time, 'time', return_value=now):
                    res = wave._select_remaining(
                        req, ('REVIEW-1',), ('fam-author',), set(), {})
                self.assertTrue(res['ok'], res.get('hold'))
                allocation = res['allocation']
                competing = allocation['eligible_competing_pools_by_seat']['REVIEW-1']
                self.assertEqual(competing, ['pool-a', 'pool-b'])
                picked = res['audit_seats'][0]['pool']
                picks.append(picked)
                decayed.append(allocation['selection_diagnostics'].get(
                    'decayed_audit_deficits'))
                if rnd == 0:
                    self.assertEqual(dispatch._deficit_step_for_seat(
                        allocation, 'REVIEW-1', picked),
                        {'eligible_pools': competing, 'selected_pool': picked})
                    self._record_audit_deficit(
                        root, picked, res['audit_seats'][0]['model'], now, rnd)
                    deficits = load_project_pool_deficits(root, kind='audit')
                    self.assertLess(deficits['pool-a']['deficit'], 0)
                    self.assertGreater(deficits['pool-b']['deficit'], 0)
            self.assertEqual(decayed[1], {'pool-a': -0.5, 'pool-b': 0.5})
            self.assertEqual(decayed[2], {'pool-a': 1.0, 'pool-b': -1.0})
            self.assertEqual(picks, ['pool-a', 'pool-b', 'pool-a'])

    def test_int_r2_b01_audit_auto_seat_consumes_persisted_audit_deficits(self):
        with tempfile.TemporaryDirectory() as root:
            models, executors, now = self._audit_deficit_fixture(root)
            view = dispatch._config_view_for_args(root, SimpleNamespace(policy=None))
            args = SimpleNamespace(policy=None, prior_pool_usage=None, probe_budget=12,
                                   now_ts=now, refresh_stale=False, quota_evidence=None,
                                   evidence_ttl_seconds=None, max_credit_multiplier=None,
                                   executors=None)
            seat_req = {'required_tool_access': 'any',
                        'require_sensitive_read_isolation': False}
            author_ctx = {'effective_tainted': ['fam-author'],
                          'formal_exclude_families': ['fam-author'],
                          'same_origin_families': ['fam-author'],
                          'formal_seat_families': ['fam-author']}
            picks = []
            for rnd in range(3):
                if rnd == 2:
                    self._set_audit_deficits(
                        root, {'pool-a': 1.0, 'pool-b': -1.0}, now)
                fields = {'role': 'REVIEW-1'}
                with patch.object(dispatch, '_scan_project', return_value={'models': models}), \
                     patch.object(dispatch, '_load_executors', return_value=executors):
                    pool, model, _degraded = dispatch._select_audit_seat_auto(
                        root, args, view, fields, seat_req, author_ctx, now)
                self.assertEqual(fields['_eligible_competing_pools_by_seat']['REVIEW-1'],
                                 ['pool-a', 'pool-b'])
                picks.append(pool)
                if rnd == 0:
                    self._record_audit_deficit(root, pool, model, now, rnd)
                    deficits = load_project_pool_deficits(root, kind='audit')
                    self.assertLess(deficits['pool-a']['deficit'], 0)
                    self.assertGreater(deficits['pool-b']['deficit'], 0)
            self.assertEqual(picks, ['pool-a', 'pool-b', 'pool-a'])


    def _cap_wave_state(self, root, sources):
        requests = {'REVIEW-1': SimpleNamespace(project_root=root, policy=None, probe_budget=12)}
        explicit = [role for role, source in sources.items() if source != 'optional']
        requests.update({role: SimpleNamespace() for role in explicit})
        entry = {
            'spec': {'inherited_exec_cost': 10.0}, 'requests': requests,
            'sample_req': requests['REVIEW-1'], 'expected_roles': ['REVIEW-1'],
            'advisory_roles': explicit, 'effective': {}, 'advisory_seats_enabled': True,
            'advisory_seat_count': len(sources), 'author_families': set(),
            'selection_policy': {'advisory_paid_cost_cap_ratio': 0.2},
            'effective_policy_digest': 'digest', 'shortage_strategy': 'strict_hold',
            'pool_concurrency_limits': {},
        }

        def synthesize(_wp, reqs, _sample, roles, _effective, _seen):
            for role, source in sources.items():
                if source == 'optional':
                    roles.add(role)
                    reqs[role] = SimpleNamespace()

        with patch.object(wave, '_add_auto_advisory_requests', side_effect=synthesize), \
             patch.object(wave, '_build_role_requirements', return_value={}), \
             patch.object(wave.dc, '_audit_capability_policy', return_value={}):
            return wave._build_wave_state('wp', entry, set())

    def _run_cap_wave(self, state, selector, *, native_selector=False):
        formal = {'profile_id': 'formal', 'pool': 'formal', 'family': 'formal',
                  'credit_multiplier': 0.0}
        formal_pick = ('REVIEW-1', 'formal', 'formal', 'formal', formal)
        orch = SimpleNamespace(claim_manager=SimpleNamespace(global_max_parallel=4))

        def execute(_wp, role, _req, seat, **_kwargs):
            return {'status': 'completed', 'profile_id': seat['profile_id'],
                    'process_spawned': True, 'attempt_id': role}

        selector_patch = (nullcontext() if selector is None else
            patch.object(wave.ds, 'select_seats', side_effect=selector) if native_selector else
            patch.object(wave, '_select_remaining_strict', side_effect=selector))
        with patch.object(wave, '_collect_occupancy', return_value=(set(), {}, 0)), \
             patch.object(wave, '_plan_package_subset', return_value=([formal_pick], True)), \
             patch.object(wave, '_execute_single_audit', side_effect=execute), selector_patch:
            return wave._run_locked_audit_wave(orch, {'wp': state}, set())

    @staticmethod
    def _paid_seat(cost, profile='paid'):
        return {'ok': True, 'advisory_seats': [{
            'profile_id': profile, 'pool': profile, 'family': profile,
            'credit_multiplier': cost}]}

    def test_optional_paid_over_cap_is_omitted_and_formal_completes(self):
        with tempfile.TemporaryDirectory() as root:
            state = self._cap_wave_state(root, {'ADVISORY-1': 'optional'})
            result = self._run_cap_wave(state, lambda *_a, **_k: self._paid_seat(2.1))
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['packages']['wp']['omitted_optional_advisory_roles'],
                         ['ADVISORY-1'])
        self.assertEqual(result['seats']['wp']['REVIEW-1']['status'], 'completed')

    def test_real_allocator_omits_optional_advisory_over_cap(self):
        with tempfile.TemporaryDirectory() as root:
            models, executors, _ = self._audit_deficit_fixture(root)
            state = self._cap_wave_state(root, {'ADVISORY-1': 'optional'})
            state['inherited_exec_cost'] = 1.0
            state['author_families'] = {'fam-a'}
            config = Path(root) / 'coordination' / 'project-config.json'
            data = json.loads(config.read_text(encoding='utf-8'))
            data.update(advisory_seats_enabled=True, advisory_seat_count=1,
                        advisory_paid_cost_cap_ratio=0.2)
            config.write_text(json.dumps(data), encoding='utf-8')
            with patch.object(dispatch, '_scan_project', return_value={'models': models}), \
                 patch.object(dispatch, '_load_executors', return_value=executors):
                result = self._run_cap_wave(state, None)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['packages']['wp']['omitted_optional_advisory_roles'], ['ADVISORY-1'])
        self.assertEqual(state['remaining_advisory_roles'], [])

    def _real_prespawn_audit(self, root, *, overflow=False):
        profile = audit_fixture._simple_readonly_profile(root)
        profile['argv_template'] = [str(Path(root) / 'missing-executable')]
        ctx = audit_fixture._prepare_audit_repo(root, executor=profile)
        audit_fixture._seed_readonly(ctx['repo'])
        args, _ = audit_fixture._parse_dispatch_args(ctx, extra=('--no-record-usage',))
        seat = {'profile_id': 'pool-a:model-a', 'pool': 'pool-a', 'model': 'model-a'}
        if overflow:
            cfg_p = Path(ctx['repo']) / 'coordination' / 'project-config.json'
            if cfg_p.is_file():
                cfg_d = json.loads(cfg_p.read_text(encoding='utf-8'))
                cfg_d.setdefault('audit_capability_policy', {})['allow_unmediated_readonly_overflow'] = True
                cfg_p.write_text(json.dumps(cfg_d), encoding='utf-8')
            requirement = {'requested_context_mode': 'auto', 'required_tool_access': 'any',
                           'effective_context_mode': 'packaged_repo'}
            with patch.object(dispatch, '_prepare_audit_prompt', return_value=(
                    '', None, None, 'overflow', True, False)):
                return wave._execute_single_audit('WP-1', 'ADVISORY-1', args, seat,
                    seat_requirement=requirement, author_families=['fam-a'])
        return wave._execute_single_audit('WP-1', 'ADVISORY-1', args, seat,
                                          author_families=['fam-a'])

    def test_real_file_not_found_releases_advisory_cost(self):
        with tempfile.TemporaryDirectory() as root:
            outcome = self._real_prespawn_audit(root)
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required'})
            state['locked_advisory_costs']['ADVISORY-1'] = 0.15
            state['locked_advisory_cost'] = 0.15
            wave._record_advisory_attempt_settlement(state, 'ADVISORY-1', 0.15, outcome)
        self.assertIn('FileNotFoundError', outcome['reason'])
        self.assertIs(outcome['process_spawned'], False)
        self.assertEqual(state['spent_advisory_cost'], 0.0)
        self.assertEqual(state['locked_advisory_cost'], 0.0)

    def test_missing_spawn_status_charges_only_completed_results(self):
        with tempfile.TemporaryDirectory() as root:
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required'})
            for status in ('failed', 'hold'):
                state['locked_advisory_costs']['ADVISORY-1'] = 0.15
                wave._record_advisory_attempt_settlement(
                    state, 'ADVISORY-1', 0.15, {'status': status})
            self.assertEqual(state['spent_advisory_cost'], 0.0)
            self.assertEqual(state['locked_advisory_cost'], 0.0)
            state['locked_advisory_costs']['ADVISORY-1'] = 0.15
            wave._record_advisory_attempt_settlement(
                state, 'ADVISORY-1', 0.15, {'status': 'completed'})
            self.assertEqual(state['spent_advisory_cost'], 0.15)

    def test_real_overflow_releases_cost_and_real_allocator_reroutes(self):
        with tempfile.TemporaryDirectory() as root:
            outcome = self._real_prespawn_audit(str(Path(root) / 'audit'), overflow=True)
            models, executors, _ = self._audit_deficit_fixture(root, seed_evidence=False)
            config = Path(root) / 'coordination' / 'project-config.json'
            data = json.loads(config.read_text(encoding='utf-8'))
            data.update(advisory_seats_enabled=True, advisory_seat_count=1,
                        advisory_paid_cost_cap_ratio=0.2,
                        model_credit_multipliers={'pool-a:m-a': 0.15, 'pool-b:m-b': 0.15})
            config.write_text(json.dumps(data), encoding='utf-8')
            for executor in executors:
                profile = audit_fixture._enforced_acp_profile(root)
                profile.update(pool=executor['pool'], model_id=executor['model_id'])
                executor.update(profile)
                record_evidence(root, pool=executor['pool'], model=executor['model_id'],
                    evidence_tier='verified_readonly_invocation', now_ts=int(time.time()),
                    ttl_seconds=3600, verified_tool_access='readonly_repo',
                    verified_sensitive_read_isolation='enforced',
                    executor_fingerprint=dispatch.compute_executor_fingerprint(executor, mode='ask'))
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required'})
            state['inherited_exec_cost'] = 1.0
            state['author_families'] = {'fam-a'}
            state['role_requirements']['ADVISORY-1'] = {
                'requested_context_mode': 'auto',
                'effective_context_mode': 'packaged_repo',
                'required_tool_access': 'any',
            }
            state['audit_capability_policy']['allow_unmediated_readonly_overflow'] = True
            state['overflow_budget'] = dispatch._OverflowBudget(1)
            state['locked_advisory_costs']['ADVISORY-1'] = 0.15
            state['locked_advisory_cost'] = 0.15
            wave._record_advisory_attempt_settlement(state, 'ADVISORY-1', 0.15, outcome)
            recovered = wave._try_wave_failure_recovery(
                'wp', 'ADVISORY-1', 'failed', 'failed', outcome, state, set(), {}, set())
            with patch.object(dispatch, '_scan_project', return_value={'models': models}), \
                 patch.object(dispatch, '_load_executors', return_value=executors):
                picks = wave._plan_advisory_picks(state, set(), {}, {}, set())
        self.assertIn('packaged_context_overflow_needs_reroute', outcome['reason'])
        self.assertIs(outcome['process_spawned'], False)
        self.assertTrue(recovered)
        self.assertEqual(state['spent_advisory_cost'], 0.0)
        self.assertEqual(state['locked_advisory_cost'], 0.0)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0][4]['credit_multiplier'], 0.15)

    def test_explicit_paid_over_cap_from_selector_holds_mixed_wave(self):
        with tempfile.TemporaryDirectory() as root:
            models, executors, _now = self._audit_deficit_fixture(root)
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required'})
            failure = {'ok': False, 'hold': 'advisory_paid_cost_cap_exceeded'}
            with patch.object(dispatch, '_scan_project', return_value={'models': models}), \
                 patch.object(dispatch, '_load_executors', return_value=executors):
                result = self._run_cap_wave(state, lambda *_a, **_k: failure,
                                            native_selector=True)
        self.assertEqual(result['status'], 'hold')
        self.assertEqual(result['code'], 'advisory_paid_cost_cap_exceeded')
        self.assertEqual(result['seats']['wp']['REVIEW-1']['status'], 'completed')
        self.assertEqual(result['packages']['wp']['omitted_optional_advisory_roles'], [])

    def test_explicit_paid_within_cap_completes_mixed_wave(self):
        with tempfile.TemporaryDirectory() as root:
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required'})
            result = self._run_cap_wave(state, lambda *_a, **_k: self._paid_seat(1.5))
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['seats']['wp']['ADVISORY-1']['status'], 'completed')
        self.assertEqual(result['packages']['wp']['spent_advisory_cost'], 1.5)

    def test_shortage_and_explicit_advisory_remain_required_on_cap(self):
        with tempfile.TemporaryDirectory() as root:
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required'})
            state['shortage_strategy'] = 'advisory_plus_2r1s_degraded'
            with patch.object(wave, '_select_for_state', return_value={
                    'ok': False, 'hold': 'advisory_paid_cost_cap_exceeded'}):
                self.assertFalse(wave._try_activate_shortage(state, ['REVIEW-1'], set()))
            self.assertEqual(state['advisory_role_sources']['ADVISORY-1'], 'shortage_required')
            result = wave._finalize_wave_results({'wp': state}, {'wp': {}}, {})
        self.assertEqual(result['status'], 'hold')
        self.assertEqual(result['code'], 'advisory_paid_cost_cap_exceeded')
        self.assertEqual(result['packages']['wp']['omitted_optional_advisory_roles'], [])

    def test_two_paid_advisory_seats_enforce_cumulative_cap(self):
        with tempfile.TemporaryDirectory() as root:
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required',
                                                'ADVISORY-2': 'explicit_required'})
            calls = iter(['paid-1', 'paid-2'])
            result = self._run_cap_wave(
                state, lambda *_a, **_k: self._paid_seat(1.1, next(calls)))
        self.assertEqual(result['status'], 'hold')
        self.assertEqual(result['code'], 'advisory_paid_cost_cap_exceeded')
        self.assertEqual(result['packages']['wp']['spent_advisory_cost'], 0.0)
        self.assertEqual(result['packages']['wp']['locked_advisory_cost'], 0.0)

    def test_partial_launch_replay_and_reroute_hold_settle_once(self):
        with tempfile.TemporaryDirectory() as root:
            state = self._cap_wave_state(root, {'ADVISORY-1': 'explicit_required'})
            role = 'ADVISORY-1'
            pending, seats_out = {'wp': state}, {'wp': {}}
            started = {'process_spawned': True, 'attempt_id': 'att-1',
                       'status': 'failed', 'reason': 'transient_failure'}
            active_profiles, active_pools, isolated = {'paid'}, {'paid': 1}, set()
            for outcome in (started, started, {
                    'process_spawned': False, 'attempt_id': 'att-2', 'status': 'hold'}):
                state['locked_advisory_costs'][role] = 1.0
                state['locked_advisory_cost'] = 1.0
                future = Future()
                future.set_result(outcome)
                active = {future: ('wp', role, 'paid', 'paid')}
                with patch.object(wave, '_try_wave_failure_recovery', return_value=True), \
                     patch.object(wave, '_publish_terminal_seat_artifacts'):
                    wave._handle_completed_futures(
                        {future}, active, active_profiles, active_pools, isolated,
                        seats_out, pending, {})
            self.assertEqual(state['spent_advisory_attempts'], {'att-1': 1.0})
            wave._handle_advisory_cap(state, role)
            result = wave._finalize_wave_results(pending, seats_out, {})
        self.assertEqual(result['status'], 'hold')
        self.assertEqual(result['packages']['wp']['spent_advisory_cost'], 1.0)
        self.assertEqual(result['packages']['wp']['locked_advisory_cost'], 0.0)
        self.assertEqual(state['spent_advisory_attempts'], {'att-1': 1.0})


if __name__ == '__main__':
    unittest.main()
