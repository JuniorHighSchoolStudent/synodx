"""WP-G1 acceptance tests: weighted pool probe, ranking, CLI budget and audit dispatch."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.cli.dispatch_command import execute_dispatch_subcommand, register_dispatch_subcommand
from synodx.orchestration.dispatch.dispatch_probe import probe_items, probe_one
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.policy.config.layered_config_manager import LayeredConfigError, apply_config_patch, compute_effective_governance_policy_digest, load_effective_config
from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns, load_project_capability_matrix, resolve_project_matrix_path
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_NOW = 12345
_AUDIT_ROLES = ('REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2')


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def _model(pool, model, family, tier='tier_e2', **extra):
    return {'pool': pool, 'model_id': model, 'runtime': pool,
            'origin_family': family, 'capability_tier': tier,
            'model_source': 'official', **extra}


def _executors(models, *, modes=None, extra=None):
    rows = []
    for item in models:
        if modes is None:
            row_modes = ['ask', 'work']
            if item.get('capability_tier') in ('tier_s', 'tier_s1'):
                row_modes = ['ask']
        else:
            row_modes = list(modes)
        row = {'pool': item['pool'], 'model_id': item['model_id'],
               'modes': row_modes, 'argv_template': ['run'], 'stdin_mode': 'prompt'}
        if modes is None and item.get('capability_tier') in ('tier_s', 'tier_s1'):
            row['declared_readonly'] = True
        if extra:
            row.update(extra)
        rows.append(row)
    return rows


def _quota(models, cost=0.5):
    return {(item['pool'], item['model_id']): {
        'quota_exhausted': False, 'credit_multiplier': cost} for item in models}


def _recording_prober(calls, root=None, *, ttl=3600, fail=()):
    fail_set = set(fail)

    def prober(items, **_kwargs):
        rows = []
        for item in items:
            calls.append((item['pool'], item['model'], item['evidence_tier']))
            if item['pool'] in fail_set or item['model'] in fail_set:
                row = {'ok': False, 'failure_reason': 'probe_failed_test'}
            else:
                if root is not None:
                    record_evidence(
                        root, pool=item['pool'], model=item['model'],
                        evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                        ttl_seconds=ttl)
                row = {'ok': True, 'failure_reason': None}
            rows.append({'pool': item['pool'], 'model': item['model'],
                         'evidence_tier': item['evidence_tier'], **row})
        return rows
    return prober


def _writer_script(root: Path, reply: str) -> list:
    script = root / 'reply-executor.py'
    script.write_text(
        'import sys\nsys.stdin.buffer.read()\n'
        f'sys.stdout.write({reply!r})\n', encoding='utf-8')
    return [sys.executable, str(script)]


def _make_project(root: Path, models, executors, *, config=None):
    base = root / '.git' / 'synodx'
    _write(base / 'discovered-models.json', {'models': models})
    _write(base / 'turn-executors.json', {'executors': executors})
    project_config = {'schema': 'project-coop-config/1', 'project_id': 'sample',
                      'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2}
    if config:
        project_config.update(config)
    path = base / 'project-config.json'
    if project_config.get('mode') == 'observe':
        _write(path, project_config)
    else:
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(root, project_config, config_path=path,
                                 project_id=str(project_config.get('project_id') or 'sample'))
    return path


class _PoolCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.fake_home = self.root / '_home'
        self.fake_home.mkdir(parents=True, exist_ok=True)
        patcher = mock.patch.dict(
            os.environ, {'HOME': str(self.fake_home), 'USERPROFILE': str(self.fake_home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def select(self, models, *, executors=None, exec_roles=('EXEC-E2',),
               audit_roles=(), policy=None, quota=None, prober=None,
               pool_coverage_probe=True, probe_budget=4, probe_budget_state=None,
               active_cooldowns=None, now_ts=_NOW, prior=None, prior_audit=None,
               refresh_stale=False, ttl_seconds=3600):
        kwargs = {'prober': prober} if prober is not None else {}
        return select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy(policy or {}),
            executors=_executors(models) if executors is None else executors,
            exec_roles=exec_roles, audit_roles=audit_roles, now_ts=now_ts,
            refresh_stale=refresh_stale, ttl_seconds=ttl_seconds,
            quota_evidence=_quota(models) if quota is None else quota,
            pool_coverage_probe=pool_coverage_probe, probe_budget=probe_budget,
            probe_budget_state=probe_budget_state,
            active_cooldowns=active_cooldowns, prior_pool_usage=prior,
            prior_audit_usage=prior_audit, **kwargs)

    def run_cli(self, *argv):
        parser = argparse.ArgumentParser()
        register_dispatch_subcommand(parser.add_subparsers(dest='command', required=True))
        args = parser.parse_args(('dispatch', *argv))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_dispatch_subcommand(args)
        return code, json.loads(output.getvalue())

    def write_task(self, text='请实现功能并总结变更。'):
        path = self.root / 'task.md'
        path.write_text(text, encoding='utf-8')
        return str(path)


class PoolCoverageProbeTests(_PoolCase):
    def test_p01_zero_coverage_pool_probed_only_with_coverage_flag(self):
        models = [_model('pool-a', 'model-a', 'fam-a'),
                  _model('pool-b', 'model-b', 'fam-b'),
                  _model('pool-c', 'model-c', 'fam-c')]
        for model in models[:2]:
            record_evidence(self.root, pool=model['pool'], model=model['model_id'],
                            evidence_tier='verified_isolated_write',
                            now_ts=_NOW - 50, ttl_seconds=3600)
        calls = []
        enabled = self.select(models, prober=_recording_prober(calls))
        self.assertTrue(enabled['ok'], enabled.get('hold'))
        self.assertEqual([pool for pool, _model_id, _tier in calls], ['pool-c'])
        self.assertEqual(enabled['probe_budget']['p23_used'], 1)
        disabled_calls = []
        self.select(models, prober=_recording_prober(disabled_calls),
                    pool_coverage_probe=False)
        self.assertEqual(disabled_calls, [])

    def test_p02_excludes_disabled_zero_weight_and_default_false_pools(self):
        models = [_model('pool-disabled', 'model-disabled', 'fam-d'),
                  _model('pool-zero', 'model-zero', 'fam-z'),
                  _model('pool-noexec', 'model-noexec', 'fam-n'),
                  _model('pool-undeclared', 'model-u', 'fam-u')]
        policy = {
            'pool_gates': {'pool-disabled': False, 'pool-empty': True,
                           'pool-noexec': True},
            'pool_usage_weights': {
                'pool-zero': 0.0, 'pool-empty': 1.0, 'pool-noexec': 1.0},
            'default_pool_enabled': False,
        }
        executors = [item for item in _executors(models)
                     if item['pool'] not in ('pool-noexec', 'pool-undeclared')]
        calls = []
        result = self.select(models, executors=executors, policy=policy,
                             prober=_recording_prober(calls))
        probed_pools = {pool for pool, _model_id, _tier in calls}
        self.assertEqual(probed_pools, set())
        uncovered = {row['pool']: row['reason']
                     for row in result['uncovered_enabled_pools']}
        self.assertEqual(uncovered.get('pool-empty'), 'no_catalog_candidate')
        self.assertEqual(uncovered.get('pool-noexec'), 'no_executor_profile')
        for excluded in ('pool-disabled', 'pool-zero', 'pool-undeclared'):
            self.assertNotIn(excluded, uncovered)

    def test_p03_priority1_cold_start_six_probes_not_truncated_by_budget_four(self):
        models = [_model('pool-exec', 'model-exec', 'fam-exec', 'tier_e2')]
        models.extend(_model(f'pool-a{index}', f'model-a{index}', f'fam-a{index}',
                             'tier_s1') for index in range(5))
        calls = []
        result = self.select(
            models, exec_roles=('EXEC-E2',), audit_roles=_AUDIT_ROLES,
            prober=_recording_prober(calls, self.root), probe_budget=4)
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual(len(calls), 6)
        self.assertEqual(result['probe_budget']['p1_used'], 6)
        self.assertEqual(result['probe_budget']['remaining'], 0)
        self.assertEqual(result['probe_budget']['p23_used'], 0)
        self.assertEqual(len(result['audit_seats']), 5)

    def test_p03_cli_budget_validation_conflicts_and_uncapped_all_pools(self):
        models = [_model('pool-exec', 'model-exec', 'fam-exec', 'tier_e3')]
        models.extend(_model(f'pool-p{index}', f'model-p{index}', f'fam-p{index}')
                      for index in range(4))
        _make_project(self.root, models, _executors(models))
        base = ('--task-file', self.write_task(), '--exec-roles', 'EXEC-E3',
                '--project-root', str(self.root), '--now-ts', str(_NOW),
                '--audit-roles', '')
        for bad in ('-1', 'abc'):
            code, receipt = self.run_cli(*base, '--probe-budget', bad)
            self.assertEqual(code, 2)
            self.assertEqual(receipt['code'], 'invalid_probe_budget')
        code, receipt = self.run_cli(
            *base, '--probe-budget', '1', '--probe-all-pools')
        self.assertEqual(code, 2)
        self.assertEqual(receipt['code'], 'conflicting_probe_budget_flags')
        calls = []
        result = self.select(
            models, exec_roles=('EXEC-E3',), prober=_recording_prober(calls, self.root),
            probe_budget=None)
        self.assertEqual({pool for pool, _m, _t in calls},
                         {'pool-exec', 'pool-p0', 'pool-p1', 'pool-p2', 'pool-p3'})
        self.assertTrue(result['ok'], result.get('hold'))

    def test_m01_priority1_selects_minimum_cardinality_single_probe(self):
        """Only audit=D is needed; reverse-greedy must not keep exec=D + audit=A."""
        models = [
            _model('pool-a', 'model-a', 'fam-a', 'tier_e2'),
            _model('pool-b', 'model-b', 'fam-b', 'tier_s1'),
            _model('pool-c', 'model-c', 'fam-c', 'tier_s1'),
            _model('pool-d', 'model-d-audit', 'fam-a', 'tier_s1'),
            _model('pool-e', 'model-d-exec', 'fam-d', 'tier_e2'),
            _model('pool-f', 'model-d-audit', 'fam-d', 'tier_s1'),
        ]
        for item in models[:3]:
            record_evidence(
                self.root, pool=item['pool'], model=item['model_id'],
                evidence_tier=('verified_isolated_write' if item['pool'] == 'pool-a'
                               else 'verified_readonly_invocation'),
                now_ts=_NOW - 10, ttl_seconds=3600)
        calls = []
        result = self.select(
            models, exec_roles=('EXEC-E2',),
            audit_roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'),
            prober=_recording_prober(calls, self.root), probe_budget=1)
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual([model for _pool, model, _tier in calls],
                         ['model-d-audit'])
        self.assertEqual(result['probe_budget']['p1_used'], 1)

    def test_m01_priority1_minimality_with_more_than_twelve_candidates(self):
        """A size-one solution stays minimal even beyond the exhaustive-search limit."""
        models = [
            _model('pool-a', 'model-a', 'fam-a', 'tier_e2'),
            _model('pool-b', 'model-b', 'fam-b', 'tier_s1'),
            _model('pool-c', 'model-c', 'fam-c', 'tier_s1'),
            _model('pool-d', 'model-d-audit', 'fam-a', 'tier_s1'),
            _model('pool-e', 'model-d-exec', 'fam-d', 'tier_e2'),
            _model('pool-f', 'model-d-audit', 'fam-d', 'tier_s1'),
        ]
        models.extend(
            _model(f'pool-b-extra-{index}', f'model-b-extra-{index}', 'fam-b', 'tier_s1')
            for index in range(12))
        for item in models[:3]:
            record_evidence(
                self.root, pool=item['pool'], model=item['model_id'],
                evidence_tier=('verified_isolated_write' if item['pool'] == 'pool-a'
                               else 'verified_readonly_invocation'),
                now_ts=_NOW - 10, ttl_seconds=3600)
        calls = []
        result = self.select(
            models, exec_roles=('EXEC-E2',),
            audit_roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'),
            prober=_recording_prober(calls, self.root), probe_budget=1)
        self.assertGreater(len(models) - 3, 12)
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual([model for _pool, model, _tier in calls],
                         ['model-d-audit'])
        self.assertEqual(result['probe_budget']['p1_used'], 1)

    def test_p1_preserves_role_bound_duplicate_class_across_candidate_counts(self):
        """REVIEW-1 r3: collapse must not drop the unique bound EXEC-E2 model."""
        for total in (5, 13, 15):
            with self.subTest(total=total), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                models = [
                    _model('pool-exec', 'model-a', 'fam-a', 'tier_e2'),
                    _model('pool-exec', 'model-z', 'fam-a', 'tier_e2'),
                    _model('pool-b', 'model-b', 'fam-b', 'tier_s1'),
                    _model('pool-c', 'model-c', 'fam-c', 'tier_s1'),
                    _model('pool-d', 'model-d', 'fam-d', 'tier_s1'),
                ]
                models.extend(
                    _model(f'pool-extra-{index}', f'model-extra-{index}',
                           f'fam-extra-{index}', 'tier_e2')
                    for index in range(total - 5))
                calls = []
                result = select_seats(
                    root, models=models,
                    selection_policy=validate_selection_policy(
                        {'role_model_bindings': {'EXEC-E2': 'model-z'}}),
                    executors=_executors(models), exec_roles=('EXEC-E2',),
                    audit_roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'), now_ts=_NOW,
                    quota_evidence=_quota(models), pool_coverage_probe=True,
                    probe_budget=4, prober=_recording_prober(calls, root))
                self.assertEqual(len(models), total)
                self.assertIsNone(result.get('hold'))
                self.assertTrue(result['ok'])
                exec_seats = {row['role']: row for row in result['exec_seats']}
                self.assertEqual(exec_seats['EXEC-E2']['model'], 'model-z')
                self.assertEqual(result['probe_budget']['p1_used'], 4)

    def test_p08_conflicting_audit_family_is_deprioritized_for_family_d(self):
        models = [
            _model('pool-exec', 'model-exec', 'fam-a', 'tier_e2'),
            _model('pool-same', 'model-same', 'fam-a', 'tier_s1'),
            _model('pool-b', 'model-b', 'fam-b', 'tier_s1'),
            _model('pool-c', 'model-c', 'fam-c', 'tier_s1'),
            _model('pool-d', 'model-d', 'fam-d', 'tier_s1'),
        ]
        for item in models[:4]:
            if item['pool'] != 'pool-d':
                tier = ('verified_isolated_write' if item['pool'] == 'pool-exec'
                        else 'verified_readonly_invocation')
                record_evidence(self.root, pool=item['pool'], model=item['model_id'],
                                evidence_tier=tier, now_ts=_NOW - 10, ttl_seconds=3600)
        calls = []
        result = self.select(
            models, exec_roles=('EXEC-E2',),
            audit_roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'),
            prober=_recording_prober(calls, self.root), probe_budget=1)
        self.assertTrue(result['ok'], result.get('hold'))
        probed_models = [model for _pool, model, _tier in calls]
        self.assertEqual(probed_models, ['model-d'])
        self.assertNotIn('model-same', probed_models)

    def test_p03_p11_budget_zero_disables_all_probes_including_priority1(self):
        models = [_model('pool-exec', 'model-exec', 'fam-exec', 'tier_e2')]
        models.extend(_model(f'pool-a{index}', f'model-a{index}', f'fam-a{index}',
                             'tier_s1') for index in range(5))
        calls = []
        result = self.select(
            models, exec_roles=('EXEC-E2',), audit_roles=_AUDIT_ROLES,
            prober=_recording_prober(calls, self.root), probe_budget=0)
        self.assertEqual(calls, [])
        self.assertFalse(result['ok'])
        deferred = [row for row in result['skipped']['probe_or_evidence']
                    if row['reason'] == 'probe_budget_deferred']
        self.assertEqual(len(deferred), 6)
        self.assertEqual(result['probe_budget']['remaining'], 0)
        self.assertTrue(all(row['reason'] == 'probe_budget_deferred'
                            for row in result['uncovered_enabled_pools']))

    def test_p11_config_budget_zero_disables_all_probes_through_cli(self):
        models = [_model('pool-exec', 'model-exec', 'fam-exec', 'tier_e2')]
        _make_project(self.root, models, _executors(models),
                      config={'probe_budget_per_dispatch': 0,
                              'quorum_min_reviewers': 2,
                              'quorum_min_supervisors': 1})
        base = ('--task-file', self.write_task(), '--exec-roles', 'EXEC-E2',
                '--project-root', str(self.root), '--now-ts', str(_NOW),
                '--audit-roles', '')
        for extra in ((), ('--probe-budget', '0')):
            code, receipt = self.run_cli(*base, *extra)
            self.assertEqual(code, 1)
            self.assertEqual(receipt['status'], 'hold')
            self.assertEqual(receipt['probe_budget']['remaining'], 0)
            self.assertEqual(receipt['probe_budget']['p1_used'], 0)
            reasons = {row['reason']
                       for row in receipt['skipped']['probe_or_evidence']}
            self.assertIn('probe_budget_deferred', reasons)
            uncovered = receipt['scheduling_decision']['uncovered_enabled_pools']
            self.assertTrue(any(row['reason'] == 'probe_budget_deferred'
                                for row in uncovered))


class CooldownAndProbeContractTests(_PoolCase):
    def test_p05_probe_failure_persists_300s_cooldown_and_routes_to_healthy_pool(self):
        models = [_model('pool-high', 'model-high', 'fam-high'),
                  _model('pool-low', 'model-low', 'fam-low')]
        policy = {'pool_usage_weights': {'pool-high': 3.0, 'pool-low': 1.0}}
        calls = []
        first = self.select(models, policy=policy, probe_budget=1,
                            prober=_recording_prober(calls, fail={'pool-high'}))
        self.assertEqual([pool for pool, _m, _t in calls], ['pool-high'])
        self.assertFalse(first['ok'])
        document = load_project_capability_matrix(self.root)
        row = next(iter(document['model_cooldowns'].values()))
        self.assertEqual(row['cooldown_reason'], 'probe_failed')
        self.assertEqual(row['cooldown_until'], _NOW + 300)
        second_calls = []
        cooldowns = load_project_active_cooldowns(self.root, now_ts=_NOW + 1)
        second = self.select(
            models, policy=policy, probe_budget=1, active_cooldowns=cooldowns,
            now_ts=_NOW + 1, prober=_recording_prober(second_calls, self.root))
        self.assertEqual([pool for pool, _m, _t in second_calls], ['pool-low'])
        self.assertTrue(second['ok'], second.get('hold'))

    def test_p05_cooldown_expiry_restores_probe_and_success_clears_it(self):
        models = [_model('pool-high', 'model-high', 'fam-high')]
        calls = []
        self.select(models, probe_budget=1,
                    prober=_recording_prober(calls, fail={'pool-high'}))
        self.assertTrue(load_project_active_cooldowns(self.root, now_ts=_NOW + 1))
        self.assertEqual(load_project_active_cooldowns(self.root, now_ts=_NOW + 301), {})
        calls.clear()
        result = self.select(
            models, probe_budget=1, now_ts=_NOW + 301,
            active_cooldowns=load_project_active_cooldowns(self.root, now_ts=_NOW + 301),
            prober=_recording_prober(calls, self.root))
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual(len(calls), 1)
        document = load_project_capability_matrix(self.root)
        self.assertEqual(document.get('model_cooldowns') or {}, {})

    def test_p05_corrupt_matrix_cooldown_failure_is_visible_warning(self):
        models = [_model('pool-high', 'model-high', 'fam-high')]
        matrix_path = resolve_project_matrix_path(self.root)
        matrix_path.parent.mkdir(parents=True, exist_ok=True)
        matrix_path.write_text('{not-json', encoding='utf-8')
        calls = []
        result = self.select(models, probe_budget=1,
                             prober=_recording_prober(calls, fail={'pool-high'}))
        self.assertFalse(result['ok'])
        warnings = result['warnings']
        self.assertTrue(any(entry['code'] == 'cooldown_record_failed'
                            and entry['pool'] == 'pool-high'
                            and entry['model_id'] == 'model-high'
                            for entry in warnings))
        diagnostics = result['selection_diagnostics']['filtered_out']
        self.assertTrue(any(row['pool'] == 'pool-high'
                            and 'probe_failed' in row['reasons']
                            for row in diagnostics))

    def test_p06_pool_semaphore_and_single_item_exception_isolation(self):
        import threading
        import time

        items = [{'pool': 'pool-serial', 'model': f'm{index}',
                  'evidence_tier': 'verified_isolated_write',
                  'reason': 'missing', 'now_ts': _NOW} for index in range(4)]
        state = {'active': 0, 'peak': 0}
        guard = threading.Lock()

        def fake_probe_one(item, **_kwargs):
            if item['model'] == 'm2':
                raise RuntimeError('boom')
            with guard:
                state['active'] += 1
                state['peak'] = max(state['peak'], state['active'])
            time.sleep(0.03)
            with guard:
                state['active'] -= 1
            return {'ok': True, 'failure_reason': None}

        with mock.patch('synodx.orchestration.dispatch.dispatch_probe.probe_one', side_effect=fake_probe_one):
            rows = probe_items(items, executors=None, project_root=self.root,
                               max_workers=4,
                               pool_concurrency_limits={'pool-serial': 1})
        self.assertEqual(state['peak'], 1)
        self.assertEqual(len(rows), 4)
        self.assertFalse(rows[2]['ok'])
        self.assertIn('boom', rows[2]['failure_reason'])
        self.assertEqual([row['ok'] for row in rows if row['model'] != 'm2'],
                         [True, True, True])

    def test_p07_readonly_reply_contract_rejects_false_positives_and_alias_identity(self):
        executor = {'pool': 'pool-a', 'model_id': 'model-a', 'modes': ['ask'],
                    'argv_template': ['run'], 'declared_readonly': True}
        item = {'pool': 'pool-a', 'model': 'model-a', 'evidence_tier':
                'verified_readonly_invocation', 'now_ts': _NOW}
        for reply in ('', 'Error: PROBE-OK', 'not PROBE-OK',
                      'cannot reply PROBE-OK', 'failed: PROBE-OK',
                      'Connectivity check: please reply with exactly PROBE-OK and '
                      'do not read or modify any files.'):
            with self.subTest(reply=reply):
                outcome = {'ok': True, 'reply_text': reply, 'error_code': None}
                with mock.patch('synodx.orchestration.dispatch.dispatch_probe._run', return_value=outcome):
                    result = probe_one(item, executors=[executor], project_root=self.root,
                                       ttl_seconds=600)
                self.assertFalse(result['ok'])
                self.assertEqual(result['failure_reason'], 'probe_reply_invalid')
        ok_outcome = {'ok': True, 'reply_text': 'PROBE-OK\n', 'error_code': None}
        with mock.patch('synodx.orchestration.dispatch.dispatch_probe._run', return_value=ok_outcome):
            ok = probe_one(item, executors=[executor], project_root=self.root,
                           ttl_seconds=None)
        self.assertEqual((ok['ok'], ok['failure_reason'], ok['observed_model_id']),
                         (True, None, None))
        mismatch = {'ok': True, 'reply_text': 'PROBE-OK',
                    'observed_model_id': 'other-model'}
        with mock.patch('synodx.orchestration.dispatch.dispatch_probe._run', return_value=mismatch):
            rejected = probe_one(item, executors=[executor], project_root=self.root,
                                 ttl_seconds=600)
        self.assertEqual((rejected['ok'], rejected['failure_reason']),
                         (False, 'probe_model_mismatch'))

    def test_m02_negated_probe_replies_never_record_evidence(self):
        """Smart-apostrophe English and Chinese negation contexts must fail closed."""
        executor = {'pool': 'pool-a', 'model_id': 'model-a', 'modes': ['ask'],
                    'argv_template': ['run'], 'declared_readonly': True}
        item = {'pool': 'pool-a', 'model': 'model-a', 'evidence_tier':
                'verified_readonly_invocation', 'now_ts': _NOW}
        for reply in ('I can\u2019t reply PROBE-OK',
                      'I don\u2019t output PROBE-OK',
                      'I won\u2019t answer PROBE-OK',
                      'This isn\u2019t a valid PROBE-OK',
                      '\u9519\u8bef\uff1a\u65e0\u6cd5\u56de\u590d PROBE-OK',
                      '\u4e0d\u80fd\u56de\u590d PROBE-OK',
                      '\u62d2\u7edd\u8f93\u51fa PROBE-OK',
                      '\u8bf7\u52ff\u56de\u590d PROBE-OK'):
            with self.subTest(reply=reply):
                outcome = {'ok': True, 'reply_text': reply, 'error_code': None}
                with mock.patch('synodx.orchestration.dispatch.dispatch_probe._run',
                                return_value=outcome), \
                        mock.patch('synodx.orchestration.dispatch.dispatch_probe.record_evidence') as record:
                    result = probe_one(item, executors=[executor],
                                       project_root=self.root, ttl_seconds=600)
                self.assertFalse(result['ok'])
                self.assertEqual(result['failure_reason'], 'probe_reply_invalid')
                record.assert_not_called()


class TwoStageRankingTests(unittest.TestCase):
    def _candidate(self, profile, pool, tier, family, cost, preferred_rank=None):
        return {'profile_id': profile, 'runtime_id': pool, 'model_id': profile,
                'permission_set_id': 'verified_isolated_worktree_write',
                'origin_family': family, 'backend_pool_id': pool, 'tier': tier,
                'evidence_tier': 'verified_isolated_write', 'handshake_passed': True,
                'available': True, 'quota_exhausted': False, 'expires_at': 2000,
                'credit_multiplier': cost, 'supported_efforts': ['high'],
                'preferred_rank': preferred_rank}

    def test_p09_same_pool_tier_preferred_vs_cost_preference(self):
        preferred = self._candidate('preferred', 'pool-a', 'tier_e1', 'fam-p', 0.8, 0)
        cheap = self._candidate('cheap', 'pool-a', 'tier_e1', 'fam-c', 0.2)
        for preference, expected in ((True, 'preferred'), (False, 'cheap')):
            result = allocate_diverse_topology(
                [cheap, preferred], exec_roles=('EXEC-E1',), audit_roles=(),
                prefer_higher_capability=preference)
            self.assertEqual(result['exec_assignments']['EXEC-E1']['profile_id'],
                             expected)

    def test_p09_cross_pool_equal_pressure_cost_order_is_preserved(self):
        expensive = self._candidate('expensive', 'pool-a', 'tier_e1', 'fam-a', 0.6, 0)
        cheap = self._candidate('cheap', 'pool-b', 'tier_e1', 'fam-b', 0.2, None)
        for preference in (True, False):
            result = allocate_diverse_topology(
                [expensive, cheap], exec_roles=('EXEC-E1',), audit_roles=(),
                prefer_higher_capability=preference,
                pool_usage_weights={'pool-a': 1.0, 'pool-b': 1.0})
            self.assertEqual(result['exec_assignments']['EXEC-E1']['profile_id'], 'cheap')

    def test_p09_three_element_ranking_is_permutation_invariant(self):
        import itertools

        candidates = [
            self._candidate('a', 'pool-a', 'tier_e1', 'fam-a', 0.8, 0),
            self._candidate('b', 'pool-a', 'tier_e1', 'fam-b', 0.2, 1),
            self._candidate('c', 'pool-a', 'tier_e1', 'fam-c', 0.1, None),
        ]
        winners = set()
        for ordering in itertools.permutations(candidates):
            result = allocate_diverse_topology(
                list(ordering), exec_roles=('EXEC-E1',), audit_roles=(),
                prefer_higher_capability=True)
            winners.add(result['exec_assignments']['EXEC-E1']['profile_id'])
        self.assertEqual(winners, {'a'})
        audit_candidates = [
            {**self._candidate(f'a{index}', 'pool-a', 'tier_s1', f'fam-a{index}',
                               0.1 * (index + 1), index), 'permission_set_id':
             'readonly_zero_shell_zero_write',
             'evidence_tier': 'verified_readonly_invocation'}
            for index in range(3)]
        standby_sets = set()
        for ordering in itertools.permutations(audit_candidates):
            result = allocate_diverse_topology(
                list(ordering), exec_roles=(), audit_roles=('SUP',),
                prefer_higher_capability=True)
            standby_sets.add(tuple(item['profile_id']
                                   for item in result['unoccupied_audit_standbys']))
        self.assertEqual(len(standby_sets), 1)

    def test_p09_weighted_sequential_dispatch_ratio_reproducible_with_prior(self):
        candidates = []
        for pool in ('pool-heavy', 'pool-light'):
            for index in range(3):
                rows = self._candidate(f'{pool}-{index}', pool, 'tier_s1',
                                       f'{pool}-fam-{index}', 0.2)
                rows.update(permission_set_id='readonly_zero_shell_zero_write',
                            evidence_tier='verified_readonly_invocation')
                candidates.append(rows)
        prior = {}
        chosen = []
        for _index in range(4):
            result = allocate_diverse_topology(
                candidates, exec_roles=(), audit_roles=('SUP',),
                pool_usage_weights={'pool-heavy': 3.0, 'pool-light': 1.0},
                prior_pool_usage=prior)
            chosen.append(result['audit_assignments']['SUP']['backend_pool_id'])
            prior = result['cumulative_backend_pool_usage']
        self.assertEqual(chosen, ['pool-heavy'] * 3 + ['pool-light'])
        self.assertEqual(prior, {'pool-heavy': 3, 'pool-light': 1})


class DispatchBudgetAccumulationTests(_PoolCase):
    def test_p04_shared_budget_deduplicates_and_caps_priority_two_three_across_steps(self):
        models = [
            _model('pool-exec', 'model-exec', 'fam-exec', 'tier_e3'),
            _model('pool-exec2', 'model-exec2', 'fam-exec2', 'tier_e2'),
            _model('pool-exec1', 'model-exec1', 'fam-exec1', 'tier_e1'),
            _model('pool-z1', 'model-z1', 'fam-z1', 'tier_e3'),
            _model('pool-z2', 'model-z2', 'fam-z2', 'tier_e3'),
            _model('pool-z3', 'model-z3', 'fam-z3', 'tier_e3'),
        ]
        for item in models[:3]:
            record_evidence(self.root, pool=item['pool'], model=item['model_id'],
                            evidence_tier='verified_isolated_write',
                            now_ts=_NOW - 10, ttl_seconds=3600)
        state = {}
        calls = []
        for index, role in enumerate(('EXEC-E3', 'EXEC-E2', 'EXEC-E1')):
            self.select(
                models, exec_roles=(role,), probe_budget=2,
                probe_budget_state=state, prober=_recording_prober(calls))
        self.assertLessEqual(len(calls), 2)
        self.assertLessEqual(state['p23_used'], 2)
        self.assertEqual(state['p1_used'], 0)
        self.assertEqual(len(state['probed_keys']), len(calls))

    def test_p04_cli_accumulates_retests_and_shares_budget_state(self):
        models = [
            _model('pool-e3', 'model-e3', 'fam-e3', 'tier_e3'),
            _model('pool-e2', 'model-e2', 'fam-e2', 'tier_e2'),
            _model('pool-e1', 'model-e1', 'fam-e1', 'tier_e1'),
        ]
        executors = [
            {'pool': item['pool'], 'model_id': item['model_id'],
             'modes': ['ask', 'work'], 'argv_template': [sys.executable, '-c', 'pass']}
            for item in models]
        _make_project(self.root, models, executors, config={
            'probe_budget_per_dispatch': 2, 'quorum_min_reviewers': 2,
            'quorum_min_supervisors': 1})
        steps = [
            {'retests': [{'pool': 'p1', 'model': 'm1', 'probed': True}],
             'warnings': [{'code': 'cooldown_record_failed', 'pool': 'p1'}],
             'probe_budget': {'remaining': 1, 'p1_used': 0, 'p23_used': 1,
                              'probed_count': 1, 'failed_pools': []},
             'uncovered_enabled_pools': []},
            {'retests': [{'pool': 'p2', 'model': 'm2', 'probed': True}],
             'warnings': [], 'probe_budget': {'remaining': 0, 'p1_used': 0,
                                              'p23_used': 2, 'probed_count': 2,
                                              'failed_pools': []},
             'uncovered_enabled_pools': []},
        ]
        calls = []

        def selection_for(*_args, **kwargs):
            calls.append(kwargs)
            body = steps.pop(0) if steps else {
                'retests': [], 'warnings': [],
                'probe_budget': {'remaining': 0, 'p1_used': 0, 'p23_used': 2,
                                 'probed_count': 2, 'failed_pools': []},
                'uncovered_enabled_pools': []}
            seat = {'role': 'EXEC-E3', 'pool': 'pool-e3', 'model': 'model-e3',
                    'family': 'fam-e3', 'tier': 'tier_e3',
                    'credit_multiplier': 0.5, 'cost_source': 'declared'}
            return {**body, 'ok': True, 'exec_seats': [seat], 'audit_seats': [],
                    'allocation': {}, 'gate_summary': {'deselected': [],
                                                       'disabled_pools': []},
                    'skipped': {}, 'cost_routing': None}
        outcomes = [{'ok': False, 'exit_code': 1,
                     'error_code': 'timeout', 'duration_ms': 5,
                     'stderr_excerpt': '', 'reply_text': '',
                     'stdout': '', 'stderr': ''}] * 2 + [
            {'ok': True, 'exit_code': 0, 'error_code': None, 'duration_ms': 5,
             'stderr_excerpt': '', 'reply_text': 'done', 'stdout': 'done',
             'stderr': ''}]
        proof = {'schema': 'bound-stop-proof/1', 'attempt_id': 'x',
                 'qualified_stop_proven': True, 'checked_count': 1,
                 'owner_pid': 1, 'lease_epoch': None,
                 'worktree_path': str(self.root), 'reason': 'verified_stopped',
                 'unproven_pids': []}
        argv = ('--task-file', self.write_task(), '--exec-roles', 'EXEC-E3',
                '--project-root', str(self.root), '--now-ts', str(_NOW),
                '--audit-roles', '', '--auto-escalate', '--evidence-ttl-seconds', '600')
        with mock.patch('synodx.interfaces.cli.dispatch_command.select_seats',
                        side_effect=selection_for), \
                mock.patch('synodx.interfaces.cli.dispatch_command.run_declarative_executor',
                           side_effect=lambda *a, **k: outcomes.pop(0)), \
                mock.patch('synodx.interfaces.cli.dispatch_command.issue_bound_stop_proof',
                           return_value=proof):
            code, receipt = self.run_cli(*argv)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['retests'],
                         [{'pool': 'p1', 'model': 'm1', 'probed': True},
                          {'pool': 'p2', 'model': 'm2', 'probed': True}])
        self.assertEqual(receipt['probe_budget']['remaining'], 0)
        self.assertEqual(receipt['warnings'],
                         [{'code': 'cooldown_record_failed', 'pool': 'p1'}])
        self.assertIs(calls[0]['probe_budget_state'], calls[1]['probe_budget_state'])
        self.assertEqual(calls[0]['probe_budget'], 2)
        self.assertTrue(all(call['pool_coverage_probe'] is True for call in calls))


class AuditSeatDispatchTests(_PoolCase):
    def _audit_project(self, *, readonly=True, modes=('ask',), reply='VERDICT: PASS\n'):
        models = [_model('pool-a', 'model-a', 'fam-a', 'tier_s1')]
        script = self.root / 'audit-executor.py'
        script.write_text(
            'import sys\nsys.stdin.buffer.read()\n'
            f'sys.stdout.write({reply!r})\n', encoding='utf-8')
        profile = {'pool': 'pool-a', 'model_id': 'model-a', 'modes': list(modes),
                   'argv_template': [sys.executable, str(script)],
                   'stdin_mode': 'prompt'}
        if readonly:
            profile['declared_readonly'] = True
        config_path = _make_project(self.root, models, [profile], config={
            'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1})
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=_NOW - 10, ttl_seconds=3600)
        return config_path, models

    def test_g11_audit_exec_seat_success_and_audit_pool_isolation(self):
        config_path, _models = self._audit_project()
        raw_path = self.root / 'evidence' / 'raw-pass.txt'
        wp_path = self.root / 'evidence' / 'wp-audit.json'
        receipt_path = self.root / 'evidence' / 'dispatch.json'
        argv = (
            '--task-file', self.write_task('审阅该工作包。'),
            '--project-root', str(self.root), '--policy', str(config_path),
            '--audit-exec-seat', 'REVIEW-1', '--audit-seat-pool', 'pool-a',
            '--audit-seat-model', 'model-a', '--raw-output', str(raw_path),
            '--wp-audit-receipt', str(wp_path), '--wp-id', 'WP-1',
            '--slice-id', 'slice-1', '--code-anchor', 'a' * 40,
            '--receipt', str(receipt_path), '--now-ts', str(_NOW))
        code, receipt = self.run_cli(*argv)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['schema'], 'dispatch-receipt/1')
        self.assertEqual(receipt['dispatch_kind'], 'audit')
        self.assertEqual(receipt['mode'], 'ask')
        self.assertEqual(receipt['status'], 'dispatched')
        seat = receipt['execution']['executed_seat']
        self.assertEqual((seat['role'], seat['pool'], seat['model_id'],
                          seat['family'], seat['tier']),
                         ('REVIEW-1', 'pool-a', 'model-a', 'fam-a', 'tier_s1'))
        self.assertEqual(seat['profile_id'], 'pool-a:model-a')
        raw_bytes = raw_path.read_bytes()
        self.assertEqual(receipt['output']['bytes'], len(raw_bytes))
        self.assertEqual(receipt['output']['sha256'],
                         hashlib.sha256(raw_bytes).hexdigest())
        self.assertTrue(receipt_path.is_file())
        wp = json.loads(wp_path.read_text(encoding='utf-8'))
        effective = load_effective_config(self.root, project_config_path=config_path)
        self.assertEqual(wp['schema'], 'wp-audit-receipt/1')
        self.assertEqual(wp['wp_id'], 'WP-1')
        self.assertEqual(wp['slice_id'], 'slice-1')
        self.assertEqual(wp['code_anchor_commit'], 'a' * 40)
        self.assertEqual(wp['effective_policy_digest'],
                         compute_effective_governance_policy_digest(effective['effective']))
        self.assertEqual(wp['verdict'], 'PASS')
        self.assertEqual(wp['seat'], {'role': 'REVIEW-1', 'pool': 'pool-a',
                                      'model_id': 'model-a', 'family': 'fam-a',
                                      'tier': 'tier_s1',
                                      'profile_id': 'pool-a:model-a'})
        self.assertEqual(wp['raw_receipt_sha256'], receipt['output']['sha256'])
        self.assertEqual(wp['audit_dispatch_receipt_path'],
                         'evidence/dispatch.json')
        matrix = load_project_capability_matrix(self.root)
        counts = matrix['pools']['pool-a']['dispatches']
        self.assertEqual((counts['audit'], counts['exec'], counts['turn'],
                          counts['total']), (1, 0, 0, 1))

    def test_m03_rejection_verdict_keeps_dispatched_receipt_and_raw_evidence(self):
        """A successful read-only audit run with CHANGES_REQUESTED is not a dispatch failure."""
        config_path, _models = self._audit_project(
            reply='VERDICT: CHANGES_REQUESTED\nREVIEW-1: M01 blocker\n')
        raw_path = self.root / 'evidence' / 'raw-changes.txt'
        wp_path = self.root / 'evidence' / 'wp-audit-changes.json'
        receipt_path = self.root / 'evidence' / 'dispatch-changes.json'
        argv = (
            '--task-file', self.write_task('审阅该工作包。'),
            '--project-root', str(self.root), '--policy', str(config_path),
            '--audit-exec-seat', 'REVIEW-1', '--audit-seat-pool', 'pool-a',
            '--audit-seat-model', 'model-a', '--raw-output', str(raw_path),
            '--wp-audit-receipt', str(wp_path), '--wp-id', 'WP-1',
            '--slice-id', 'slice-1', '--code-anchor', 'a' * 40,
            '--receipt', str(receipt_path), '--now-ts', str(_NOW))
        code, receipt = self.run_cli(*argv)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertTrue(raw_path.is_file())
        self.assertIn('VERDICT: CHANGES_REQUESTED',
                      raw_path.read_text(encoding='utf-8'))
        wp = json.loads(wp_path.read_text(encoding='utf-8'))
        self.assertEqual(wp['schema'], 'wp-audit-receipt/1')
        self.assertEqual(wp['verdict'], 'CHANGES_REQUESTED')
        matrix = load_project_capability_matrix(self.root)
        counts = matrix['pools']['pool-a']['dispatches']
        self.assertEqual((counts['audit'], counts['exec'], counts['turn'],
                          counts['total']), (1, 0, 0, 1))

    def test_g11_write_only_and_undeclared_readonly_executor_are_rejected(self):
        for readonly, modes in ((False, ('work',)), (False, ('ask',)),
                                (True, ('work',))):
            with self.subTest(readonly=readonly, modes=modes):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                original = self.root
                self.root = Path(temp.name)
                try:
                    config_path, _models = self._audit_project(
                        readonly=readonly, modes=modes)
                    argv = (
                        '--task-file', self.write_task('审阅。'),
                        '--project-root', str(self.root), '--policy', str(config_path),
                        '--audit-exec-seat', 'REVIEW-1', '--audit-seat-pool', 'pool-a',
                        '--audit-seat-model', 'model-a',
                        '--raw-output', str(self.root / 'raw.txt'),
                        '--wp-audit-receipt', str(self.root / 'wp.json'),
                        '--wp-id', 'WP-1', '--slice-id', 'slice-1',
                        '--code-anchor', 'a' * 40,
                        '--receipt', str(self.root / 'dispatch.json'),
                        '--now-ts', str(_NOW))
                    code, receipt = self.run_cli(*argv)
                finally:
                    self.root = original
                self.assertEqual(code, 2)
                self.assertEqual(receipt['status'], 'invalid_dispatch_request')
                self.assertEqual(receipt['code'], 'audit_executor_not_readonly')
                self.assertFalse((self.root / 'wp.json').exists())


class LayeredConfigPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.global_path = self.root / 'global.json'
        self.project_path = self.root / 'coordination' / 'project-config.json'

    def _load(self):
        return load_effective_config(
            self.root, global_config_path=self.global_path,
            project_config_path=self.project_path)

    def test_new_keys_defaults_validation_and_governance_digest(self):
        default_view = self._load()
        effective = default_view['effective']
        self.assertEqual(effective['probe_budget_per_dispatch'], 4)
        self.assertEqual(effective['allowed_audit_granularities'], ['slice'])
        self.assertIs(effective['allow_manual_audit_receipts'], False)
        digest_default = compute_effective_governance_policy_digest(effective)
        self.assertEqual(len(digest_default), 64)
        self.assertEqual(
            compute_effective_governance_policy_digest(default_view), digest_default)
        apply_config_patch(
            self.root, {'probe_budget_per_dispatch': 0},
            target_scope='global', require_cas=False,
            global_config_path=self.global_path, project_config_path=self.project_path)
        apply_config_patch(
            self.root, {'allowed_audit_granularities': ['work_package', 'slice',
                                                        'slice'],
                        'allow_manual_audit_receipts': True},
            target_scope='project', require_cas=False,
            global_config_path=self.global_path, project_config_path=self.project_path)
        changed = self._load()['effective']
        self.assertEqual(changed['probe_budget_per_dispatch'], 0)
        self.assertEqual(changed['allowed_audit_granularities'],
                         ['slice', 'work_package'])
        self.assertNotEqual(compute_effective_governance_policy_digest(changed),
                            digest_default)
        apply_config_patch(
            self.root, {'quorum_min_reviewers': 4}, require_cas=False,
            global_config_path=self.global_path, project_config_path=self.project_path)
        self.assertNotEqual(compute_effective_governance_policy_digest(self._load()),
                            compute_effective_governance_policy_digest(changed))
        bad_patches = [
            {'probe_budget_per_dispatch': True},
            {'probe_budget_per_dispatch': -1},
            {'probe_budget_per_dispatch': 1.5},
            {'probe_budget_per_dispatch': '4'},
            {'allowed_audit_granularities': []},
            {'allowed_audit_granularities': ['slice', 'invalid']},
            {'allowed_audit_granularities': 'slice'},
            {'allow_manual_audit_receipts': 1},
        ]
        for patch in bad_patches:
            with self.subTest(patch=patch):
                with self.assertRaises(LayeredConfigError):
                    apply_config_patch(
                        self.root, patch, target_scope='project', require_cas=False,
                        global_config_path=self.global_path,
                        project_config_path=self.project_path)
        with self.assertRaises(LayeredConfigError):
            compute_effective_governance_policy_digest({'schema': 'wrong'})


if __name__ == '__main__':
    unittest.main()
