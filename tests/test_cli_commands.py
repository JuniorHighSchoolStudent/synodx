"""Exercise product command parsing and execution."""

import argparse
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.storage.analytics.dispatch_analytics import resolve_telemetry_project_id


class ProductCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest='command', required=True))
        self.parser = parser

    def write_json(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding='utf-8')
        return str(path)

    def run_command(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(self.parser.parse_args(argv))
        return code, output.getvalue()

    def candidate(self, index, audit=False):
        families = ('family-a', 'family-b', 'family-c', 'family-d',
                    'family-e', 'family-f')
        pools = ('alpha-pool', 'beta-pool', 'gamma-pool', 'delta-pool',
                 'epsilon-pool', 'zeta-pool')
        return {
            'profile_id': f'profile-{index}', 'runtime_id': f'run-{index}',
            'model_id': f'model-{index}', 'origin_family': families[index],
            'backend_pool_id': pools[index], 'available': True,
            'quota_exhausted': False, 'handshake_passed': True,
            'expires_at': 2000, 'credit_multiplier': 0.5,
            'tier': 'tier_s1' if audit else 'tier_e1',
            'permission_set_id': ('readonly_zero_shell_zero_write' if audit
                                  else 'verified_isolated_worktree_write'),
            'evidence_tier': ('verified_readonly_invocation' if audit
                              else 'verified_isolated_write'),
        }

    def test_allocate_success_and_hold(self):
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 6)]
        path = self.write_json('candidates.json', {'candidates': candidates})
        code, text = self.run_command('allocate', '--candidates', path, '--exec-roles', 'EXEC-E1',
                                      '--now-ts', '1000', '--project-root', str(self.root))
        self.assertEqual(code, 0)
        result = json.loads(text)
        self.assertEqual(result['status'], 'allocated')
        self.assertEqual(result['allocation']['distinct_family_count'], 4)
        self.assertEqual(sorted(result['allocation']['audit_assignments']),
                         ['REVIEW-1', 'REVIEW-2', 'SUP-1'])
        self.assertEqual(result['quorum']['origin'], 'config')
        code, text = self.run_command('allocate', '--candidates', path, '--now-ts', '1000',
                                      '--project-root', str(self.root))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)['status'], 'hold')

    def test_allocate_wall_clock_default_expires_stale_candidates(self):
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 6)]
        path = self.write_json('candidates.json', {'candidates': candidates})
        code, text = self.run_command('allocate', '--candidates', path, '--exec-roles', 'EXEC-E1',
                                      '--project-root', str(self.root))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)['status'], 'hold')

    def test_discover_quarantine_and_output(self):
        spec = {'adapter_specs': [{'adapter_id': 'a', 'runtime_id': 'run-a',
                                   'explicit_path': str(self.root / 'missing')}],
                'lineage_policy': {}, 'tier_policy': {}, 'probe_outcomes': {}}
        path = self.write_json('spec.json', spec)
        output = self.root / 'discovery.json'
        code, text = self.run_command('discover', '--spec', path, '--now-ts', '1000',
                                      '--output', str(output))
        self.assertEqual(code, 1)
        self.assertEqual(text, '')
        result = json.loads(output.read_text(encoding='utf-8'))
        self.assertFalse(result['readiness']['ready'])
        self.assertEqual(result['snapshot']['recorded_at'], 1000)
        self.assertEqual(result['snapshot']['quarantined_profiles'][0]['exclusion_code'],
                         'runtime_not_installed')

    def test_discover_lookup_probe(self):
        spec = {'adapter_specs': [{'adapter_id': 'a', 'runtime_id': 'run-a',
                                   'explicit_path': sys.executable}],
                'lineage_policy': {}, 'tier_policy': {},
                'probe_outcomes': {'a': {'auth_ok': False, 'executable_sha256': 'a' * 64}}}
        path = self.write_json('spec.json', spec)
        code, text = self.run_command('discover', '--spec', path, '--now-ts', '1000')
        self.assertEqual(code, 1)
        snapshot = json.loads(text)['snapshot']
        self.assertEqual(snapshot['discovered_executables']['run-a'], 'a' * 64)
        self.assertEqual(snapshot['quarantined_profiles'][0]['exclusion_code'], 'unauthenticated')

    def test_discover_missing_ready_fails_closed(self):
        spec = {'adapter_specs': [], 'lineage_policy': {}, 'tier_policy': {},
                'probe_outcomes': {}}
        path = self.write_json('spec.json', spec)
        with patch('synodx.interfaces.cli.cli_commands.inspect_environment_readiness',
                   return_value={'can_proceed': True}):
            code, text = self.run_command('discover', '--spec', path, '--now-ts', '1000')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)['readiness'], {'can_proceed': True})

    def test_discover_selection_keeps_facts_separate(self):
        profiles = [dict(self.candidate(0), model_source='official'),
                    dict(self.candidate(1, True), model_source='custom')]
        snapshot = {'dispatchable_profiles': profiles, 'quarantined_profiles': []}
        spec = {'adapter_specs': [], 'lineage_policy': {}, 'tier_policy': {},
                'probe_outcomes': {}}
        path = self.write_json('spec.json', spec)
        for sources in (['official'], ['official', 'custom']):
            with self.subTest(sources=sources):
                policy = self.write_json('policy.json', {'allowed_model_sources': sources})
                with patch('synodx.interfaces.cli.cli_commands.discover_user_environment',
                           return_value=snapshot), patch(
                               'synodx.interfaces.cli.cli_commands.inspect_environment_readiness',
                               return_value={'ready': True}) as inspect:
                    code, text = self.run_command('discover', '--spec', path, '--now-ts', '1000',
                                                  '--selection-policy', policy)
                result = json.loads(text)
                self.assertEqual(code, 0)
                self.assertEqual(result['snapshot']['dispatchable_profiles'], profiles)
                selected = result['selection']['selected_profiles']
                self.assertEqual([p['model_source'] for p in selected], sources)
                deselected = result['selection']['deselected_profiles']
                self.assertEqual([p['model_source'] for p in deselected],
                                 [] if 'custom' in sources else ['custom'])
                self.assertEqual(inspect.call_args.args[0]['dispatchable_profiles'], selected)

    def test_allocate_selection_enforces_audit_floor(self):
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 6)]
        for candidate in candidates[1:]:
            candidate['tier'] = 'tier_s'
        path = self.write_json('candidates.json', candidates)
        policy = self.write_json('policy.json', {'audit_role_min_tiers': {'SUP': 'tier_s1'}})
        argv = ('allocate', '--candidates', path, '--exec-roles', 'EXEC-E1',
                '--now-ts', '1000', '--selection-policy', policy,
                '--project-root', str(self.root))
        code, text = self.run_command(*argv)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)['status'], 'hold')
        for candidate in candidates[1:]:
            candidate['tier'] = 'tier_s1'
        self.write_json('candidates.json', candidates)
        code, text = self.run_command(*argv)
        result = json.loads(text)
        self.assertEqual(code, 0)
        self.assertEqual(result['status'], 'allocated')
        self.assertEqual(result['deselected_profiles'], [])
        self.assertEqual(len(result['selection_policy_digest']), 64)
        self.write_json('policy.json', {'audit_role_min_tiers': {'SUP': 'tier_s2'}})
        code, text = self.run_command(*argv)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)['status'], 'invalid_selection_policy')
        self.assertEqual(json.loads(text)['code'], 'auditor_capability_floor_violation')

    def test_allocate_reads_weights_and_floors_from_effective_config(self):
        (self.root / 'coordination').mkdir(exist_ok=True)
        (self.root / 'coordination' / 'project-config.json').write_text(
            json.dumps({'schema': 'project-coop-config/1', 'project_id': 'sample',
                        'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1,
                        'pool_usage_weights': {'alpha-pool': 1.0}}),
            encoding='utf-8')
        candidates = [self.candidate(0)] + [self.candidate(i, True) for i in range(1, 4)]
        path = self.write_json('candidates.json', {'candidates': candidates})
        code, text = self.run_command('allocate', '--candidates', path,
                                      '--exec-roles', 'EXEC-E1', '--now-ts', '1000',
                                      '--project-root', str(self.root))
        result = json.loads(text)
        self.assertEqual(code, 0)
        self.assertEqual(result['status'], 'allocated')
        self.assertEqual(sorted(result['allocation']['audit_assignments']),
                         ['REVIEW-1', 'REVIEW-2', 'SUP-1'])
        self.assertEqual(result['quorum']['origin'], 'config')
        self.assertEqual(result['quorum']['config_source']
                         ['quorum_min_reviewers']['layer'], 'project')

    def test_allocate_applies_layered_pool_controls_without_selection_policy(self):
        (self.root / 'coordination').mkdir(exist_ok=True)
        config_path = self.root / 'coordination' / 'project-config.json'
        candidate = dict(self.candidate(0), profile_id='alpha-pool:model-0')
        candidates = self.write_json('candidates.json', [candidate])
        cases = (
            ('denied', {'denied_models': ['model-0']}, {}, 1),
            ('allowlist', {'allowed_models': ['model-other']}, {}, 1),
            ('auto disabled', {'default_auto_call': False}, {}, 1),
            ('explicit binding', {'default_auto_call': False},
             {'EXEC-E1': 'profile:alpha-pool:model-0'}, 0),
        )
        for name, control, bindings, expected_code in cases:
            with self.subTest(name=name):
                config = {'schema': 'project-coop-config/1', 'project_id': 'sample',
                          'pool_model_controls': {'alpha-pool': control},
                          'role_model_bindings': bindings}
                config_path.write_text(json.dumps(config), encoding='utf-8')
                code, text = self.run_command(
                    'allocate', '--candidates', candidates, '--exec-roles', 'EXEC-E1',
                    '--audit-roles', '', '--now-ts', '1000', '--project-root', str(self.root))
                result = json.loads(text)
                self.assertEqual(code, expected_code, result)
                self.assertEqual(result['status'], 'allocated' if expected_code == 0 else 'hold')
                if expected_code == 0:
                    assignment = result['allocation']['exec_assignments']['EXEC-E1']
                    self.assertEqual(assignment['model_id'], 'model-0')

    def test_allocate_weighted_prior_usage(self):
        first = self.candidate(0)
        second = dict(first, profile_id='profile-4', runtime_id='run-4',
                      model_id='model-4', origin_family='family-e',
                      backend_pool_id='epsilon-pool')
        candidates = self.write_json('candidates.json', [first, second])
        weights = self.write_json('weights.json', {'alpha-pool': 3.0, 'epsilon-pool': 1.0})
        for count, expected in ((2, 'alpha-pool'), (3, 'epsilon-pool')):
            with self.subTest(count=count):
                prior = self.write_json('prior.json', {'alpha-pool': count})
                code, text = self.run_command(
                    'allocate', '--candidates', candidates, '--exec-roles', 'EXEC-E1',
                    '--audit-roles', '', '--now-ts', '1000', '--pool-weights', weights,
                    '--prior-pool-usage', prior, '--project-root', str(self.root))
                self.assertEqual(code, 0)
                assignment = json.loads(text)['allocation']['exec_assignments']['EXEC-E1']
                self.assertEqual(assignment['backend_pool_id'], expected)

    def test_invalid_pool_weight(self):
        candidates = self.write_json('candidates.json', [self.candidate(0)])
        weights = self.write_json('weights.json', {'alpha-pool': -1})
        code, text = self.run_command('allocate', '--candidates', candidates,
                                      '--pool-weights', weights, '--now-ts', '1000',
                                      '--project-root', str(self.root))
        self.assertEqual(code, 1)
        result = json.loads(text)
        self.assertEqual(result['status'], 'invalid_selection_policy')
        self.assertEqual(result['code'], 'pool_usage_weights_invalid')

    def test_project_status_formats_and_files(self):
        payload = {'project_id': 'sample', 'recorded_at': '2026-01-01',
                   'capabilities': [], 'roadmap_items': [], 'doc_refs': {}}
        path = self.write_json('input.json', payload)
        projection = {'schema': 'example', 'project_id': 'sample'}
        markdown = '# sample\n\n```mermaid\nflowchart LR\n```\n'
        output_json = self.root / 'status.json'
        output_md = self.root / 'status.md'
        both_view = object()
        with patch('synodx.interfaces.cli.cli_commands.get_effective_audit_quorum',
                   return_value=both_view) as quorum:
            with patch('synodx.interfaces.cli.cli_commands.project_collaboration_and_roadmap_status',
                       return_value=projection) as project:
                with patch('synodx.interfaces.cli.cli_commands.render_markdown_status_projection',
                           return_value=markdown) as render:
                    code, text = self.run_command(
                        'project-status', '--input', path, '--format', 'both',
                        '--output-json', str(output_json), '--output-md', str(output_md),
                        '--project-root', str(self.root))
        self.assertEqual(code, 0)
        self.assertIn('```mermaid', text)
        self.assertEqual(json.loads(output_json.read_text(encoding='utf-8')), projection)
        self.assertEqual(output_md.read_text(encoding='utf-8'), markdown)
        quorum.assert_called_once_with(self.root.resolve())
        project.assert_called_once_with(**payload, config_view=both_view)
        self.assertIs(project.call_args.kwargs.get('config_view'), both_view)
        render.assert_called_once_with(projection)
        json_view = object()
        with patch('synodx.interfaces.cli.cli_commands.get_effective_audit_quorum',
                   return_value=json_view) as quorum:
            with patch('synodx.interfaces.cli.cli_commands.project_collaboration_and_roadmap_status',
                       return_value=projection) as project:
                with patch('synodx.interfaces.cli.cli_commands.render_markdown_status_projection',
                           return_value=markdown):
                    _, text = self.run_command(
                        'project-status', '--input', path, '--format', 'json',
                        '--project-root', str(self.root))
        self.assertEqual(json.loads(text), projection)
        quorum.assert_called_once_with(self.root.resolve())
        project.assert_called_once_with(**payload, config_view=json_view)
        self.assertIs(project.call_args.kwargs.get('config_view'), json_view)

    def test_watched_success(self):
        snippet = "import sys; sys.stdout.buffer.write(b'42\\n')"
        code, text = self.run_command('watched-exec', '--', sys.executable, '-c', snippet)
        result = json.loads(text)
        self.assertEqual(code, 0)
        self.assertEqual(result['stdout'], '42\n')
        self.assertEqual(result['stdout_sha256'], hashlib.sha256(b'42\n').hexdigest())

    def test_watched_idle_timeout(self):
        code, text = self.run_command('watched-exec', '--idle-timeout', '0.2',
                                      '--wall-timeout', '5', '--', sys.executable,
                                      '-c', 'import time; time.sleep(10)')
        result = json.loads(text)
        self.assertEqual(code, 1)
        self.assertEqual(result['status'], 'idle_stalled')
        self.assertTrue(result['killed_tree'])

    def test_watched_explicit_cwd(self):
        code, text = self.run_command('watched-exec', '--cwd', str(self.root), '--',
                                      sys.executable, '-c', 'import os; print(os.getcwd())')
        self.assertEqual(code, 0)
        self.assertEqual(Path(json.loads(text)['stdout'].strip()).resolve(), self.root.resolve())

    def test_watched_requires_command(self):
        with self.assertRaisesRegex(ValueError, 'watched-exec requires a command'):
            self.run_command('watched-exec', '--')

    def test_watched_exec_telemetry_is_isolated_in_coop_repo(self):
        repo = self.root / 'coop-repo'
        (repo / '.git' / 'synodx').mkdir(parents=True)
        expected_pid = resolve_telemetry_project_id(repo)
        before = int(time.time())
        cases = (
            ('watched-exec', '--cwd', str(repo), '--',
             sys.executable, '-c', 'pass'),
            ('watched-exec', '--backend-pool', 'model-pool-name', '--cwd', str(repo),
             '--', sys.executable, '-c', 'raise SystemExit(3)'),
            ('watched-exec', '--idle-timeout', '0.2', '--wall-timeout', '3',
             '--cwd', str(repo), '--', sys.executable, '-c',
             'import time; time.sleep(5)'),
        )
        for argv in cases:
            self.run_command(*argv)
        after = int(time.time())
        path = repo / '.git' / 'synodx' / 'dispatch-telemetry.jsonl'
        records = [
            json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertEqual(record['source_kind'], 'watched_exec')
            self.assertEqual(record['pool'], 'local-exec')
            self.assertEqual(record['model'], 'watched-exec')
            self.assertEqual(record['role'], 'WATCHED-EXEC')
            self.assertIs(record['task_terminal'], True)
            self.assertEqual(record['project_id'], expected_pid)
            self.assertLessEqual(before, record['ts'])
            self.assertLessEqual(record['ts'], after)
            self.assertGreaterEqual(record['duration_ms'], 0)
        self.assertEqual(sum(1 for r in records if r['ok'] is True), 1)
        self.assertEqual(sum(1 for r in records if r['timed_out'] is True), 1)

    def test_watched_exec_no_telemetry_outside_coop_repo(self):
        with patch('synodx.interfaces.cli.cli_commands.git_root', return_value=None), patch(
                'synodx.interfaces.cli.cli_commands.Path.cwd', return_value=self.root), patch(
                'synodx.interfaces.cli.cli_commands._maybe_record_watched_telemetry') as record:
            code, _ = self.run_command(
                'watched-exec', '--', sys.executable, '-c', 'pass')
        self.assertEqual(code, 0)
        record.assert_not_called()
        plain = self.root / 'plain'
        plain.mkdir()
        with patch('synodx.interfaces.cli.cli_commands.git_root', return_value=None), patch(
                'synodx.interfaces.cli.cli_commands._maybe_record_watched_telemetry') as record:
            code, _ = self.run_command(
                'watched-exec', '--cwd', str(plain), '--',
                sys.executable, '-c', 'pass')
        self.assertEqual(code, 0)
        record.assert_not_called()
        self.assertFalse(
            (plain / '.synodx' / 'dispatch-telemetry.jsonl').exists())
        self.assertFalse(
            (plain / '.git' / 'synodx' / 'dispatch-telemetry.jsonl').exists())


if __name__ == '__main__':
    unittest.main()
