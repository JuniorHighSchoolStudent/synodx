"""WP-D2B: config/scheduler unification, role ACL, free-first routing, projections."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.capability_discovery_allocator import (
    AllocationHoldError, allocate_diverse_topology,
)
from synodx.capability_evidence_ledger import record_evidence
from synodx.capability_evidence_prune import prune_by_family
from synodx.cost_quota_policy import PUBLIC_PRIOR_SCHEMA, free_first_cost_bucket
from synodx.dashboard_control_center_layout import render_control_center_panel_html
from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_preview_candidates import (
    _policy_blocked_profiles, build_preview_candidates,
)
from synodx.dashboard_snapshot_service import preview_dashboard_config
from synodx.dispatch_seats import select_seats
from synodx.layered_config_manager import (
    load_public_prior_for_config, preview_config_patch,
)
from synodx.mobile_task_executor import (
    TaskTurnError, _candidate_list, _credit_keys, select_turn_executor,
)
from synodx.project_capability_matrix import sync_project_capability_matrix
from synodx.store_project_capability_matrix import (
    encode_model_key, load_project_known_quota, save_synced_project_matrix,
)
from synodx.user_selection_policy import validate_selection_policy

_PY = sys.executable
_ECHO = "import sys; sys.stdout.write('ok')"
_WRITE = 'verified_isolated_worktree_write'
_READ = 'readonly_zero_shell_zero_write'


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')


def _prior(entries):
    return {
        'schema': PUBLIC_PRIOR_SCHEMA, 'prior_version': 'v1',
        'published_at': '2026-12-18T00:00:00Z',
        'source_url': 'https://example.com/prior', 'entries': entries,
    }


def _config(**extra):
    config = {
        'enforce_pool_gates': True, 'default_pool_enabled': True,
        'pool_gates': {}, 'pool_usage_weights': {},
        'pool_include_models': {}, 'pool_exclude_models': {},
        'pool_preferred_models': {}, 'role_model_bindings': {},
        'pool_allowed_roles': {}, 'cost_balance_mode': 'weighted_then_cost',
        'model_tier_overrides': {}, 'model_credit_multipliers': {},
        'allowed_import_roots': [], 'public_prior_path': None,
    }
    config.update(extra)
    return config


def _slotted(pool='pool-cb', model='entry-model'):
    return {
        'pool': pool, 'model_id': model, 'skip_which_check': True,
        'modes': ['ask', 'work'],
        'argv_template': [_PY, '-c', _ECHO, '{model}'],
    }


def _candidate(profile, family, *, pool, model=None, tier='tier_e1', cost=0.0,
               permission=_WRITE, evidence='verified_isolated_write', extra=None):
    row = {
        'profile_id': profile, 'runtime_id': 'runtime', 'model_id': model or profile,
        'permission_set_id': permission, 'origin_family': family,
        'backend_pool_id': pool, 'tier': tier, 'evidence_tier': evidence,
        'handshake_passed': True, 'available': True, 'quota_exhausted': False,
        'expires_at': 2000, 'credit_multiplier': cost, 'supported_efforts': ['high'],
    }
    if extra:
        row.update(extra)
    return row


def _audit(profile, family, pool='pool-audit', cost=0.1):
    return _candidate(
        profile, family, pool=pool, tier='tier_s1', cost=cost,
        permission=_READ, evidence='verified_readonly_invocation')


def _probe(pool, families):
    code = 'import sys; w = sys.stdout.write; ' + ''.join(
        f'w("model: {model}\\n"); ' for model in families)
    return {
        'pool': pool,
        'source': {'kind': 'command', 'argv': [_PY, '-c', code], 'timeout_sec': 20},
        'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
        'family_rules': [{'prefix': model, 'family': family}
                         for model, family in families.items()],
    }


def _d2_r05_audit_conflict_probes(padding):
    pools = {
        'pool-exec': {'free-e1': 'fam-a', 'free-e2': 'fam-a', 'paid-e1': 'fam-z'},
        'pool-audit-5': {'shared-a': 'fam-a', 'indep-a': 'fam-b'},
    }
    for index in range(1, 5):
        pools[f'pool-audit-{index}'] = {f'indep-{index}': f'fam-ind-{index}'}
    for pool_index in range(1, 6):
        for pad in range(padding):
            pools[f'pool-audit-{pool_index}'][f'pad-{pool_index}-{pad}'] = (
                f'fam-pad-{pool_index}-{pad}')
    audit_models = tuple(
        model for pool, models in pools.items() if pool.startswith('pool-audit')
        for model in models)
    return [_probe(pool, models) for pool, models in pools.items()], audit_models


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / 'proj'
        self.root.mkdir()
        fake_home = self.base / '_home'
        fake_home.mkdir()
        env = {
            'HOME': str(fake_home), 'USERPROFILE': str(fake_home),
            'SYNODX_REGISTRY_PATH': str(fake_home / 'registry.json'),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def paths(self):
        return {
            'global_config_path': self.base / 'home' / 'user-config.json',
            'project_config_path': self.root / 'coordination' / 'project-config.json',
        }


class ConfigSchedulerUnificationTests(WorkspaceTestCase):
    def test_u01_pool_include_and_role_acl_consistent_across_paths(self):
        config = _config(
            pool_include_models={'pool-cb': ['free-m']},
            pool_allowed_roles={'pool-cb': ['EXEC-E3']},
            pool_preferred_models={'pool-cb': ['other-m', 'free-m']})
        chosen = select_turn_executor(
            self.root, mode='work', executors=[_slotted()],
            effective_config=config, role='EXEC-E3')
        self.assertEqual(chosen['resolved_model'], 'free-m')
        with self.assertRaises(TaskTurnError) as blocked:
            select_turn_executor(self.root, mode='work', executors=[_slotted()],
                                 effective_config=config)
        self.assertEqual(blocked.exception.code, 'no_eligible_executor')
        record_evidence(self.root, pool='pool-cb', model='free-m',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=3600)
        record_evidence(self.root, pool='pool-cb', model='other-m',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=3600)
        models = [
            {'pool': 'pool-cb', 'model_id': 'free-m', 'origin_family': 'fam-free',
             'capability_tier': 'tier_e1'},
            {'pool': 'pool-cb', 'model_id': 'other-m', 'origin_family': 'fam-other',
             'capability_tier': 'tier_e1'},
        ]
        executors = [
            {'pool': 'pool-cb', 'model_id': model, 'modes': ['work'],
             'argv_template': [_PY, '-c', _ECHO]} for model in ('free-m', 'other-m')
        ]
        quota = {(row['pool'], row['model_id']): {'quota_exhausted': False,
                                                  'credit_multiplier': 0.0}
                 for row in models}
        policy = validate_selection_policy({
            'pool_include_models': {'pool-cb': ['free-m']},
            'pool_allowed_roles': {'pool-cb': ['EXEC-E3']},
        })
        result = select_seats(
            self.root, models=models, selection_policy=policy, executors=executors,
            exec_roles=('EXEC-E3',), audit_roles=(), author_families=(),
            now_ts=1000, quota_evidence=quota, ondemand_probe=False)
        self.assertTrue(result['ok'], result)
        self.assertEqual([(seat['pool'], seat['model']) for seat in result['exec_seats']],
                         [('pool-cb', 'free-m')])
        deselected = {row['model_id']: row['deselection_reason']
                      for row in result['gate_summary']['deselected']}
        self.assertEqual(deselected, {'other-m': 'excluded_by_pool_model_allowlist'})
        wrong_role = select_seats(
            self.root, models=models, selection_policy=policy, executors=executors,
            exec_roles=('EXEC-E1',), audit_roles=(), author_families=(),
            now_ts=1000, quota_evidence=quota, ondemand_probe=False)
        self.assertFalse(wrong_role['ok'])
        candidates_path = self.base / 'candidates.json'
        rows = [
            _candidate('pool-cb:free-m', 'fam-free', pool='pool-cb', model='free-m'),
            _candidate('pool-cb:other-m', 'fam-other', pool='pool-cb', model='other-m'),
            _audit('pool-a:audit-a', 'fam-c', pool='pool-a'),
            _audit('pool-b:audit-b', 'fam-d', pool='pool-b'),
            _audit('pool-c:audit-c', 'fam-e', pool='pool-c'),
        ]
        _write(candidates_path, {'candidates': rows})
        preview = preview_dashboard_config(
            self.root, {
                'pool_include_models': {'pool-cb': ['free-m']},
                'pool_allowed_roles': {'pool-cb': ['EXEC-E3']},
                'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1,
            }, candidates_path=candidates_path, **self.paths())
        alignment = preview['config_alignment_preview']
        pool = alignment['pools']['pool-cb']
        self.assertEqual(pool['include_models'], ['free-m'])
        self.assertEqual(pool['allowed_roles'], ['EXEC-E3'])
        self.assertTrue(pool['role_eligibility']['EXEC-E3'])
        self.assertFalse(pool['role_eligibility']['EXEC-E1'])
        self.assertFalse(pool['role_eligibility']['EXEC-E2'])

    def test_u02_cold_cache_candidate_list_reads_pool_include_models(self):
        config = _config(
            pool_preferred_models={'alpha': ['pref-a']},
            pool_include_models={'alpha': ['inc-a', 'inc-b']})
        listed = _candidate_list('alpha', _slotted(model='entry-model'),
                                 config, None, None)
        self.assertEqual(listed, ['pref-a', 'entry-model'])
        fallback = _candidate_list(
            'alpha', _slotted(model=None),
            _config(pool_include_models={'alpha': ['inc-a', 'inc-b']}),
            None, None)
        self.assertEqual(fallback, ['inc-a', 'inc-b'])

    def test_u02_role_bindings_honored_by_turn_selector(self):
        config = _config(
            pool_preferred_models={'alpha': ['other-m', 'bound-m']},
            role_model_bindings={'EXEC-E3': 'bound-m'},
            model_tier_overrides={'other-m': 'tier_e3', 'bound-m': 'tier_e3'})
        chosen = select_turn_executor(
            self.root, executors=[_slotted(pool='alpha')], effective_config=config,
            role='EXEC-E3')
        self.assertEqual(chosen['resolved_model'], 'bound-m')

    def test_u02_exec_tier_none_uses_real_cost_buckets(self):
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                config = _config(
                    cost_balance_mode=mode,
                    pool_preferred_models={'alpha': ['unknown-m', 'paid-m', 'free-m']},
                    model_credit_multipliers={'free-m': 0.0, 'paid-m': 0.5})
                chosen = select_turn_executor(
                    self.root, executors=[_slotted(pool='alpha')],
                    effective_config=config)
                self.assertEqual(chosen['resolved_model'], 'free-m')
                self.assertEqual(chosen['resolved_model_credit'], 0.0)
                self.assertEqual(chosen['resolved_model_cost_source'], 'config_model')
                paid_preferred = _config(
                    cost_balance_mode=mode,
                    pool_preferred_models={'alpha': ['unknown-m', 'paid-m']},
                    model_credit_multipliers={'paid-m': 0.5})
                paid = select_turn_executor(
                    self.root, executors=[_slotted(pool='alpha')],
                    effective_config=paid_preferred)
                self.assertEqual(paid['resolved_model'], 'paid-m')
                unknown_cfg = _config(
                    cost_balance_mode=mode,
                    pool_preferred_models={'alpha': ['unknown-m']})
                unknown = select_turn_executor(
                    self.root, executors=[_slotted(pool='alpha')],
                    effective_config=unknown_cfg)
                self.assertEqual(unknown['resolved_model'], 'unknown-m')
                self.assertIsNone(unknown['resolved_model_credit'])
                self.assertIsNone(unknown['resolved_model_cost_source'])
                keys = _credit_keys(
                    [_slotted(pool='alpha', model='unknown-m')], unknown_cfg, None, None,
                    probed=None, model_meta={}, exhausted_models=set())
                self.assertEqual(keys, [(2, float('inf'))])
                self.assertEqual(free_first_cost_bucket(None), 2)

    def test_u02_none_role_and_tier_fail_closed_on_restricted_pool(self):
        config = _config(pool_allowed_roles={'pool-cb': ['EXEC-E3']})
        with self.assertRaises(TaskTurnError) as blocked:
            select_turn_executor(
                self.root, mode='work', executors=[_slotted()],
                effective_config=config)
        self.assertEqual(blocked.exception.code, 'no_eligible_executor')

    def test_d2_r04_explicit_role_binding_rejects_optional_executor(self):
        config = _config(role_model_bindings={'EXEC-E3': 'bound-m'})
        optional = {'pool': 'alpha', 'modes': ['work'],
                    'argv_template': [_PY, '-c', _ECHO]}
        with self.assertRaises(TaskTurnError) as blocked:
            select_turn_executor(
                self.root, mode='work', executors=[optional],
                effective_config=config, role='EXEC-E3')
        self.assertEqual(blocked.exception.code, 'no_eligible_executor')

    def test_d2_final_b03_optional_executor_rejected_under_model_allowlist(self):
        hardcoded = {
            'pool': 'codebuddy-pool', 'modes': ['work'], 'skip_which_check': True,
            'argv_template': [_PY, '-c', _ECHO, 'paid-disallowed-model'],
        }
        slotted = {
            'pool': 'codebuddy-pool', 'model_id': 'hy4flash-free',
            'modes': ['work'], 'skip_which_check': True,
            'argv_template': [_PY, '-c', _ECHO, '{model}'],
        }
        allowlists = (
            {'pool_include_models': {'codebuddy-pool': ['hy4flash-free']}},
            {'include_models': ['hy4flash-free']},
        )
        for mode in ('weighted_then_cost', 'free_first_weighted', 'cost_first'):
            for allowlist in allowlists:
                with self.subTest(mode=mode, allowlist=allowlist):
                    config = _config(cost_balance_mode=mode, **allowlist)
                    with self.assertRaises(TaskTurnError) as blocked:
                        select_turn_executor(
                            self.root, mode='work', executors=[hardcoded],
                            effective_config=config, role='EXEC-E3',
                            exec_tier=None)
                    self.assertEqual(blocked.exception.code, 'no_eligible_executor')
                    chosen = select_turn_executor(
                        self.root, mode='work', executors=[hardcoded, slotted],
                        effective_config=config, role='EXEC-E3',
                        exec_tier=None)
                    self.assertEqual(chosen['resolved_model'], 'hy4flash-free')
                    self.assertEqual(chosen['pool'], 'codebuddy-pool')

    def test_d2_final_b03_normalized_policy_frozenset_allowlist_rejects_optional(self):
        policy = validate_selection_policy({'include_models': ['hy4flash-free']})
        self.assertIsInstance(policy['include_models'], frozenset)
        hardcoded = {
            'pool': 'codebuddy-pool', 'modes': ['work'], 'skip_which_check': True,
            'argv_template': [_PY, '-c', _ECHO, 'paid-disallowed-model'],
        }
        slotted = {
            'pool': 'codebuddy-pool', 'model_id': 'hy4flash-free',
            'modes': ['work'], 'skip_which_check': True,
            'argv_template': [_PY, '-c', _ECHO, '{model}'],
        }
        for mode in ('weighted_then_cost', 'free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                config = _config(**policy)
                config['cost_balance_mode'] = mode
                with self.assertRaises(TaskTurnError) as blocked:
                    select_turn_executor(
                        self.root, mode='work', executors=[hardcoded],
                        effective_config=config, role='EXEC-E3', exec_tier=None)
                self.assertEqual(blocked.exception.code, 'no_eligible_executor')
                chosen = select_turn_executor(
                    self.root, mode='work', executors=[hardcoded, slotted],
                    effective_config=config, role='EXEC-E3', exec_tier=None)
                self.assertIsNotNone(chosen['resolved_model'])
                self.assertEqual(chosen['resolved_model'], 'hy4flash-free')
                self.assertEqual(chosen['pool'], 'codebuddy-pool')


class FreeFirstWeightedRoutingTests(WorkspaceTestCase):
    def _free_paid_pair(self):
        free = _candidate('pool-cb:free-m', 'fam-a', pool='pool-cb',
                          model='free-m', cost=0.0)
        paid = _candidate('pool-cb:paid-m', 'fam-a', pool='pool-cb',
                          model='paid-m', cost=0.5)
        return free, paid

    def test_u03a_prune_protects_bound_paid_candidates_against_free(self):
        free, paid = self._free_paid_pair()
        baseline = prune_by_family(
            [free, paid], keep_per_tier=1, cost_balance_mode='free_first_weighted')
        self.assertEqual([row['model_id'] for row in baseline], ['free-m'])
        pre_annotated = {**paid, 'bound_roles': ['EXEC-E1']}
        kept_pre = prune_by_family(
            [free, pre_annotated], keep_per_tier=1,
            cost_balance_mode='free_first_weighted')
        self.assertEqual({row['model_id'] for row in kept_pre}, {'free-m', 'paid-m'})
        bindings = {'EXEC-E1': 'paid-m'}
        kept_unannotated = prune_by_family(
            [free, paid], keep_per_tier=1, cost_balance_mode='free_first_weighted',
            role_model_bindings=bindings)
        self.assertEqual({row['model_id'] for row in kept_unannotated},
                         {'free-m', 'paid-m'})
        allocation = allocate_diverse_topology(
            [free, paid], exec_roles=('EXEC-E1',), audit_roles=(),
            family_keep_per_tier=1, cost_balance_mode='free_first_weighted',
            role_model_bindings=bindings)
        self.assertEqual(allocation['exec_assignments']['EXEC-E1']['model_id'],
                         'paid-m')

    def test_u03b_equal_weight_free_pools_prior_usage_selects_low_usage(self):
        pool_a = _candidate('pool-a:a-m', 'fam-a', pool='pool-a',
                            model='a-m', cost=0.0)
        pool_b = _candidate('pool-b:b-m', 'fam-a', pool='pool-b',
                            model='b-m', cost=0.0)
        pruned = prune_by_family(
            [pool_a, pool_b], keep_per_tier=1,
            cost_balance_mode='free_first_weighted')
        self.assertEqual({row['backend_pool_id'] for row in pruned},
                         {'pool-a', 'pool-b'})
        allocation = allocate_diverse_topology(
            [pool_a, pool_b], exec_roles=('EXEC-E1',), audit_roles=(),
            family_keep_per_tier=1, cost_balance_mode='free_first_weighted',
            pool_usage_weights={'pool-a': 1.0, 'pool-b': 1.0},
            prior_pool_usage={'pool-a': 10, 'pool-b': 0})
        self.assertEqual(
            allocation['exec_assignments']['EXEC-E1']['backend_pool_id'], 'pool-b')

    def test_u03c_stage1_group_rep_keeps_free_model_with_preferred_paid(self):
        paid = _candidate('pool-cb:paid-m', 'fam-a', pool='pool-cb',
                          model='paid-m', cost=0.5, extra={'preferred_rank': 0})
        free = _candidate('pool-cb:free-m', 'fam-a', pool='pool-cb',
                          model='free-m', cost=0.0)
        allocation = allocate_diverse_topology(
            [paid, free], exec_roles=('EXEC-E1',), audit_roles=(),
            cost_balance_mode='free_first_weighted', prefer_higher_capability=True)
        chosen = allocation['exec_assignments']['EXEC-E1']
        self.assertEqual(chosen['model_id'], 'free-m')
        self.assertEqual(chosen['credit_multiplier'], 0.0)

    def test_u03d_ranking_prefers_two_free_same_family_with_cross_family_audits(self):
        rows = [
            _candidate('fa', 'fam-1', pool='pool-free', model='fa', cost=0.0),
            _candidate('fb', 'fam-1', pool='pool-free', model='fb', cost=0.0),
            _candidate('pd', 'fam-3', pool='pool-paid', model='pd', cost=0.5),
            _audit('ax', 'fam-2'), _audit('ay', 'fam-4'),
        ]
        allocation = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1', 'EXEC-E2'),
            audit_roles=('REVIEW-1', 'SUP-1'),
            cost_balance_mode='free_first_weighted', max_credit_multiplier=1.0)
        execs = allocation['exec_assignments']
        self.assertEqual({row['model_id'] for row in execs.values()}, {'fa', 'fb'})
        self.assertEqual({row['credit_multiplier'] for row in execs.values()}, {0.0})
        audit_families = {row['origin_family']
                          for row in allocation['audit_assignments'].values()}
        self.assertEqual(audit_families, {'fam-2', 'fam-4'})
        self.assertTrue(audit_families.isdisjoint(
            {row['origin_family'] for row in execs.values()}))
        with self.assertRaises(AllocationHoldError) as caught:
            allocate_diverse_topology(
                [*rows[:3], _audit('ax', 'fam-2')],
                exec_roles=('EXEC-E1', 'EXEC-E2'),
                audit_roles=('REVIEW-1', 'SUP-1'),
                cost_balance_mode='free_first_weighted', max_credit_multiplier=1.0)
        self.assertEqual(caught.exception.code,
                         'insufficient_cross_family_audit_pool')

    def test_u03e_credit_weighted_pressure_balances_free_pool_calls(self):
        rows = [
            _candidate(f'{pool}-{index}', f'fam-{pool}-{index}',
                       pool=pool, model=f'm-{pool}-{index}', cost=0.0)
            for pool in ('pool-a', 'pool-b') for index in range(4)
        ]
        equal = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1', 'EXEC-E2'), audit_roles=(),
            cost_balance_mode='free_first_weighted',
            pool_usage_weights={'pool-a': 1.0, 'pool-b': 1.0},
            credit_weighted_pressure=True)
        self.assertEqual(equal['backend_pool_usage'], {'pool-a': 1, 'pool-b': 1})
        self.assertEqual(equal['weighted_pool_pressure'],
                         {'pool-a': 1.0, 'pool-b': 1.0})
        weighted = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'), audit_roles=(),
            cost_balance_mode='free_first_weighted',
            pool_usage_weights={'pool-a': 2.0, 'pool-b': 1.0},
            credit_weighted_pressure=True)
        self.assertEqual(weighted['backend_pool_usage'], {'pool-a': 2, 'pool-b': 1})
        self.assertEqual(weighted['weighted_pool_pressure'],
                         {'pool-a': 1.0, 'pool-b': 1.0})
        self.assertEqual(
            {row['credit_multiplier']
             for row in weighted['exec_assignments'].values()}, {0.0})

    def test_d2_r01_weighted_then_cost_credit_pressure_prefers_free_model(self):
        free = _candidate('pool-a:free-m', 'fam-a', pool='pool-a',
                          model='free-m', cost=0.0)
        paid = _candidate('pool-b:paid-m', 'fam-b', pool='pool-b',
                          model='paid-m', cost=0.5)
        allocation = allocate_diverse_topology(
            [free, paid], exec_roles=('EXEC-E1',), audit_roles=(),
            pool_usage_weights={'pool-a': 1.0, 'pool-b': 1.0},
            credit_weighted_pressure=True)
        chosen = allocation['exec_assignments']['EXEC-E1']
        self.assertEqual(chosen['model_id'], 'free-m')
        self.assertEqual(chosen['credit_multiplier'], 0.0)

    def test_d2_r02_free_first_weighted_selects_lower_weighted_peak(self):
        rows = [
            _candidate('shared-free', 'fam-a', pool='pool-a',
                       model='free-m', cost=0.0),
            _candidate('pool-a:paid-high', 'fam-a', pool='pool-a',
                       model='paid-high', cost=0.2),
            _candidate('shared-free', 'fam-b', pool='pool-b',
                       model='free-m', cost=0.0),
            _candidate('pool-b:paid-low', 'fam-b', pool='pool-b',
                       model='paid-low', cost=0.1),
        ]
        allocation = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1', 'EXEC-E2'), audit_roles=(),
            pool_usage_weights={'pool-a': 1.0, 'pool-b': 5.0},
            credit_weighted_pressure=True,
            cost_balance_mode='free_first_weighted')
        execs = allocation['exec_assignments']
        self.assertEqual({row['model_id'] for row in execs.values()},
                         {'paid-high', 'free-m'})
        self.assertEqual({row['backend_pool_id'] for row in execs.values()},
                         {'pool-a', 'pool-b'})
        self.assertEqual(
            {row['credit_multiplier'] for row in execs.values()}, {0.0, 0.2})
        self.assertEqual(allocation['weighted_pool_pressure'],
                         {'pool-a': 0.2, 'pool-b': 0.2})

    def test_d2_r05_preview_free_first_selects_free_over_preferred_paid(self):
        models = {'free-a': 'fam-a', 'paid-a': 'fam-a',
                  'free-b': 'fam-b', 'paid-b': 'fam-b'}
        probes = [
            _probe('pool-cb', models),
            _probe('pool-audit', {
                'audit-a': 'fam-c', 'audit-b': 'fam-d', 'audit-c': 'fam-e',
                'audit-d': 'fam-f', 'audit-e': 'fam-g'}),
        ]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        audit_models = ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')
        patch = {
            'cost_balance_mode': 'free_first_weighted',
            'model_tier_overrides': {
                'free-a': 'tier_e1', 'paid-a': 'tier_e1',
                'free-b': 'tier_e1', 'paid-b': 'tier_e1',
                **{model: 'tier_s1' for model in audit_models}},
            'model_credit_multipliers': {
                'free-a': 0.0, 'free-b': 0.0, 'paid-a': 0.5, 'paid-b': 0.5},
            'pool_preferred_models': {'pool-cb': ['paid-a', 'paid-b']},
        }
        config = _config(**patch)
        rows = build_preview_candidates(self.root, config, now_ts=1000)
        by_model = {row['model_id']: row for row in rows}
        self.assertIn('free-a', by_model)
        self.assertIn('free-b', by_model)
        self.assertEqual(by_model['free-a']['credit_multiplier'], 0.0)
        formal = select_turn_executor(
            self.root,
            executors=[_slotted(pool='pool-cb', model=name)
                       for name in ('free-a', 'paid-a')],
            effective_config=config, exec_tier='tier_e1')
        self.assertEqual(formal['resolved_model'], 'free-a')
        self.assertEqual(formal['resolved_model_credit'], 0.0)
        preview = preview_dashboard_config(
            self.root, patch, candidates_path=None, **self.paths())
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        execs = list(result['allocation']['exec_assignments'].values())
        self.assertEqual({row['model_id'] for row in execs},
                         {'free-a', 'free-b'})
        self.assertEqual({row['credit_multiplier'] for row in execs}, {0.0})

    def test_d2_r05_a_dual_exec_same_family_free_models_survive_preview(self):
        probes = [
            _probe('pool-cb', {'free-a1': 'fam-a', 'free-a2': 'fam-a',
                               'paid-a': 'fam-a'}),
            _probe('pool-audit', {
                'audit-a': 'fam-c', 'audit-b': 'fam-d', 'audit-c': 'fam-e',
                'audit-d': 'fam-f', 'audit-e': 'fam-g'}),
        ]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        audit_models = ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')
        patch = {
            'cost_balance_mode': 'free_first_weighted',
            'model_tier_overrides': {
                'free-a1': 'tier_e1', 'free-a2': 'tier_e1', 'paid-a': 'tier_e1',
                **{model: 'tier_s1' for model in audit_models}},
            'model_credit_multipliers': {
                'free-a1': 0.0, 'free-a2': 0.0, 'paid-a': 0.5},
            'pool_preferred_models': {'pool-cb': ['paid-a']},
        }
        config = _config(**patch)
        rows = build_preview_candidates(self.root, config, now_ts=1000)
        exec_ids = {row['model_id'] for row in rows
                    if row['permission_set_id'] == _WRITE}
        self.assertTrue({'free-a1', 'free-a2'} <= exec_ids, exec_ids)
        preview = preview_dashboard_config(
            self.root, patch, candidates_path=None, **self.paths())
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        execs = list(result['allocation']['exec_assignments'].values())
        self.assertEqual({row['model_id'] for row in execs},
                         {'free-a1', 'free-a2'})
        self.assertEqual({row['credit_multiplier'] for row in execs}, {0.0})
        full = [
            _candidate('pool-cb:free-a1', 'fam-a', pool='pool-cb',
                       model='free-a1', cost=0.0),
            _candidate('pool-cb:free-a2', 'fam-a', pool='pool-cb',
                       model='free-a2', cost=0.0),
            _candidate('pool-cb:paid-a', 'fam-a', pool='pool-cb',
                       model='paid-a', cost=0.5),
            _audit('pool-audit:audit-a', 'fam-c'),
            _audit('pool-audit:audit-b', 'fam-d'),
            _audit('pool-audit:audit-c', 'fam-e'),
        ]
        allocation = allocate_diverse_topology(
            full, exec_roles=('EXEC-E1', 'EXEC-E2'),
            audit_roles=('REVIEW-SPEC', 'REVIEW-QUALITY', 'SUP'),
            cost_balance_mode='free_first_weighted')
        self.assertEqual(
            {row['model_id'] for row in allocation['exec_assignments'].values()},
            {'free-a1', 'free-a2'})

    def test_d2_r05_b_audit_only_pool_does_not_displace_exec_free_family(self):
        probes = [
            _probe('pool-audit', {
                'shared-a': 'fam-a', 'audit-a': 'fam-e', 'audit-b': 'fam-f',
                'audit-c': 'fam-g', 'audit-d': 'fam-h', 'audit-e': 'fam-i'}),
            _probe('pool-exec', {
                'free-a': 'fam-a', 'free-b': 'fam-b',
                'free-c': 'fam-c', 'free-d': 'fam-d'}),
        ]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        patch = {
            'cost_balance_mode': 'free_first_weighted',
            'pool_allowed_roles': {'pool-audit': ['AUDIT']},
            'model_tier_overrides': {
                **{name: 'tier_e1' for name in
                   ('shared-a', 'free-a', 'free-b', 'free-c', 'free-d')},
                **{name: 'tier_s1' for name in
                   ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')}},
            'model_credit_multipliers': {
                **{name: 0.0 for name in
                   ('shared-a', 'free-a', 'free-b', 'free-c', 'free-d')},
                **{name: 0.1 for name in
                   ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')}},
        }
        config = _config(**patch)
        rows = build_preview_candidates(self.root, config, now_ts=1000)
        exec_ids = {row['model_id'] for row in rows
                    if row['permission_set_id'] == _WRITE}
        self.assertTrue({'free-a', 'free-b', 'free-c', 'free-d'} <= exec_ids,
                        exec_ids)
        preview = preview_dashboard_config(
            self.root, patch, candidates_path=None, **self.paths())
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        execs = list(result['allocation']['exec_assignments'].values())
        self.assertTrue({row['backend_pool_id'] for row in execs} == {'pool-exec'})
        self.assertTrue(all(row['credit_multiplier'] == 0.0 for row in execs))

    def test_d2_r05_b_exact_role_key_keeps_pool_free_family_coverage(self):
        probes = [
            _probe('pool-a', {'free-a': 'fam-f'}),
            _probe('pool-b', {'free-b': 'fam-f', 'paid-b': 'fam-g'}),
            _probe('pool-audit', {
                'audit-a': 'fam-c', 'audit-b': 'fam-d', 'audit-c': 'fam-e',
                'audit-d': 'fam-h', 'audit-e': 'fam-i'}),
        ]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        audit_models = ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')
        allowed = {
            'pool-a': ['EXEC-E2'], 'pool-b': ['EXEC-E1', 'EXEC-E2']}
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                patch = {
                    'cost_balance_mode': mode,
                    'pool_allowed_roles': allowed,
                    'model_tier_overrides': {
                        'free-a': 'tier_e1', 'free-b': 'tier_e1',
                        'paid-b': 'tier_e1',
                        **{name: 'tier_s1' for name in audit_models}},
                    'model_credit_multipliers': {
                        'free-a': 0.0, 'free-b': 0.0, 'paid-b': 0.5,
                        **{name: 0.1 for name in audit_models}},
                }
                config = _config(**patch)
                rows = build_preview_candidates(self.root, config, now_ts=1000)
                exec_ids = {row['model_id'] for row in rows
                            if row['permission_set_id'] == _WRITE}
                self.assertTrue({'free-a', 'free-b'} <= exec_ids, exec_ids)
                preview = preview_dashboard_config(
                    self.root, patch, candidates_path=None, **self.paths())
                result = preview['allocation_preview']
                self.assertTrue(result['ok'], result)
                execs = list(result['allocation']['exec_assignments'].values())
                self.assertEqual({row['model_id'] for row in execs},
                                 {'free-a', 'free-b'})
                self.assertEqual({row['credit_multiplier'] for row in execs}, {0.0})
                full = [
                    _candidate('pool-a:free-a', 'fam-f', pool='pool-a',
                               model='free-a', cost=0.0),
                    _candidate('pool-b:free-b', 'fam-f', pool='pool-b',
                               model='free-b', cost=0.0),
                    _candidate('pool-b:paid-b', 'fam-g', pool='pool-b',
                               model='paid-b', cost=0.5),
                    _audit('pool-audit:audit-a', 'fam-c'),
                    _audit('pool-audit:audit-b', 'fam-d'),
                    _audit('pool-audit:audit-c', 'fam-e'),
                ]
                allocation = allocate_diverse_topology(
                    full, exec_roles=('EXEC-E1', 'EXEC-E2'),
                    audit_roles=('REVIEW-SPEC', 'REVIEW-QUALITY', 'SUP'),
                    cost_balance_mode=mode, pool_allowed_roles=allowed)
                self.assertEqual(
                    {row['model_id'] for row in execs},
                    {row['model_id']
                     for row in allocation['exec_assignments'].values()})

    def test_d2_r05_c_same_pool_tiered_free_candidates_survive_preview(self):
        probes = [
            _probe('pool-cb', {
                'free-e2a': 'fam-a', 'free-e2b': 'fam-a',
                'free-e1': 'fam-a', 'paid-e1': 'fam-a'}),
            _probe('pool-audit', {
                'audit-a': 'fam-c', 'audit-b': 'fam-d', 'audit-c': 'fam-e',
                'audit-d': 'fam-h', 'audit-e': 'fam-i'}),
        ]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        for model in ('free-e2a', 'free-e2b'):
            record_evidence(self.root, pool='pool-cb', model=model,
                            evidence_tier='verified_isolated_write',
                            now_ts=1000, ttl_seconds=3600)
        audit_models = ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                patch = {
                    'cost_balance_mode': mode,
                    'model_tier_overrides': {
                        'free-e2a': 'tier_e2', 'free-e2b': 'tier_e2',
                        'free-e1': 'tier_e1', 'paid-e1': 'tier_e1',
                        **{name: 'tier_s1' for name in audit_models}},
                    'model_credit_multipliers': {
                        'free-e2a': 0.0, 'free-e2b': 0.0,
                        'free-e1': 0.0, 'paid-e1': 0.5,
                        **{name: 0.1 for name in audit_models}},
                }
                config = _config(**patch)
                rows = build_preview_candidates(self.root, config, now_ts=1000)
                exec_ids = {row['model_id'] for row in rows
                            if row['permission_set_id'] == _WRITE}
                self.assertTrue(
                    {'free-e2a', 'free-e2b', 'free-e1'} <= exec_ids, exec_ids)
                preview = preview_dashboard_config(
                    self.root, patch, candidates_path=None, **self.paths())
                result = preview['allocation_preview']
                self.assertTrue(result['ok'], result)
                execs = list(result['allocation']['exec_assignments'].values())
                preview_models = {row['model_id'] for row in execs}
                self.assertIn('free-e1', preview_models)
                self.assertEqual(len(preview_models), 2)
                self.assertTrue(preview_models <= {
                    'free-e1', 'free-e2a', 'free-e2b'}, preview_models)
                self.assertEqual({row['credit_multiplier'] for row in execs},
                                 {0.0})
                full = [
                    _candidate('pool-cb:free-e2a', 'fam-a', pool='pool-cb',
                               model='free-e2a', tier='tier_e2', cost=0.0),
                    _candidate('pool-cb:free-e2b', 'fam-a', pool='pool-cb',
                               model='free-e2b', tier='tier_e2', cost=0.0),
                    _candidate('pool-cb:free-e1', 'fam-a', pool='pool-cb',
                               model='free-e1', tier='tier_e1', cost=0.0),
                    _candidate('pool-cb:paid-e1', 'fam-a', pool='pool-cb',
                               model='paid-e1', tier='tier_e1', cost=0.5),
                    _audit('pool-audit:audit-a', 'fam-c'),
                    _audit('pool-audit:audit-b', 'fam-d'),
                    _audit('pool-audit:audit-c', 'fam-e'),
                    _audit('pool-audit:audit-d', 'fam-h'),
                    _audit('pool-audit:audit-e', 'fam-i'),
                ]
                allocation = allocate_diverse_topology(
                    full, exec_roles=('EXEC-E1', 'EXEC-E2'),
                    audit_roles=('REVIEW-1', 'REVIEW-2', 'REVIEW-3',
                                 'SUP-1', 'SUP-2'),
                    cost_balance_mode=mode)
                full_models = {
                    row['model_id']
                    for row in allocation['exec_assignments'].values()}
                self.assertEqual(preview_models, full_models)
                self.assertIn('free-e1', full_models)

    def test_d2_r05_d_five_pools_tiered_coverage_keeps_free_tier_e1(self):
        pools = ('pool-1', 'pool-2', 'pool-3', 'pool-4')
        probes = [
            _probe(pool, {f'{pool}-e2': 'fam-a'}) for pool in pools
        ] + [
            _probe('pool-5', {'free-e1': 'fam-a', 'free-e2': 'fam-b'}),
            _probe('pool-audit', {
                'audit-a': 'fam-c', 'audit-b': 'fam-d', 'audit-c': 'fam-e',
                'audit-d': 'fam-h', 'audit-e': 'fam-i'}),
        ]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        audit_models = ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')
        allowed = {pool: ['EXEC-E1', 'EXEC-E2']
                   for pool in (*pools, 'pool-5')}
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                patch = {
                    'cost_balance_mode': mode,
                    'pool_allowed_roles': allowed,
                    'model_tier_overrides': {
                        **{f'{pool}-e2': 'tier_e2' for pool in pools},
                        'free-e1': 'tier_e1', 'free-e2': 'tier_e2',
                        **{name: 'tier_s1' for name in audit_models}},
                    'model_credit_multipliers': {
                        **{f'{pool}-e2': 0.1 for pool in pools},
                        'free-e1': 0.0, 'free-e2': 0.0,
                        **{name: 0.1 for name in audit_models}},
                }
                config = _config(**patch)
                rows = build_preview_candidates(self.root, config, now_ts=1000)
                exec_ids = {row['model_id'] for row in rows
                            if row['permission_set_id'] == _WRITE}
                self.assertIn('free-e1', exec_ids)
                preview = preview_dashboard_config(
                    self.root, patch, candidates_path=None, **self.paths())
                result = preview['allocation_preview']
                self.assertTrue(result['ok'], result)
                execs = list(result['allocation']['exec_assignments'].values())
                preview_models = {row['model_id'] for row in execs}
                self.assertIn('free-e1', preview_models)
                self.assertEqual({row['credit_multiplier'] for row in execs},
                                 {0.0})
                full = [
                    _candidate(f'{pool}:{pool}-e2', 'fam-a', pool=pool,
                               model=f'{pool}-e2', tier='tier_e2', cost=0.1)
                    for pool in pools
                ] + [
                    _candidate('pool-5:free-e1', 'fam-a', pool='pool-5',
                               model='free-e1', tier='tier_e1', cost=0.0),
                    _candidate('pool-5:free-e2', 'fam-b', pool='pool-5',
                               model='free-e2', tier='tier_e2', cost=0.0),
                    _audit('pool-audit:audit-a', 'fam-c'),
                    _audit('pool-audit:audit-b', 'fam-d'),
                    _audit('pool-audit:audit-c', 'fam-e'),
                    _audit('pool-audit:audit-d', 'fam-h'),
                    _audit('pool-audit:audit-e', 'fam-i'),
                ]
                allocation = allocate_diverse_topology(
                    full, exec_roles=('EXEC-E1', 'EXEC-E2'),
                    audit_roles=('REVIEW-1', 'REVIEW-2', 'REVIEW-3',
                                 'SUP-1', 'SUP-2'),
                    cost_balance_mode=mode, pool_allowed_roles=allowed)
                full_models = {
                    row['model_id']
                    for row in allocation['exec_assignments'].values()}
                self.assertEqual(preview_models, full_models)
                self.assertIn('free-e1', full_models)

    def test_d2_r05_e_five_audit_pools_cross_family_conflict(self):
        audit_roles = ('REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2')
        full = [
            _candidate('pool-exec:free-e1', 'fam-a', pool='pool-exec',
                       model='free-e1', tier='tier_e1', cost=0.0),
            _candidate('pool-exec:free-e2', 'fam-a', pool='pool-exec',
                       model='free-e2', tier='tier_e2', cost=0.0),
            _candidate('pool-exec:paid-e1', 'fam-z', pool='pool-exec',
                       model='paid-e1', tier='tier_e1', cost=0.5),
            _audit('pool-audit-5:shared-a', 'fam-a', pool='pool-audit-5',
                   cost=0.1),
            _audit('pool-audit-5:indep-a', 'fam-b', pool='pool-audit-5',
                   cost=0.2),
            *[_audit(f'pool-audit-{index}:indep-{index}',
                     f'fam-ind-{index}', pool=f'pool-audit-{index}', cost=0.2)
              for index in range(1, 5)],
        ]
        for padding in (0, 12):
            probes, audit_models = _d2_r05_audit_conflict_probes(padding)
            _write(self.root / '.synodx' / 'model-probes.json',
                   {'schema': 'model-probes/1', 'probes': probes})
            multipliers = {model: 0.2 for model in audit_models}
            multipliers.update({
                model: 0.9 for model in audit_models
                if model.startswith('pad-')})
            multipliers.update({'shared-a': 0.1, 'free-e1': 0.0,
                                'free-e2': 0.0, 'paid-e1': 0.5})
            for mode in ('free_first_weighted', 'cost_first'):
                with self.subTest(mode=mode, padding=padding):
                    patch = {
                        'cost_balance_mode': mode,
                        'quorum_min_reviewers': 3,
                        'quorum_min_supervisors': 2,
                        'model_tier_overrides': {
                            'free-e1': 'tier_e1', 'free-e2': 'tier_e2',
                            'paid-e1': 'tier_e1',
                            **{model: 'tier_s1' for model in audit_models}},
                        'model_credit_multipliers': multipliers,
                    }
                    rows = build_preview_candidates(
                        self.root, _config(**patch), now_ts=1000)
                    exec_ids = {row['model_id'] for row in rows
                                if row['permission_set_id'] == _WRITE}
                    self.assertTrue(
                        {'free-e1', 'free-e2'} <= exec_ids, exec_ids)
                    preview = preview_dashboard_config(
                        self.root, patch, candidates_path=None, **self.paths())
                    result = preview['allocation_preview']
                    self.assertTrue(result['ok'], result)
                    execs = list(
                        result['allocation']['exec_assignments'].values())
                    preview_models = {row['model_id'] for row in execs}
                    self.assertEqual(preview_models,
                                     {'free-e1', 'free-e2'})
                    self.assertEqual(
                        {row['credit_multiplier'] for row in execs}, {0.0})
                    allocation = allocate_diverse_topology(
                        full, exec_roles=('EXEC-E1', 'EXEC-E2'),
                        audit_roles=audit_roles,
                        cost_balance_mode=mode)
                    full_models = {
                        row['model_id']
                        for row in allocation['exec_assignments'].values()}
                    self.assertEqual(preview_models, full_models)

    def test_d2_r05_f_sixty_five_candidates_five_restricted_audit_pools(self):
        audit_roles = ('REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2')
        allowed = {f'pool-audit-{index}': [role]
                   for index, role in enumerate(audit_roles, 1)}
        exec_models = {'free-e1': 'fam-a', 'free-e2': 'fam-a',
                       'paid-e1': 'fam-z'}
        audit_pools = {
            'pool-audit-5': {'shared-a': 'fam-a', 'indep-a': 'fam-b'},
            **{f'pool-audit-{index}': {f'indep-{index}': f'fam-ind-{index}'}
               for index in range(1, 5)},
        }
        for index, count in enumerate((12, 12, 12, 10, 10), 1):
            for pad in range(count):
                name = f'pad-{index}-{pad:02d}'
                audit_pools[f'pool-audit-{index}'][name] = f'fam-pad-{index}-{pad:02d}'
        probes = [_probe('pool-exec', exec_models)] + [
            _probe(pool, models) for pool, models in audit_pools.items()]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        audit_models = [model for models in audit_pools.values() for model in models]
        multipliers = {model: 0.2 for model in audit_models}
        multipliers.update({
            model: 0.9 for model in audit_models if model.startswith('pad-')})
        multipliers.update({'shared-a': 0.1, 'free-e1': 0.0,
                            'free-e2': 0.0, 'paid-e1': 0.5})
        full = [
            _candidate('pool-exec:free-e1', 'fam-a', pool='pool-exec',
                       model='free-e1', tier='tier_e1', cost=0.0),
            _candidate('pool-exec:free-e2', 'fam-a', pool='pool-exec',
                       model='free-e2', tier='tier_e2', cost=0.0),
            _candidate('pool-exec:paid-e1', 'fam-z', pool='pool-exec',
                       model='paid-e1', tier='tier_e1', cost=0.5),
            *[_audit(f'{pool}:{model}', family, pool=pool,
                     cost=multipliers[model])
              for pool, models in audit_pools.items()
              for model, family in models.items()],
        ]
        self.assertEqual(len(full), 65)
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                patch = {
                    'cost_balance_mode': mode,
                    'quorum_min_reviewers': 3,
                    'quorum_min_supervisors': 2,
                    'pool_allowed_roles': allowed,
                    'model_tier_overrides': {
                        'free-e1': 'tier_e1', 'free-e2': 'tier_e2',
                        'paid-e1': 'tier_e1',
                        **{model: 'tier_s1' for model in audit_models}},
                    'model_credit_multipliers': multipliers,
                }
                rows = build_preview_candidates(
                    self.root, _config(**patch), now_ts=1000)
                self.assertEqual(len(rows), 65)
                self.assertTrue(
                    {'free-e1', 'free-e2'}
                    <= {row['model_id'] for row in rows
                        if row['permission_set_id'] == _WRITE})
                preview = preview_dashboard_config(
                    self.root, patch, candidates_path=None, **self.paths())
                result = preview['allocation_preview']
                self.assertTrue(result['ok'], result)
                execs = list(result['allocation']['exec_assignments'].values())
                preview_models = {row['model_id'] for row in execs}
                self.assertEqual(preview_models, {'free-e1', 'free-e2'})
                self.assertEqual({row['credit_multiplier'] for row in execs}, {0.0})
                preview_audits = {
                    row['profile_id']
                    for row in result['allocation']['audit_assignments'].values()}
                allocation = allocate_diverse_topology(
                    full, exec_roles=('EXEC-E1', 'EXEC-E2'),
                    audit_roles=audit_roles, cost_balance_mode=mode,
                    pool_allowed_roles=allowed)
                full_execs = list(allocation['exec_assignments'].values())
                self.assertEqual(
                    {row['model_id'] for row in full_execs}, preview_models)
                self.assertEqual(
                    {row['credit_multiplier'] for row in full_execs}, {0.0})
                self.assertEqual(
                    {row['profile_id']
                     for row in allocation['audit_assignments'].values()},
                    preview_audits)

    def test_d2_r05_g_judge_generation_rank_matches_full_allocation(self):
        probes = [
            _probe('pool-exec', {'free-e1': 'fam-a', 'paid-e1': 'fam-z'}),
            _probe('pool-judge', {'judge-1': 'fam-judge',
                                  'judge-2': 'fam-judge'}),
            _probe('pool-audit-2', {'audit-b': 'fam-b'}),
            _probe('pool-audit-3', {'audit-c': 'fam-c'}),
        ]
        _write(self.root / '.synodx' / 'model-probes.json',
               {'schema': 'model-probes/1', 'probes': probes})
        full = [
            _candidate('pool-exec:free-e1', 'fam-a', pool='pool-exec',
                       model='free-e1', tier='tier_e1', cost=0.0),
            _audit('pool-judge:judge-1', 'fam-judge', pool='pool-judge', cost=0.1),
            _audit('pool-judge:judge-2', 'fam-judge', pool='pool-judge', cost=0.1),
            _audit('pool-audit-2:audit-b', 'fam-b', pool='pool-audit-2', cost=0.1),
            _audit('pool-audit-3:audit-c', 'fam-c', pool='pool-audit-3', cost=0.1),
        ]
        audit_roles = ('REVIEW-1', 'REVIEW-2', 'SUP-1')
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                patch = {
                    'cost_balance_mode': mode,
                    'quorum_min_reviewers': 2,
                    'quorum_min_supervisors': 1,
                    'model_tier_overrides': {
                        'free-e1': 'tier_e1', 'paid-e1': 'tier_e1',
                        'judge-1': 'tier_s1', 'judge-2': 'tier_s1',
                        'audit-b': 'tier_s1', 'audit-c': 'tier_s1'},
                    'model_credit_multipliers': {
                        'free-e1': 0.0, 'paid-e1': 0.5, 'judge-1': 0.1,
                        'judge-2': 0.1, 'audit-b': 0.1, 'audit-c': 0.1},
                }
                rows = build_preview_candidates(
                    self.root, _config(**patch), now_ts=1000)
                self.assertEqual(
                    {row['model_id'] for row in rows
                     if row['permission_set_id'] == _READ},
                    {'judge-1', 'judge-2', 'audit-b', 'audit-c'})
                preview = preview_dashboard_config(
                    self.root, patch, candidates_path=None, **self.paths())
                result = preview['allocation_preview']
                self.assertTrue(result['ok'], result)
                preview_profiles = {
                    row['profile_id']
                    for row in result['allocation']['audit_assignments'].values()}
                allocation = allocate_diverse_topology(
                    full, exec_roles=('EXEC-E1',), audit_roles=audit_roles,
                    cost_balance_mode=mode)
                full_profiles = {
                    row['profile_id']
                    for row in allocation['audit_assignments'].values()}
                self.assertEqual(preview_profiles, full_profiles)
                self.assertEqual(
                    preview_profiles,
                    {'pool-judge:judge-2', 'pool-audit-2:audit-b',
                     'pool-audit-3:audit-c'})

    def test_int_02_paid_preferred_models_do_not_evict_free_family(self):
        free, paid = 'free-z', [f'paid-{index}' for index in range(1, 7)]
        probes = [
            _probe('pool-cb', {**{free: 'fam-free'},
                               **{name: f'fam-paid-{index}'
                                  for index, name in enumerate(paid, 1)}}),
            _probe('pool-audit', {
                'audit-a': 'fam-c', 'audit-b': 'fam-d', 'audit-c': 'fam-e',
                'audit-d': 'fam-f', 'audit-e': 'fam-g'}),
        ]
        audit_models = ('audit-a', 'audit-b', 'audit-c', 'audit-d', 'audit-e')
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                _write(self.root / '.synodx' / 'model-probes.json',
                       {'schema': 'model-probes/1', 'probes': probes})
                patch = {
                    'cost_balance_mode': mode,
                    'model_tier_overrides': {
                        free: 'tier_e1',
                        **{name: 'tier_e1' for name in paid},
                        **{name: 'tier_s1' for name in audit_models}},
                    'model_credit_multipliers': {
                        free: 0.0, **{name: 0.5 for name in paid}},
                    'pool_preferred_models': {'pool-cb': paid},
                }
                config = _config(**patch)
                rows = build_preview_candidates(self.root, config, now_ts=1000)
                exec_ids = {row['model_id'] for row in rows
                            if row['permission_set_id'] == _WRITE}
                self.assertIn(free, exec_ids)
                preview = preview_dashboard_config(
                    self.root, patch, candidates_path=None, **self.paths())
                result = preview['allocation_preview']
                self.assertTrue(result['ok'], result)
                execs = list(result['allocation']['exec_assignments'].values())
                self.assertIn(free, {row['model_id'] for row in execs})
                allocation = allocate_diverse_topology(
                    rows, exec_roles=('EXEC-E1', 'EXEC-E2'),
                    audit_roles=('REVIEW-SPEC', 'REVIEW-QUALITY', 'SUP'),
                    cost_balance_mode=mode, now_ts=0)
                self.assertIn(free, {
                    row['model_id']
                    for row in allocation['exec_assignments'].values()})
                formal = select_turn_executor(
                    self.root,
                    executors=[_slotted(pool='pool-cb', model=name)
                               for name in (free, *paid)],
                    effective_config=config, exec_tier='tier_e1')
                self.assertEqual(formal['resolved_model'], free)
                self.assertEqual(formal['resolved_model_credit'], 0.0)

    def test_d2_r06_restricted_preferred_pool_keeps_unrestricted_pool(self):
        restricted = _candidate(
            'pool-restricted:restricted-m', 'fam-a', pool='pool-restricted',
            model='restricted-m', tier='tier_e1', extra={'preferred_rank': 0})
        open_row = _candidate(
            'pool-open:open-m', 'fam-a', pool='pool-open',
            model='open-m', tier='tier_e1')
        pruned = prune_by_family(
            [restricted, open_row], keep_per_tier=1,
            pool_allowed_roles={'pool-restricted': ['EXEC-E3']})
        self.assertEqual({row['backend_pool_id'] for row in pruned},
                         {'pool-restricted', 'pool-open'})
        legacy = prune_by_family([restricted, open_row], keep_per_tier=1)
        self.assertEqual([row['backend_pool_id'] for row in legacy],
                         ['pool-restricted'])
        allocation = allocate_diverse_topology(
            [restricted, open_row], exec_roles=('EXEC-E1',), audit_roles=(),
            family_keep_per_tier=1,
            pool_allowed_roles={'pool-restricted': ['EXEC-E3']})
        self.assertEqual(
            allocation['exec_assignments']['EXEC-E1']['backend_pool_id'],
            'pool-open')

    def _banded_cross_candidates(self):
        audits = (
            ('s1-free', 'fam-free', 'tier_s1'),
            ('s1-b', 'fam-b', 'tier_s1'),
            ('s1-c', 'fam-c', 'tier_s1'),
            ('ts-d', 'fam-d', 'tier_s'),
            ('ts-e', 'fam-e', 'tier_s'),
        )
        rows = [
            _candidate('pool-exec:free-e2', 'fam-free', pool='pool-exec',
                       model='free-e2', tier='tier_e2', cost=0.0),
            _candidate('pool-exec:paid-e1', 'fam-paid', pool='pool-exec',
                       model='paid-e1', tier='tier_e1', cost=0.3),
        ]
        rows.extend(
            _candidate(f'pool-audit:{model}', family, pool='pool-audit',
                       model=model, tier=tier, cost=0.1,
                       permission=_READ,
                       evidence='verified_readonly_invocation')
            for model, family, tier in audits)
        return rows

    def _assert_banded_preview(self, mode, rows):
        patch = {
            'cost_balance_mode': mode,
            'audit_role_min_tiers': {'REVIEW': 'tier_s', 'SUP': 'tier_s1'},
            'capability_evidence_policy': {'enforce_exec_le_audit': True},
        }
        preview = preview_config_patch(
            self.root, patch, candidates=rows,
            exec_roles=('EXEC-E2',),
            audit_roles=('REVIEW-SPEC', 'REVIEW-QUALITY', 'SUP'),
            **self.paths())
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        allocation = result['allocation']
        assignments = [*allocation['exec_assignments'].values(),
                       *allocation['audit_assignments'].values()]
        self.assertEqual(
            allocation['exec_assignments']['EXEC-E2']['model_id'], 'free-e2')
        self.assertEqual(
            round(sum(row['credit_multiplier'] for row in assignments), 6), 0.3)

    def _assert_banded_select(self, mode, rows):
        models = [{'pool': row['backend_pool_id'], 'model_id': row['model_id'],
                   'origin_family': row['origin_family'],
                   'capability_tier': row['tier']} for row in rows]
        executors = []
        for row in rows:
            executor = _slotted(pool=row['backend_pool_id'], model=row['model_id'])
            if row['permission_set_id'] != _WRITE:
                executor['modes'] = ['ask']
                executor['declared_readonly'] = True
            executors.append(executor)
        for row in rows:
            record_evidence(
                self.root, pool=row['backend_pool_id'], model=row['model_id'],
                evidence_tier=row['evidence_tier'], now_ts=1000,
                ttl_seconds=3600)
        quota = {
            (row['backend_pool_id'], row['model_id']): {
                'quota_exhausted': False,
                'credit_multiplier': row['credit_multiplier']}
            for row in rows}
        selection_policy = {
            'cost_balance_mode': mode,
            'audit_role_min_tiers': {'REVIEW': 'tier_s', 'SUP': 'tier_s1'}}
        result = select_seats(
            self.root, models=models, selection_policy=selection_policy,
            executors=executors, exec_roles=('EXEC-E2',),
            audit_roles=('REVIEW-SPEC', 'REVIEW-QUALITY', 'SUP'),
            now_ts=1000, quota_evidence=quota,
            evidence_policy={'enforce_exec_le_audit': True},
            ondemand_probe=False)
        self.assertTrue(result['ok'], result)
        seats = [*result['exec_seats'], *result['audit_seats']]
        self.assertEqual(result['exec_seats'][0]['model'], 'free-e2')
        self.assertEqual(
            round(sum(row['credit_multiplier'] for row in seats), 6), 0.3)

    def test_d2_final_b01_cost_modes_compare_across_feasible_audit_bands(self):
        for mode in ('free_first_weighted', 'cost_first'):
            with self.subTest(mode=mode):
                rows = self._banded_cross_candidates()
                self._assert_banded_preview(mode, rows)
                self._assert_banded_select(mode, rows)

    def _b02_models(self):
        return [
            {'pool': 'pool-cb', 'model_id': 'alias', 'origin_family': 'fam-alias',
             'declared_family': 'fam-alias', 'observed_model_id': 'blocked-v1',
             'capability_tier': 'tier_e1'},
            {'pool': 'pool-cb', 'model_id': 'backup', 'origin_family': 'fam-backup',
             'capability_tier': 'tier_e1'},
        ]

    def _assert_b02_preview(self, mode, excluded):
        patch = {
            'cost_balance_mode': mode,
            'model_tier_overrides': {'alias': 'tier_e1', 'backup': 'tier_e1'},
            'model_credit_multipliers': {'alias': 0.0, 'backup': 0.6},
        }
        if excluded:
            patch['exclude_model_prefixes'] = ['blocked']
        config = preview_config_patch(self.root, patch, **self.paths())['next_effective']
        candidates_path = self.base / 'b02-candidates.json'
        _write(candidates_path, {'candidates': self._b02_models()})
        rows = build_preview_candidates(
            self.root, config, candidates_path=candidates_path, now_ts=1000)
        by_model = {row['model_id']: row for row in rows}
        self.assertEqual(by_model['alias'].get('observed_model_id'), 'blocked-v1')
        expected_blocked = frozenset({'pool-cb:alias'}) if excluded else frozenset()
        self.assertEqual(_policy_blocked_profiles(rows, config), expected_blocked)
        preview = preview_config_patch(
            self.root, patch, candidates=rows, exec_roles=('EXEC-E1',),
            audit_roles=(), **self.paths())
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        chosen = result['allocation']['exec_assignments']['EXEC-E1']
        self.assertEqual(chosen['model_id'], 'backup' if excluded else 'alias')

    def _assert_b02_select(self, mode, excluded):
        for model in ('alias', 'backup'):
            record_evidence(self.root, pool='pool-cb', model=model,
                            evidence_tier='verified_isolated_write',
                            now_ts=1000, ttl_seconds=3600)
        quota = {
            ('pool-cb', 'alias'): {'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-cb', 'backup'): {'quota_exhausted': False, 'credit_multiplier': 0.6},
        }
        policy = {'cost_balance_mode': mode}
        if excluded:
            policy['exclude_model_prefixes'] = ['blocked']
        result = select_seats(
            self.root, models=self._b02_models(), selection_policy=policy,
            executors=[_slotted(pool='pool-cb', model=name)
                       for name in ('alias', 'backup')],
            exec_roles=('EXEC-E1',), audit_roles=(), author_families=(),
            now_ts=1000, quota_evidence=quota, ondemand_probe=False)
        self.assertTrue(result['ok'], result)
        self.assertEqual([seat['model'] for seat in result['exec_seats']],
                         ['backup' if excluded else 'alias'])
        deselected = {row['model_id']: row['deselection_reason']
                      for row in result['gate_summary']['deselected']}
        self.assertEqual(
            deselected.get('alias'),
            'excluded_by_model_prefix' if excluded else None)

    def test_d2_final_b02_observed_model_id_prefix_matches_preview_and_select(self):
        for mode in ('free_first_weighted', 'cost_first'):
            for excluded in (True, False):
                with self.subTest(mode=mode, excluded=excluded):
                    self._assert_b02_preview(mode, excluded)
                    self._assert_b02_select(mode, excluded)

    def test_u04_paid_fallback_when_no_free_model_meets_tier(self):
        rows = [
            _candidate('free-low', 'fam-a', pool='pool-a',
                       model='free-low', tier='tier_e3', cost=0.0),
            _candidate('paid-high', 'fam-b', pool='pool-b',
                       model='paid-high', tier='tier_e1', cost=0.5),
        ]
        allocation = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1',), audit_roles=(),
            cost_balance_mode='free_first_weighted')
        self.assertEqual(allocation['exec_assignments']['EXEC-E1']['model_id'],
                         'paid-high')
        config = _config(
            cost_balance_mode='free_first_weighted',
            pool_preferred_models={'alpha': ['free-low', 'paid-high']},
            model_tier_overrides={'free-low': 'tier_e3', 'paid-high': 'tier_e1'},
            model_credit_multipliers={'free-low': 0.0, 'paid-high': 0.5})
        chosen = select_turn_executor(
            self.root, executors=[_slotted(pool='alpha')],
            effective_config=config, exec_tier='tier_e1')
        self.assertEqual(chosen['resolved_model'], 'paid-high')
        self.assertEqual(chosen['resolved_model_credit'], 0.5)
        self.assertEqual(chosen['resolved_model_cost_source'], 'config_model')

    def test_u04_weighted_then_cost_default_compatible(self):
        config = _config(
            pool_preferred_models={'alpha': ['expensive-m', 'cheap-m']},
            model_credit_multipliers={'expensive-m': 2.0, 'cheap-m': 0.1})
        config.pop('cost_balance_mode')
        chosen = select_turn_executor(
            self.root, executors=[_slotted(pool='alpha')],
            effective_config=config)
        self.assertEqual(chosen['resolved_model'], 'expensive-m')
        self.assertNotIn('resolved_model_credit', chosen)
        self.assertNotIn('resolved_model_cost_source', chosen)
        rows = [
            _candidate('fa', 'fam-1', pool='pool-free', model='fa', cost=0.0),
            _candidate('fb', 'fam-1', pool='pool-free', model='fb', cost=0.0),
            _candidate('pd', 'fam-3', pool='pool-paid', model='pd', cost=0.5),
        ]
        allocation = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1', 'EXEC-E2'), audit_roles=())
        self.assertEqual(
            {row['model_id'] for row in allocation['exec_assignments'].values()},
            {'fa', 'pd'})

    def test_u04_audit_prior_only_tier_rejected_by_dispatch_seats(self):
        prior_path = self.root / 'prior.json'
        _write(prior_path, _prior({'model-audit': {'prior_tier': 'tier_s1'}}))
        prior = load_public_prior_for_config(
            self.root, {'public_prior_path': 'prior.json'})
        record_evidence(self.root, pool='pool-p', model='model-audit',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=1000, ttl_seconds=3600)
        models = [{'pool': 'pool-p', 'model_id': 'model-audit',
                   'origin_family': 'fam-a', 'capability_tier': None}]
        quota = {('pool-p', 'model-audit'): {
            'quota_exhausted': False, 'credit_multiplier': 0.1}}
        result = select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy(
                {'public_prior_path': 'prior.json'}),
            executors=[], exec_roles=(), audit_roles=('SUP-1',),
            now_ts=1000, quota_evidence=quota, public_prior=prior,
            ondemand_probe=False)
        self.assertFalse(result['ok'])
        self.assertFalse(result.get('audit_seats'))
        self.assertIn({'pool': 'pool-p', 'model': 'model-audit',
                       'probed_tier': None}, result['skipped']['tier_unknown'])
        self.assertEqual(result['hold']['code'],
                         'insufficient_distinct_audit_families')


class ProjectionAndControlCenterTests(WorkspaceTestCase):
    def test_u06_capability_matrix_reflects_pool_acl_include_and_prior(self):
        _write(self.root / 'prior.json', _prior({
            'pool-cb:free-m': {'free_tier': True, 'credit_multiplier': 0.0,
                               'prior_tier': 'tier_s1'},
            'pool-cb:prior-exec': {'credit_multiplier': 0.0,
                                   'prior_tier': 'tier_e1'},
        }))
        effective = _config(
            pool_include_models={'pool-cb': ['free-m']},
            pool_allowed_roles={'pool-cb': ['EXEC-E3']},
            public_prior_path='prior.json', cost_balance_mode='free_first_weighted')
        doc = sync_project_capability_matrix(
            self.root, effective_config=effective, allow_live_probe=False,
            use_global_fallbacks=False, verify_live_config=False, now_ts=1000,
            scanned_models=[
                {'pool': 'pool-cb', 'model_id': 'free-m', 'source': 'live_probe',
                 'origin_family': 'fam-free'},
                {'pool': 'pool-cb', 'model_id': 'other-m', 'source': 'live_probe',
                 'origin_family': 'fam-other', 'capability_tier': 'tier_e1'},
                {'pool': 'pool-cb', 'model_id': 'prior-exec', 'source': 'live_probe',
                 'origin_family': 'fam-prior'},
            ])
        pool = doc['pools']['pool-cb']
        self.assertEqual(pool['allowed_roles'], ['EXEC-E3'])
        free = doc['models'][encode_model_key('pool-cb', 'free-m')]
        self.assertEqual(free['capability_tier'], 'tier_s1')
        self.assertEqual(free['credit_multiplier'], 0.0)
        self.assertEqual(free['cost_source'], 'public_prior')
        self.assertEqual(free['allowed_roles'], ['EXEC-E3'])
        other = doc['models'][encode_model_key('pool-cb', 'other-m')]
        self.assertEqual(other['block_reason'], 'excluded_by_pool_model_allowlist')
        prior_exec = doc['models'][encode_model_key('pool-cb', 'prior-exec')]
        self.assertEqual(prior_exec['capability_tier'], 'tier_e1')
        self.assertEqual(prior_exec['credit_multiplier'], 0.0)
        self.assertEqual(prior_exec['cost_source'], 'public_prior')
        self.assertEqual(prior_exec['block_reason'],
                         'excluded_by_pool_model_allowlist')

    def test_u07_preview_candidates_preserve_zero_and_mark_unknown_fallback(self):
        _write(self.root / '.synodx' / 'model-probes.json', {
            'schema': 'model-probes/1',
            'probes': [_probe('pool-cb', {'zero-m': 'fam-a',
                                          'unknown-m': 'fam-b'})],
        })
        config = {
            'model_tier_overrides': {'zero-m': 'tier_e1', 'unknown-m': 'tier_e1'},
            'model_credit_multipliers': {'zero-m': 0.0},
        }
        rows = build_preview_candidates(self.root, config, now_ts=1000)
        by_model = {row['model_id']: row for row in rows}
        zero = by_model['zero-m']
        self.assertEqual(zero['credit_multiplier'], 0.0)
        self.assertEqual(zero['cost_source'], 'config_model')
        self.assertIs(zero['credit_is_preview_fallback'], False)
        unknown = by_model['unknown-m']
        self.assertIsNone(unknown['cost_source'])
        self.assertIs(unknown['credit_is_preview_fallback'], True)
        self.assertNotEqual(unknown['credit_multiplier'], 0.0)

    def test_d2_known_quota_default_and_credit_metadata_contract(self):
        save_synced_project_matrix(
            self.root, project_id='p', config_digest='d',
            pools={'pool-a': {'usage_weight': 1.0}},
            models={
                'pool-a:declared': {
                    'pool': 'pool-a', 'model_id': 'declared',
                    'quota_exhausted': False, 'credit_multiplier': 0.0,
                    'cost_source': 'declared'},
                'pool-a:derived': {
                    'pool': 'pool-a', 'model_id': 'derived',
                    'quota_exhausted': False, 'credit_multiplier': 0.5},
                'pool-a:unknown': {
                    'pool': 'pool-a', 'model_id': 'unknown',
                    'quota_exhausted': False},
            }, now_ts=100)
        compact = load_project_known_quota(self.root)
        self.assertEqual(compact, {
            ('pool-a', 'declared'): {
                'quota_exhausted': False, 'credit_multiplier': 0.0},
            ('pool-a', 'derived'): {
                'quota_exhausted': False, 'credit_multiplier': 0.5},
            ('pool-a', 'unknown'): {
                'quota_exhausted': False, 'credit_multiplier': None},
        })
        rich = load_project_known_quota(self.root, include_credit_metadata=True)
        self.assertEqual(rich[('pool-a', 'declared')], {
            'quota_exhausted': False, 'credit_multiplier': 0.0,
            'cost_source': 'declared', 'credit_origin': 'declared'})
        self.assertEqual(rich[('pool-a', 'derived')], {
            'quota_exhausted': False, 'credit_multiplier': 0.5,
            'cost_source': None, 'credit_origin': 'matrix_derived'})
        self.assertEqual(rich[('pool-a', 'unknown')], {
            'quota_exhausted': False, 'credit_multiplier': None,
            'cost_source': None, 'credit_origin': None})

    def test_u08_control_center_exposes_new_controls_and_alignment_preview(self):
        html = render_control_center_panel_html()
        js = get_control_center_client_js()
        control_ids = (
            'cfg-cost-balance-mode', 'cfg-pool-allowed-roles',
            'cfg-public-prior-path', 'cfg-probe-budget-per-dispatch',
            'cfg-allowed-audit-granularities', 'cfg-alignment-preview',
        )
        for control_id in control_ids:
            self.assertIn(f'id="{control_id}"', html)
            self.assertIn(control_id, js)
        self.assertIn('const align = byId("cfg-alignment-preview"); '
                      'if (align) align.innerHTML = "";', js)
        self.assertIn('const node = byId("cfg-alignment-preview"); '
                      'if (!node) return;', js)
        self.assertIn('function alignmentHtml(preview)', js)
        self.assertIn('esc(poolName)', js)
        self.assertIn('esc(role)', js)
        self.assertIn('esc(model && model.model_id != null ? model.model_id : "")', js)


class CacheAndSimulationTests(WorkspaceTestCase):
    def _select_exec(self, quota, *, multipliers=None, prior=None):
        record_evidence(self.root, pool='pool-p', model='model-exec',
                        evidence_tier='verified_isolated_write',
                        now_ts=1000, ttl_seconds=3600)
        models = [{'pool': 'pool-p', 'model_id': 'model-exec',
                   'origin_family': 'fam-e', 'capability_tier': 'tier_e1'}]
        executors = [{'pool': 'pool-p', 'model_id': 'model-exec',
                      'modes': ['work'],
                      'argv_template': [_PY, '-c', _ECHO]}]
        return select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=executors, exec_roles=('EXEC-E3',), audit_roles=(),
            now_ts=1000, quota_evidence=quota,
            model_credit_multipliers=multipliers, public_prior=prior,
            ondemand_probe=False)

    def test_u09_matrix_derived_cache_does_not_override_live_cost(self):
        stale_quota = {('pool-p', 'model-exec'): {
            'quota_exhausted': False, 'credit_multiplier': 0.8,
            'credit_origin': 'matrix_derived'}}
        live_config = self._select_exec(
            stale_quota, multipliers={'model-exec': 0.0})
        self.assertTrue(live_config['ok'])
        seat = live_config['exec_seats'][0]
        self.assertEqual((seat['credit_multiplier'], seat['cost_source']),
                         (0.0, 'config_model'))
        _write(self.root / 'prior.json', _prior({
            'model-exec': {'free_tier': True, 'credit_multiplier': 0.0}}))
        prior = load_public_prior_for_config(
            self.root, {'public_prior_path': 'prior.json'})
        prior_config = self._select_exec(stale_quota, prior=prior)
        self.assertTrue(prior_config['ok'])
        seat = prior_config['exec_seats'][0]
        self.assertEqual((seat['credit_multiplier'], seat['cost_source']),
                         (0.0, 'public_prior'))
        explicit = {('pool-p', 'model-exec'): {
            'quota_exhausted': False, 'credit_multiplier': 0.8}}
        declared = self._select_exec(explicit, multipliers={'model-exec': 0.0})
        self.assertTrue(declared['ok'])
        seat = declared['exec_seats'][0]
        self.assertEqual((seat['credit_multiplier'], seat['cost_source']),
                         (0.8, 'declared'))

    def test_u09_five_pool_weighted_free_first_simulation_shares(self):
        pools = ('p1', 'p2', 'p3', 'p4', 'p5')
        weights = {'p1': 5.0, 'p2': 2.0, 'p3': 1.0, 'p4': 1.0, 'p5': 1.0}
        _write(self.root / '.synodx' / 'model-probes-cache.json', {
            'schema': 'model-probes-cache/1',
            'results': {
                pool: {'status': 'ok',
                       'models': [{'model_id': f'{pool}-free',
                                   'capability_tier': 'tier_e1'}]}
                for pool in pools
            },
        })
        executors = [_slotted(pool=pool, model=f'{pool}-free') for pool in pools]
        config = _config(
            pool_usage_weights=weights, cost_balance_mode='free_first_weighted',
            model_credit_multipliers={f'{pool}-free': 0.0 for pool in pools})
        usage = {}
        for _ in range(10):
            chosen = select_turn_executor(
                self.root, mode='work', effective_config=config,
                executors=executors, prior_usage=usage, exec_tier='tier_e1')
            self.assertEqual(chosen['resolved_model_credit'], 0.0)
            pool = chosen['pool']
            usage[pool] = usage.get(pool, 0) + 1
        self.assertEqual(usage, {'p1': 5, 'p2': 2, 'p3': 1, 'p4': 1, 'p5': 1})


if __name__ == '__main__':
    unittest.main()
