"""Regression: preferred/bound models survive dispatch and preview pruning."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.performance import measure
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.dashboard.dashboard_preview_candidates import _pool_cap, build_preview_candidates
from synodx.interfaces.dashboard.dashboard_snapshot_service import preview_dashboard_config
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_PY = sys.executable
_AUDIT_EVID = 'verified_readonly_invocation'


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')


def _probe(pool: str, families: dict) -> dict:
    code = 'import sys; w = sys.stdout.write; ' + ''.join(
        f'w("model: {model}\\n"); ' for model in families)
    ordered = sorted(families.items(), key=lambda item: (-len(item[0]), item[0]))
    return {'pool': pool,
            'source': {'kind': 'command', 'argv': [_PY, '-c', code], 'timeout_sec': 20},
            'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
            'family_rules': [{'prefix': model, 'family': family}
                             for model, family in ordered]}


def _json_probe(pool: str, families: dict, path: Path) -> dict:
    ordered = sorted(families.items(), key=lambda item: (-len(item[0]), item[0]))
    return {'pool': pool,
            'source': {'kind': 'json_file', 'path': str(path)},
            'parse': {'kind': 'json_list', 'list_key': 'models', 'id_key': 'id'},
            'family_rules': [{'prefix': model, 'family': family}
                             for model, family in ordered]}


def _seed(root: Path, probes: list) -> None:
    _write(root / '.synodx' / 'model-probes.json',
           {'schema': 'model-probes/1', 'probes': probes})


def _models(rows: list) -> list:
    return [{'pool': pool, 'model_id': model, 'origin_family': family,
             'capability_tier': 'tier_s1'} for pool, model, family in rows]


def _audit_executors(rows: list) -> list:
    return [{'pool': pool, 'model_id': model, 'modes': ['ask'],
             'declared_readonly': True} for pool, model, _family in rows]


def _preview_models(root: Path, config: dict, pool: str) -> set:
    rows = build_preview_candidates(root, config, now_ts=1000) or ()
    return {row['model_id'] for row in rows if row['backend_pool_id'] == pool}


class DispatchPreferenceAlignmentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        fake_home = base / '_home'
        fake_home.mkdir(exist_ok=True)
        env = {'HOME': str(fake_home), 'USERPROFILE': str(fake_home),
               'SYNODX_REGISTRY_PATH': str(fake_home / 'registry.json')}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = base / 'proj'
        self.root.mkdir()
        self.global_path = base / 'home' / 'user-config.json'
        self.project_path = self.root / 'coordination' / 'project-config.json'

    def _preview(self, patch):
        return preview_dashboard_config(
            self.root, patch, global_config_path=self.global_path,
            project_config_path=self.project_path, candidates_path=None)

    def _select_audit(self, rows, policy, audit_roles):
        for pool, model, _family in rows:
            record_evidence(self.root, pool=pool, model=model,
                            evidence_tier=_AUDIT_EVID, now_ts=1000, ttl_seconds=3600)
        quota = {(pool, model): {'quota_exhausted': False, 'credit_multiplier': 0.2}
                 for pool, model, _family in rows}
        return select_seats(
            self.root, models=_models(rows),
            selection_policy=validate_selection_policy(policy),
            executors=_audit_executors(rows),
            exec_roles=(), audit_roles=audit_roles, now_ts=1000, quota_evidence=quota)

    def test_isolated_test_home_restores_environment(self):
        from synodx.interfaces.governance.verification import _isolated_test_home
        os.environ['HOME'] = 'original-home'
        os.environ['USERPROFILE'] = 'original-profile'
        os.environ.pop('SYNODX_REGISTRY_PATH', None)
        with _isolated_test_home() as isolated:
            isolated_home = str(isolated / 'home')
            self.assertEqual(os.environ['HOME'], isolated_home)
            self.assertEqual(os.environ['USERPROFILE'], isolated_home)
            registry = Path(os.environ['SYNODX_REGISTRY_PATH'])
            self.assertTrue(registry.is_relative_to(isolated))
            self.assertTrue(Path(isolated_home).is_dir())
        self.assertEqual(os.environ['HOME'], 'original-home')
        self.assertEqual(os.environ['USERPROFILE'], 'original-profile')
        self.assertNotIn('SYNODX_REGISTRY_PATH', os.environ)

    def test_isolated_test_home_forwards_and_restores_archify_renderer(self):
        from synodx.interfaces.governance.verification import _isolated_test_home
        fake_real_home = Path(self._tmp.name) / 'real-home'
        renderer = (fake_real_home / '.agents' / 'skills' / 'archify'
                    / 'renderers' / 'workflow' / 'render-workflow.mjs')
        renderer.parent.mkdir(parents=True)
        renderer.write_text('// renderer\n', encoding='utf-8')
        with mock.patch('pathlib.Path.home', return_value=fake_real_home):
            os.environ.pop('ARCHIFY_WORKFLOW_RENDERER', None)
            with _isolated_test_home():
                self.assertEqual(os.environ.get('ARCHIFY_WORKFLOW_RENDERER'),
                                 str(renderer))
            self.assertNotIn('ARCHIFY_WORKFLOW_RENDERER', os.environ)
            os.environ['ARCHIFY_WORKFLOW_RENDERER'] = 'custom-renderer'
            with _isolated_test_home():
                self.assertEqual(os.environ.get('ARCHIFY_WORKFLOW_RENDERER'),
                                 'custom-renderer')
            self.assertEqual(os.environ.get('ARCHIFY_WORKFLOW_RENDERER'),
                             'custom-renderer')
            os.environ.pop('ARCHIFY_WORKFLOW_RENDERER', None)

    def test_dispatch_prefers_configured_order_over_dictionary_order(self):
        rows = [('pool-a', 'model-6.1', 'family-a'), ('pool-a', 'model-6.3', 'family-a')]
        result = self._select_audit(
            rows, {'pool_preferred_models': {'pool-a': ['model-6.3', 'model-6.1']}},
            ('REVIEW-1',))
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['audit_seats'][0]['model'], 'model-6.3')

    def test_dispatch_honors_role_model_binding(self):
        rows = [('pool-a', 'model-6.1', 'family-a'), ('pool-a', 'model-6.3', 'family-a')]
        result = self._select_audit(rows, {'role_model_bindings': {'SUP-1': 'model-6.3'}},
                                    ('SUP-1',))
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['audit_seats'][0]['model'], 'model-6.3')

    def test_preview_prefers_configured_order_over_dictionary_order(self):
        _seed(self.root, [
            _probe('pool-a', {'model-6.1': 'family-a', 'model-6.3': 'family-a'}),
            _probe('pool-b', {'model-b1': 'family-b'}),
            _probe('pool-c', {'model-c1': 'family-c'}),
            _probe('pool-exec', {'exec-one': 'family-x', 'exec-two': 'family-y'})])
        preview = self._preview({
            'model_tier_overrides': {'model-6.1': 'tier_s1', 'model-6.3': 'tier_s1',
                                     'model-b1': 'tier_s1', 'model-c1': 'tier_s1',
                                     'exec-one': 'tier_e1', 'exec-two': 'tier_e1'},
            'pool_preferred_models': {'pool-a': ['model-6.3', 'model-6.1']},
            'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1})
        allocation = preview['allocation_preview']
        self.assertTrue(allocation['ok'], allocation)
        pool_a = [row['model_id']
                  for row in allocation['allocation']['audit_assignments'].values()
                  if row['backend_pool_id'] == 'pool-a']
        self.assertTrue(pool_a, allocation)
        self.assertEqual(set(pool_a), {'model-6.3'})

    def test_preview_keeps_bound_model_through_pruning(self):
        _seed(self.root, [
            _probe('pool-a', {'model-6.0': 'family-a', 'model-6.1': 'family-a',
                              'model-6.3': 'family-a'}),
            _probe('pool-b', {'model-b1': 'family-b', 'model-c1': 'family-c'}),
            _probe('pool-exec', {'exec-one': 'family-x', 'exec-two': 'family-y'})])
        preview = self._preview({
            'model_tier_overrides': {'model-6.0': 'tier_s1', 'model-6.1': 'tier_s1',
                                     'model-6.3': 'tier_s1', 'model-b1': 'tier_s1',
                                     'model-c1': 'tier_s1', 'exec-one': 'tier_e1',
                                     'exec-two': 'tier_e1'},
            'role_model_bindings': {'SUP-1': 'model-6.3'},
            'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1})
        allocation = preview['allocation_preview']
        self.assertTrue(allocation['ok'], allocation)
        self.assertEqual(allocation['allocation']['audit_assignments']
                         ['SUP-1']['model_id'], 'model-6.3')

    def test_large_discovery_preview_prefers_model(self):
        models_path = self.root / 'models.json'
        rows, probes = [], []
        for number in range(1, 6):
            families = {f'model-6.{index}': f'fam-{number}-a' if index <= 7
                        else f'fam-{number}-b' for index in range(1, 15)}
            families['model-exec-a'] = f'exec-{number}-a'
            families['model-exec-b'] = f'exec-{number}-b'
            rows.extend({'id': model} for model in families)
            probes.append(_json_probe(f'pool-{number}', families, models_path))
        _write(models_path, {'models': rows})
        _seed(self.root, probes)
        overrides = {**{f'model-6.{index}': 'tier_s1' for index in range(1, 15)},
                     'model-exec-a': 'tier_e1', 'model-exec-b': 'tier_e1'}
        preferred = {f'pool-{number}': ['model-6.9'] for number in range(1, 6)}
        with measure("discovery"):
            preview = self._preview({'model_tier_overrides': overrides,
                                     'pool_preferred_models': preferred})
        allocation = preview['allocation_preview']
        self.assertTrue(allocation['ok'], allocation)
        chosen = {row['model_id']
                  for row in allocation['allocation']['audit_assignments'].values()}
        self.assertIn('model-6.9', chosen)

    def test_same_bucket_keeps_every_preferred_model(self):
        _seed(self.root, [_probe('pool-a', {'m1': 'family-a', 'm2': 'family-a',
                                           'm3': 'family-a'})])
        kept = _preview_models(self.root, {
            'model_tier_overrides': {model: 'tier_s1' for model in ('m1', 'm2', 'm3')},
            'pool_preferred_models': {'pool-a': ['m2', 'm3']}}, 'pool-a')
        self.assertEqual(kept, {'m2', 'm3'})

    def test_verified_model_outranks_unverified_in_bucket(self):
        _seed(self.root, [_probe('pool-a', {'m1': 'family-a', 'm2': 'family-a'})])
        record_evidence(self.root, pool='pool-a', model='m2',
                        evidence_tier=_AUDIT_EVID, now_ts=1000, ttl_seconds=3600)
        kept = _preview_models(self.root, {
            'model_tier_overrides': {'m1': 'tier_s1', 'm2': 'tier_s1'}}, 'pool-a')
        self.assertEqual(kept, {'m2'})

    def test_single_pool_cap_keeps_four_audit_families(self):
        _seed(self.root, [_probe('pool-a', {f'a{i}': f'fam-{i}' for i in range(1, 5)})])
        kept = _preview_models(self.root, {
            'model_tier_overrides': {f'a{i}': 'tier_s1' for i in range(1, 5)}}, 'pool-a')
        self.assertEqual(kept, {'a1', 'a2', 'a3', 'a4'})

    def test_two_pool_cap_keeps_verified_family_first(self):
        _seed(self.root, [
            _probe('pool-a', {f'a{i}': f'fam-{i}' for i in range(1, 5)}),
            _probe('pool-b', {'b1': 'fam-9'})])
        record_evidence(self.root, pool='pool-a', model='a4',
                        evidence_tier=_AUDIT_EVID, now_ts=1000, ttl_seconds=3600)
        overrides = {f'a{i}': 'tier_s1' for i in range(1, 5)} | {'b1': 'tier_s1'}
        kept = _preview_models(self.root, {'model_tier_overrides': overrides}, 'pool-a')
        self.assertEqual(len(kept), 3)
        self.assertIn('a4', kept)
        self.assertNotIn('a3', kept)

    def test_disabled_pools_do_not_shrink_active_pool_cap(self):
        pools = {'pool-shared': {'ex1': 'fam-exec', 'ex2': 'fam-exec-2', 'sh1': 'fam-exec'},
                 'pool-two': {'tw1': 'fam-a', 'tw2': 'fam-b'},
                 'pool-three': {'th1': 'fam-c'}, 'pool-four': {'fo1': 'fam-d'}}
        pools.update({f'pool-off-{i}': {f'off{i}': f'fam-off-{i}'} for i in range(1, 4)})
        _seed(self.root, [_probe(pool, families) for pool, families in pools.items()])
        overrides = {model: 'tier_s1' for families in pools.values() for model in families}
        overrides.update(ex1='tier_e1', ex2='tier_e2')
        preview = self._preview({
            'model_tier_overrides': overrides,
            'pool_gates': {f'pool-off-{i}': False for i in range(1, 4)},
            'quorum_min_reviewers': 2, 'quorum_min_supervisors': 2})
        allocation = preview['allocation_preview']
        self.assertTrue(allocation['ok'], allocation)

    def test_overlapping_families_across_five_pools_preserve_distinct_quorum(self):
        families = {f'm{i}': f'fam-{i}' for i in range(1, 6)}
        probes = [_probe(f'audit-{number}', families) for number in range(1, 6)]
        probes.append(_probe('pool-exec', {'exec-a': 'exec-a', 'exec-b': 'exec-b'}))
        _seed(self.root, probes)
        overrides = {**{model: 'tier_s1' for model in families},
                     'exec-a': 'tier_e1', 'exec-b': 'tier_e2'}
        preview = self._preview({'model_tier_overrides': overrides,
                                 'quorum_min_reviewers': 2,
                                 'quorum_min_supervisors': 2})
        allocation = preview['allocation_preview']
        self.assertTrue(allocation['ok'], allocation)
        chosen = {row['origin_family']
                  for row in allocation['allocation']['audit_assignments'].values()}
        self.assertGreaterEqual(len(chosen), 4)

    def test_single_pool_cap_prunes_seventh_audit_family(self):
        _seed(self.root, [_probe('pool-a', {f'a{i}': f'fam-{i}' for i in range(1, 8)})])
        kept = _preview_models(self.root, {
            'model_tier_overrides': {f'a{i}': 'tier_s1' for i in range(1, 8)}}, 'pool-a')
        self.assertEqual(len(kept), 6)
        self.assertNotIn('a7', kept)

    def test_four_active_weighted_pools_spread_exec(self):
        models_path = self.root / 'models.json'
        rows, probes = [], []
        for number in range(1, 5):
            families = {f'p{number}-e{i}': f'f{number}-e{i}' for i in range(1, 5)}
            families.update({f'p{number}-a{i}': f'f{number}-a{i}' for i in range(1, 4)})
            rows.extend({'id': model} for model in families)
            probes.append(_json_probe(f'pool-{number}', families, models_path))
        _write(models_path, {'models': rows})
        _seed(self.root, probes)
        overrides = {**{f'p{n}-e{i}': 'tier_e1' for n in range(1, 5) for i in range(1, 5)},
                     **{f'p{n}-a{i}': 'tier_s1' for n in range(1, 5) for i in range(1, 4)}}
        with measure("weighted"):
            preview = self._preview({
                'model_tier_overrides': overrides,
                'pool_usage_weights': {'pool-1': 4.0, 'pool-2': 2.0, 'pool-3': 2.0, 'pool-4': 2.0},
                'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1})
        self.assertEqual(_pool_cap(4), 2)
        allocation = preview['allocation_preview']
        self.assertTrue(allocation['ok'], allocation)
        seats = [row['backend_pool_id'] for row in allocation['allocation']['exec_assignments'].values()]
        self.assertEqual(len(seats), 2)
        self.assertEqual(len(set(seats)), 2)
        auditors = allocation['allocation']['audit_assignments'].values()
        self.assertEqual(len({row['origin_family'] for row in auditors}), 3)
        self.assertIn('pool-1', seats)


if __name__ == '__main__':
    unittest.main()
