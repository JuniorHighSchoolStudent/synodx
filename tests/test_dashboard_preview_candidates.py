"""Preview allocation matrix fed by live discovery, without faking evidence."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.dashboard.dashboard_preview_candidates import build_preview_candidates
from synodx.interfaces.dashboard.dashboard_snapshot_service import preview_dashboard_config
from synodx.policy.config.layered_config_manager import LayeredConfigError

_PY = sys.executable
_OVERRIDES = {'exec-one': 'tier_e1', 'exec-two': 'tier_e1', 'audit-one': 'tier_s1',
              'audit-two': 'tier_s1', 'audit-extra': 'tier_s1'}
_EXEC = ('tier_e1', 'verified_isolated_worktree_write', 'verified_isolated_write')
_AUDIT = ('tier_s1', 'readonly_zero_shell_zero_write', 'verified_readonly_invocation')


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')


def _probe(pool, families):
    code = 'import sys; w = sys.stdout.write; ' + ''.join(
        f'w("model: {model}\\n"); ' for model in families)
    return {'pool': pool,
            'source': {'kind': 'command', 'argv': [_PY, '-c', code], 'timeout_sec': 20},
            'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
            'family_rules': [{'prefix': model, 'family': family}
                             for model, family in families.items()]}


def _seed_probes(root: Path) -> None:
    _write(root / '.synodx' / 'model-probes.json', {'schema': 'model-probes/1', 'probes': [
        _probe('pool-multi', {'exec-one': 'family-a', 'exec-two': 'family-b',
                              'audit-one': 'family-c'}),
        _probe('pool-extra', {'audit-two': 'family-d', 'audit-extra': 'family-e'}),
    ]})


def _seed_families(root: Path, audits: dict, execs: dict) -> None:
    _write(root / '.synodx' / 'model-probes.json', {'schema': 'model-probes/1', 'probes': [
        _probe('pool-audit', audits), _probe('pool-exec', execs)]})


def _profile(name, family, shape) -> dict:
    tier, permission, evidence = shape
    return {'profile_id': f'pool-pick:{name}', 'runtime_id': 'pool-pick', 'model_id': name,
            'permission_set_id': permission, 'origin_family': family,
            'backend_pool_id': 'pool-pick', 'tier': tier, 'evidence_tier': evidence,
            'handshake_passed': True, 'available': True, 'quota_exhausted': False,
            'expires_at': 100, 'credit_multiplier': 0.2}


def _explicit_candidates() -> list:
    rows = [_profile('pick-exec-1', 'family-x', _EXEC),
            _profile('pick-exec-2', 'family-y', _EXEC)]
    rows.extend(_profile(f'pick-audit-{index}', family, _AUDIT)
                for index, family in enumerate(('family-p', 'family-q', 'family-r', 'family-s', 'family-t'), 1))
    return rows


class DashboardPreviewCandidatesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / 'proj'
        self.root.mkdir()
        self.global_path = base / 'home' / 'user-config.json'
        self.project_path = self.root / 'coordination' / 'project-config.json'

    def tearDown(self):
        self._tmp.cleanup()

    def _preview(self, patch, **kwargs):
        return preview_dashboard_config(
            self.root, patch, global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)

    def test_empty_project_keeps_allocation_preview_none(self):
        preview = self._preview({'pool_usage_weights': {'pool-a': 2.0}})
        self.assertTrue(preview['ok'])
        self.assertIsNone(preview['allocation_preview'])
        self.assertFalse(self.project_path.exists())
        self.assertFalse(self.global_path.exists())

    def test_discovery_drives_preview_matrix(self):
        _seed_probes(self.root)
        preview = self._preview({
            'model_tier_overrides': dict(_OVERRIDES),
            'pool_usage_weights': {'pool-multi': 1.0, 'pool-extra': 4.0},
            'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1})
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        allocation = result['allocation']
        self.assertEqual(set(allocation['audit_assignments']),
                         {'REVIEW-1', 'REVIEW-2', 'SUP-1'})
        self.assertEqual({row['model_id'] for row in allocation['exec_assignments'].values()},
                         {'exec-one', 'exec-two'})
        self.assertEqual({row['origin_family'] for row in allocation['audit_assignments'].values()},
                         {'family-c', 'family-d', 'family-e'})
        self.assertEqual(allocation['weighted_pool_pressure'],
                         {'pool-multi': 3.0, 'pool-extra': 0.5})
        self.assertFalse((self.root / '.synodx' / 'capability-evidence.json').exists())

    def test_explicit_candidates_file_wins_over_probes(self):
        _seed_probes(self.root)
        path = self.root / 'coordination' / 'candidates.json'
        _write(path, {'candidates': _explicit_candidates()})
        preview = self._preview({'pool_usage_weights': {'pool-pick': 2.0}},
                                candidates_path=path)
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        allocation = result['allocation']
        pools = {row['backend_pool_id'] for row in allocation['exec_assignments'].values()}
        pools |= {row['backend_pool_id'] for row in allocation['audit_assignments'].values()}
        self.assertEqual(pools, {'pool-pick'})

    def test_evidence_verified_reflects_real_ledger(self):
        _seed_probes(self.root)
        config = {'model_tier_overrides': dict(_OVERRIDES)}
        before = build_preview_candidates(self.root, config, now_ts=1000)
        self.assertTrue(before)
        self.assertTrue(all(row['preview_only'] for row in before))
        self.assertFalse(any(row['evidence_verified'] for row in before))
        self.assertFalse((self.root / '.synodx' / 'capability-evidence.json').exists())
        record_evidence(self.root, pool='pool-multi', model='exec-one',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=3600)
        after = build_preview_candidates(self.root, config, now_ts=1000)
        verified = {(row['backend_pool_id'], row['model_id'])
                    for row in after if row['evidence_verified']}
        self.assertEqual(verified, {('pool-multi', 'exec-one')})

    def test_invalid_patch_fails_before_scan(self):
        with mock.patch('synodx.interfaces.dashboard.dashboard_control_center_routes.'
                        'run_control_center_scan') as scan:
            for patch in ({}, ['not-a-mapping']):
                with self.assertRaises(LayeredConfigError):
                    self._preview(patch)
            scan.assert_not_called()

    def test_global_preview_keeps_project_quorum_in_allocation(self):
        _write(self.project_path, {'quorum_min_reviewers': 4,
                                   'quorum_min_supervisors': 1})
        _seed_families(self.root, {f'audit-{i}': f'family-a{i}' for i in range(1, 6)},
                       {'exec-1': 'family-x', 'exec-2': 'family-y'})
        overrides = {**{f'audit-{i}': 'tier_s1' for i in range(1, 6)},
                     'exec-1': 'tier_e1', 'exec-2': 'tier_e1'}
        preview = self._preview({'model_tier_overrides': overrides},
                                target_scope='global')
        eff = preview['next_effective']
        self.assertEqual(eff['quorum_min_reviewers'], 4)
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        seats = set(result['allocation']['audit_assignments'])
        expected = {f'REVIEW-{i}' for i in range(1, eff['quorum_min_reviewers'] + 1)}
        expected |= {f'SUP-{i}' for i in range(1, eff['quorum_min_supervisors'] + 1)}
        self.assertEqual(seats, expected)

    def test_nested_none_delete_matches_allocation(self):
        overrides = {**{f'audit-{i}': 'tier_s1' for i in range(1, 5)},
                     'exec-1': 'tier_e1', 'exec-2': 'tier_e1'}
        _write(self.project_path, {'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1,
                                   'model_tier_overrides': overrides})
        _seed_families(self.root, {f'audit-{i}': f'family-a{i}' for i in range(1, 5)},
                       {'exec-1': 'family-x', 'exec-2': 'family-y'})
        preview = self._preview({'model_tier_overrides': {'audit-1': None}})
        eff = preview['next_effective']
        self.assertNotIn('audit-1', eff['model_tier_overrides'])
        result = preview['allocation_preview']
        self.assertTrue(result['ok'], result)
        rows = result['allocation']
        used = {row['model_id'] for row in rows['exec_assignments'].values()}
        used |= {row['model_id'] for row in rows['audit_assignments'].values()}
        self.assertEqual(used, set(eff['model_tier_overrides']))


if __name__ == '__main__':
    unittest.main()
