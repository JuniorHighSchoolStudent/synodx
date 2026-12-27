"""Quorum-driven audit seats: config resolution, allocate CLI, dispatch receipt."""

import argparse
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.policy.quorum.dispatch_quorum import resolve_audit_seats


def _view(effective, provenance=None, global_sha='g' * 64, project_sha='p' * 64):
    return {'effective': effective,
            'provenance': provenance if provenance is not None else
            {'quorum_min_reviewers': 'project', 'quorum_min_supervisors': 'project'},
            'global_sha256': global_sha, 'project_sha256': project_sha}


class ResolveAuditSeatsTests(unittest.TestCase):
    def test_explicit_roles_win(self):
        roles, block = resolve_audit_seats(
            _view({'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2}),
            explicit_roles='REVIEW-A, REVIEW-B')
        self.assertEqual(roles, ('REVIEW-A', 'REVIEW-B'))
        self.assertEqual(block, {'origin': 'explicit',
                                 'roles': ['REVIEW-A', 'REVIEW-B']})
        empty, block = resolve_audit_seats(_view({}), explicit_roles='')
        self.assertEqual(empty, ())
        self.assertEqual(block, {'origin': 'explicit', 'roles': []})

    def test_config_quorum_and_source_layers(self):
        roles, block = resolve_audit_seats(_view(
            {'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1},
            provenance={'quorum_min_reviewers': 'project',
                        'quorum_min_supervisors': 'global'}))
        self.assertEqual(roles, ('REVIEW-1', 'REVIEW-2', 'SUP-1'))
        self.assertEqual(block['origin'], 'config')
        self.assertEqual(block['reviewers'], 2)
        self.assertEqual(block['supervisors'], 1)
        self.assertEqual(block['config_source']['quorum_min_reviewers'],
                         {'layer': 'project', 'sha256': 'p' * 64})
        self.assertEqual(block['config_source']['quorum_min_supervisors'],
                         {'layer': 'global', 'sha256': 'g' * 64})

    def test_default_layer_uses_default_quorum_numbers(self):
        view = _view({'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2},
                     provenance={'quorum_min_reviewers': 'default',
                                 'quorum_min_supervisors': 'default'})
        roles, block = resolve_audit_seats(view)
        self.assertEqual(roles, ('REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2'))
        self.assertEqual(block['origin'], 'config')
        self.assertEqual(block['config_source']['quorum_min_reviewers']['layer'],
                         'default')

    def test_undeclared_quorum_reports_gap(self):
        roles, block = resolve_audit_seats(_view({}))
        self.assertEqual(roles, ())
        self.assertEqual(block['gaps'], ['quorum_undeclared'])
        self.assertEqual(block['origin'], 'config')


class AllocateQuorumCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.parser = argparse.ArgumentParser()
        register_product_subcommands(
            self.parser.add_subparsers(dest='command', required=True))

    def candidate(self, index, audit=False):
        return {
            'profile_id': f'profile-{index}', 'runtime_id': f'run-{index}',
            'model_id': f'model-{index}',
            'origin_family': f'family-{index}', 'backend_pool_id': f'pool-{index}',
            'available': True, 'quota_exhausted': False, 'handshake_passed': True,
            'expires_at': 2000, 'credit_multiplier': 0.5,
            'tier': 'tier_s1' if audit else 'tier_e1',
            'permission_set_id': ('readonly_zero_shell_zero_write' if audit
                                  else 'verified_isolated_worktree_write'),
            'evidence_tier': ('verified_readonly_invocation' if audit
                              else 'verified_isolated_write'),
        }

    def write_config(self, payload):
        (self.root / 'coordination').mkdir(exist_ok=True)
        (self.root / 'coordination' / 'project-config.json').write_text(
            json.dumps({'schema': 'project-coop-config/1', **payload}),
            encoding='utf-8')

    def run_allocate(self, candidates, *extra):
        path = self.root / 'candidates.json'
        path.write_text(json.dumps({'candidates': candidates}), encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(self.parser.parse_args(
                ('allocate', '--candidates', str(path), '--exec-roles', 'EXEC-E1',
                 '--now-ts', '1000', '--project-root', str(self.root), *extra)))
        return code, json.loads(output.getvalue())

    def test_declared_quorum_drives_allocate_seats(self):
        self.write_config({'project_id': 'sample', 'quorum_min_reviewers': 2,
                           'quorum_min_supervisors': 1})
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 4)]
        code, result = self.run_allocate(candidates)
        self.assertEqual(code, 0)
        self.assertEqual(result['status'], 'allocated')
        roles = sorted(result['allocation']['audit_assignments'])
        self.assertEqual(roles, ['REVIEW-1', 'REVIEW-2', 'SUP-1'])
        quorum = result['quorum']
        self.assertEqual(quorum['origin'], 'config')
        self.assertEqual(quorum['roles'], ['REVIEW-1', 'REVIEW-2', 'SUP-1'])
        expected_sha = hashlib.sha256(
            (self.root / 'coordination' / 'project-config.json').read_bytes()
        ).hexdigest()
        self.assertEqual(quorum['config_source']['quorum_min_reviewers'],
                         {'layer': 'project', 'sha256': expected_sha})

    def test_default_layer_quorum_drives_allocate_seats(self):
        self.write_config({'project_id': 'sample'})
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 6)]
        code, result = self.run_allocate(candidates)
        self.assertEqual(code, 0)
        roles = sorted(result['allocation']['audit_assignments'])
        self.assertEqual(roles, ['REVIEW-1', 'REVIEW-2', 'SUP-1'])
        self.assertEqual(result['quorum']['origin'], 'config')
        self.assertEqual(result['quorum']['reviewers'], 2)
        self.assertEqual(result['quorum']['supervisors'], 1)
        self.assertEqual(result['quorum']['config_source']
                         ['quorum_min_reviewers']['layer'], 'default')

    def test_quorum_shortfall_holds_without_reducing_headcount(self):
        self.write_config({'project_id': 'sample', 'quorum_min_reviewers': 3,
                           'quorum_min_supervisors': 2})
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 3)]
        code, result = self.run_allocate(candidates)
        self.assertEqual(code, 1)
        self.assertEqual(result['status'], 'hold')
        self.assertEqual(result['code'], 'insufficient_cross_family_audit_pool')
        self.assertEqual(result['quorum']['roles'],
                         ['REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2'])

    def test_explicit_roles_bypass_quorum(self):
        self.write_config({'project_id': 'sample', 'quorum_min_reviewers': 2,
                           'quorum_min_supervisors': 1})
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 4)]
        code, result = self.run_allocate(candidates, '--audit-roles', 'SUP')
        self.assertEqual(code, 0)
        self.assertEqual(sorted(result['allocation']['audit_assignments']), ['SUP'])
        self.assertEqual(result['quorum'], {'origin': 'explicit', 'roles': ['SUP']})


if __name__ == '__main__':
    unittest.main()
