"""E2E and integration tests for passive liveness renewal and smart reprobe."""

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.evidence import capability_evidence_ledger as ledger
from synodx.interfaces.cli import dispatch_command as dc
from synodx.orchestration.dispatch import dispatch_probe
from synodx.runtime.evidence.capability_evidence_ledger import plan_retests, read_valid_evidence, record_evidence
from synodx.runtime.evidence.capability_evidence_policy import with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_store import load_evidence_records, load_global_evidence_records
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
from synodx.orchestration.dispatch.dispatch_probe import DEFAULT_RETEST_REASONS, REFRESH_STALE_REASONS, retest_reasons
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_NOW = 20000
_WRITE_TIER = 'verified_isolated_write'
_READ_TIER = 'verified_readonly_invocation'
_GOOD_WORK_SCRIPT = (
    'import re, sys\n'
    'prompt = sys.stdin.buffer.read().decode("utf-8")\n'
    'match = re.search(r"PROBE-ARTIFACT:(\\S+)", prompt)\n'
    'if match:\n'
    '    open(match.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
    '    sys.stdout.write("PROBE-OK")\n'
    'else:\n'
    '    sys.stdout.write("done")\n'
)
_GOOD_AUDIT_SCRIPT = (
    'import sys\n'
    'sys.stdin.buffer.read()\n'
    'sys.stdout.write("VERDICT: PASS\\n")\n'
)
_SEMANTIC_FAIL_SCRIPT = (
    'import sys\n'
    'sys.stdin.buffer.read()\n'
    'sys.stdout.write("approval request failed\\n")\n'
)


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _write_quota(root: Path, rows=None) -> str:
    rows = rows or [{'pool': 'pool-exec', 'model': 'model-exec',
                     'quota_exhausted': False, 'credit_multiplier': 0.8}]
    path = root / 'quota.json'
    path.write_text(json.dumps(rows), encoding='utf-8')
    return str(path)


def _setup_work_project(root: Path, *, script_text=_GOOD_WORK_SCRIPT,
                        executor_extra=None, config=None):
    base = root / '.git' / 'synodx'
    script = root / 'fake-executor.py'
    _write_text(script, script_text)
    models = [{'pool': 'pool-exec', 'model_id': 'model-exec',
               'runtime': 'pool-exec', 'origin_family': 'fam-exec',
               'capability_tier': 'tier_e2', 'model_source': 'official'}]
    profile = {'pool': 'pool-exec', 'model_id': 'model-exec',
               'modes': ['ask', 'work'],
               'argv_template': [sys.executable, str(script)],
               'stdin_mode': 'prompt'}
    if executor_extra:
        profile.update(executor_extra)
    _write_json(base / 'discovered-models.json', {'models': models})
    _write_json(base / 'turn-executors.json', {'executors': [profile]})
    project_config = {'schema': 'project-coop-config/1', 'project_id': 'sample',
                      'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2}
    if config:
        project_config.update(config)
    config_path = root / '.git' / 'synodx' / 'project-config.json'
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(root, project_config, config_path=config_path,
                             project_id=str(project_config.get('project_id') or 'sample'))
    return script, profile, config_path


def _setup_audit_project(root: Path, *, script_text=_GOOD_AUDIT_SCRIPT,
                         profile_extra=None, host_shared=True, config=None):
    (root / '.git').mkdir(parents=True, exist_ok=True)
    catalog_dir = root / '.synodx' if host_shared else root / '.git' / 'synodx'
    script = root / 'audit-executor.py'
    _write_text(script, script_text)
    models = [{'pool': 'pool-a', 'model_id': 'model-a', 'runtime': 'pool-a',
               'origin_family': 'fam-a', 'capability_tier': 'tier_s1',
               'model_source': 'official'}]
    profile = {'pool': 'pool-a', 'model_id': 'model-a', 'modes': ['ask'],
               'declared_readonly': True,
               'argv_template': [sys.executable, str(script)],
               'stdin_mode': 'prompt'}
    if profile_extra:
        profile.update(profile_extra)
    _write_json(catalog_dir / 'discovered-models.json', {'models': models})
    executors_path = catalog_dir / 'turn-executors.json'
    _write_json(executors_path, {'executors': [profile]})
    project_config = {'schema': 'project-coop-config/1', 'project_id': 'sample',
                      'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2}
    if config:
        project_config.update(config)
    config_path = root / '.git' / 'synodx' / 'project-config.json'
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(root, project_config, config_path=config_path,
                             project_id=str(project_config.get('project_id') or 'sample'))
    return script, profile, config_path, executors_path


def _setup_escalation_project(root: Path):
    base = root / '.git' / 'synodx'
    script_e3 = root / 'fail-executor.py'
    _write_text(script_e3, 'import sys\nsys.stdin.buffer.read()\n'
                           'sys.stderr.write("boom")\nsys.exit(2)\n')
    script_e2 = root / 'good-executor.py'
    _write_text(script_e2, _GOOD_WORK_SCRIPT)
    models = [
        {'pool': 'pool-e3', 'model_id': 'model-e3', 'runtime': 'pool-e3',
         'origin_family': 'fam-e3', 'capability_tier': 'tier_e2',
         'model_source': 'official'},
        {'pool': 'pool-e2', 'model_id': 'model-e2', 'runtime': 'pool-e2',
         'origin_family': 'fam-e2', 'capability_tier': 'tier_e2',
         'model_source': 'official'},
    ]
    profiles = [
        {'pool': 'pool-e3', 'model_id': 'model-e3', 'modes': ['ask', 'work'],
         'argv_template': [sys.executable, str(script_e3)],
         'stdin_mode': 'prompt'},
        {'pool': 'pool-e2', 'model_id': 'model-e2', 'modes': ['ask', 'work'],
         'argv_template': [sys.executable, str(script_e2)],
         'stdin_mode': 'prompt'},
    ]
    _write_json(base / 'discovered-models.json', {'models': models})
    _write_json(base / 'turn-executors.json', {'executors': profiles})
    project_config = {'schema': 'project-coop-config/1', 'project_id': 'sample',
                      'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2}
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(root, project_config,
                             config_path=base / 'project-config.json', project_id='sample')
    return script_e3, script_e2


def _setup_unified_clock_escalation_project(root: Path) -> str:
    base = root / '.git' / 'synodx'
    script = root / 'probe-ok-real-fail.py'
    _write_text(script, (
        'import re, sys\n'
        'prompt = sys.stdin.buffer.read().decode("utf-8")\n'
        'match = re.search(r"PROBE-ARTIFACT:(\\S+)", prompt)\n'
        'if match:\n'
        '    open(match.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
        '    sys.stdout.write("PROBE-OK")\n'
        'else:\n'
        '    sys.stderr.write("boom")\n'
        '    sys.exit(2)\n'
    ))
    models = [
        {'pool': 'pool-a', 'model_id': 'model-a', 'runtime': 'pool-a',
         'origin_family': 'fam-a', 'capability_tier': 'tier_e2',
         'model_source': 'official'},
        {'pool': 'pool-b', 'model_id': 'model-b', 'runtime': 'pool-b',
         'origin_family': 'fam-b', 'capability_tier': 'tier_e1',
         'model_source': 'official'},
    ]
    profiles = [
        {'pool': 'pool-a', 'model_id': 'model-a', 'modes': ['ask', 'work'],
         'argv_template': [sys.executable, str(script)],
         'stdin_mode': 'prompt'},
        {'pool': 'pool-b', 'model_id': 'model-b', 'modes': ['ask', 'work'],
         'argv_template': [sys.executable, str(script)],
         'stdin_mode': 'prompt'},
    ]
    _write_json(base / 'discovered-models.json', {'models': models})
    _write_json(base / 'turn-executors.json', {'executors': profiles})
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(root, {'schema': 'project-coop-config/1', 'project_id': 'sample',
                                    'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2},
                             config_path=base / 'project-config.json', project_id='sample')
    quota = root / 'quota.json'
    _write_json(quota, [
        {'pool': 'pool-a', 'model': 'model-a', 'quota_exhausted': False,
         'credit_multiplier': 0.8},
        {'pool': 'pool-b', 'model': 'model-b', 'quota_exhausted': False,
         'credit_multiplier': 0.8},
    ])
    return str(quota)


def _step_selection(seat):
    return {'ok': True, 'retests': [],
            'gate_summary': {'deselected': [], 'disabled_pools': []},
            'skipped': {}, 'cost_routing': None,
            'exec_seats': [seat], 'audit_seats': [], 'allocation': {}}


class _EvidenceCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.home = self.root / '_home'
        self.home.mkdir()
        patcher = mock.patch.dict(
            os.environ, {'HOME': str(self.home), 'USERPROFILE': str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.parser = argparse.ArgumentParser()
        register_product_subcommands(
            self.parser.add_subparsers(dest='command', required=True))

    def _fresh_root(self) -> Path:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def run_dispatch(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(
                self.parser.parse_args(('dispatch', *argv)))
        return code, json.loads(output.getvalue())

    def work_argv(self, root, now_ts, *extra):
        task = root / 'task.md'
        task.write_text('do work', encoding='utf-8')
        return ('--task-file', str(task), '--exec-roles', 'EXEC-E2',
                '--project-root', str(root), '--now-ts', str(int(now_ts)),
                '--audit-roles', '', '--quota-evidence', _write_quota(root),
                *extra)

    def audit_argv(self, root, *, now_ts, config_path, executors_path, extra=()):
        task = root / 'task.md'
        task.write_text('review', encoding='utf-8')
        return ('--task-file', str(task), '--project-root', str(root),
                '--policy', str(config_path), '--executors', str(executors_path),
                '--audit-exec-seat', 'REVIEW-1', '--audit-seat-pool', 'pool-a',
                '--audit-seat-model', 'model-a',
                '--raw-output', str(root / 'evidence' / 'raw.txt'),
                '--wp-audit-receipt', str(root / 'evidence' / 'wp.json'),
                '--wp-id', 'WP-1', '--slice-id', 'slice-1',
                '--code-anchor', 'a' * 40,
                '--receipt', str(root / 'evidence' / 'dispatch.json'),
                '--now-ts', str(int(now_ts)), *extra)


class EvidenceRenewalIntegrationTests(_EvidenceCase):
    def test_work_dispatch_renews_write_evidence_with_default_7d_ttl(self):
        _script, profile, _config = _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=60)
        code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 0, receipt)
        renewal = receipt['evidence_renewal']
        self.assertTrue(renewal['renewed'])
        self.assertEqual(renewal['reason'], 'real_invocation_ok')
        self.assertEqual(renewal['ttl_seconds'], 604800)
        self.assertEqual(renewal['ttl_source'], 'dispatch_default')
        self.assertEqual(receipt['evidence_ttl'], {
            'cli_arg_seconds': None, 'config_ttl_seconds': None,
            'effective_ttl_seconds': 604800, 'source': 'dispatch_default'})
        row = load_evidence_records(self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['recorded_at'], _NOW)
        self.assertEqual(row['expires_at'], _NOW + 604800)
        self.assertEqual(row['evidence_origin'], 'real_invocation')
        self.assertEqual(row['last_invoked_at'], _NOW)
        self.assertEqual(row['executor_fingerprint'],
                         compute_executor_fingerprint(profile))
        later = _NOW + 3 * 86400
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, later))
        self.assertEqual(code2, 0, receipt2)
        self.assertEqual(receipt2['retests'], [])

    def test_audit_dispatch_renews_readonly_evidence_local_and_host_shared(self):
        _script, profile, config_path, executors_path = _setup_audit_project(
            self.root, host_shared=True)
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=60)
        code, receipt = self.run_dispatch(*self.audit_argv(
            self.root, now_ts=_NOW, config_path=config_path,
            executors_path=executors_path))
        self.assertEqual(code, 0, receipt)
        renewal = receipt['evidence_renewal']
        self.assertTrue(renewal['renewed'])
        self.assertEqual(renewal['ttl_seconds'], 604800)
        self.assertEqual(renewal['ttl_source'], 'dispatch_default')
        self.assertEqual(receipt['evidence_ttl']['source'], 'dispatch_default')
        fingerprint = compute_executor_fingerprint(profile)
        local = load_evidence_records(self.root)['pool-a']['model-a'][_READ_TIER]
        host = load_global_evidence_records(self.home)['pool-a']['model-a'][_READ_TIER]
        for row in (local, host):
            self.assertEqual(row['recorded_at'], _NOW)
            self.assertEqual(row['expires_at'], _NOW + 604800)
            self.assertEqual(row['evidence_origin'], 'real_invocation')
            self.assertEqual(row['last_invoked_at'], _NOW)
            self.assertEqual(row['executor_fingerprint'], fingerprint)

    def test_concurrent_stale_barrier_blocks_renewal(self):
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=100, ttl_seconds=600)
        ledger.mark_stale(self.root, pool='pool-exec', model='model-exec',
                          reason='concurrent', now_ts=120)
        dispatch_policy, _meta = with_dispatch_evidence_defaults(None)
        renewal, invalidation = dc._post_invocation_evidence(
            self.root, pool='pool-exec', model='model-exec',
            tier=_WRITE_TIER,
            outcome={'ok': True, 'exit_code': 0, 'error_code': None},
            semantic_state='ok', verdict_ok=True, policy=None,
            dispatch_policy=dispatch_policy, ttl_seconds=604800,
            ttl_source='dispatch_default', invoked_at=110, completed_at=130,
            executor_fingerprint='fp')
        self.assertFalse(renewal['renewed'])
        self.assertEqual(renewal['reason'], 'guarded_by_newer_stale')
        self.assertIsNone(invalidation)
        self.assertEqual(read_valid_evidence(self.root, now_ts=131), {})

    def test_renewal_never_shortens_longer_existing_lease(self):
        _setup_work_project(self.root)
        long_ttl = 14 * 86400
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 30,
                        ttl_seconds=long_ttl)
        original_expiry = _NOW - 30 + long_ttl
        code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt['evidence_renewal']['renewed'])
        row = load_evidence_records(self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['expires_at'], original_expiry)
        self.assertGreater(original_expiry, _NOW + 604800)

    def test_default_ttl_precedence_cli_over_config_over_dispatch_default(self):
        cases = (
            (None, None,
             {'cli_arg_seconds': None, 'config_ttl_seconds': None,
              'effective_ttl_seconds': 604800, 'source': 'dispatch_default'},
             604800, 'dispatch_default'),
            ({'ttl_seconds': 1234}, None,
             {'cli_arg_seconds': None, 'config_ttl_seconds': 1234,
              'effective_ttl_seconds': 1234, 'source': 'config'},
             1234, 'config'),
            ({'ttl_seconds': {_WRITE_TIER: 4321}}, None,
             {'cli_arg_seconds': None,
              'config_ttl_seconds': {_WRITE_TIER: 4321},
              'effective_ttl_seconds': {_WRITE_TIER: 4321, _READ_TIER: 604800},
              'source': 'config_with_default_fallback'},
             4321, 'config'),
            ({'ttl_seconds': 1234}, 999,
             {'cli_arg_seconds': 999, 'config_ttl_seconds': 1234,
              'effective_ttl_seconds': 999, 'source': 'cli_arg'},
             999, 'cli_arg'),
            ({'ttl_seconds': {_WRITE_TIER: 4321, _READ_TIER: 8765}}, None,
             {'cli_arg_seconds': None,
              'config_ttl_seconds': {_WRITE_TIER: 4321, _READ_TIER: 8765},
              'effective_ttl_seconds': {_WRITE_TIER: 4321, _READ_TIER: 8765},
              'source': 'config'},
             4321, 'config'),
        )
        for policy_raw, cli_ttl, expected_ttl, renewal_ttl, renewal_source in cases:
            with self.subTest(policy=policy_raw, cli=cli_ttl):
                root = self._fresh_root()
                config = ({'capability_evidence_policy': policy_raw}
                          if policy_raw else None)
                _setup_work_project(root, config=config)
                record_evidence(root, pool='pool-exec', model='model-exec',
                                evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                                ttl_seconds=60)
                extra = (() if cli_ttl is None
                         else ('--evidence-ttl-seconds', str(cli_ttl)))
                code, receipt = self.run_dispatch(
                    *self.work_argv(root, _NOW, *extra))
                self.assertEqual(code, 0, receipt)
                self.assertEqual(receipt['evidence_ttl'], expected_ttl)
                renewal = receipt['evidence_renewal']
                self.assertTrue(renewal['renewed'])
                self.assertEqual(renewal['ttl_seconds'], renewal_ttl)
                self.assertEqual(renewal['ttl_source'], renewal_source)


class MismatchAndFailureTests(_EvidenceCase):
    def test_work_observed_model_mismatch_marks_stale_and_forces_reprobe(self):
        _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        mismatch = {
            'ok': True, 'cancelled': False, 'exit_code': 0, 'error_code': None,
            'reply_text': 'done', 'stdout': 'done', 'stderr': '',
            'stderr_excerpt': '', 'duration_ms': 1,
            'observed_model_id': 'other-model'}
        with mock.patch.object(dc, 'run_declarative_executor',
                               return_value=mismatch):
            code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        self.assertNotIn('auto_gc', receipt)
        self.assertEqual(receipt['evidence_renewal'], {
            'renewed': False, 'reason': 'observed_model_mismatch',
            'expected_model': 'model-exec', 'observed_model_id': 'other-model'})
        invalidation = receipt['evidence_invalidation']
        self.assertTrue(invalidation['invalidated'])
        self.assertEqual(invalidation['reason'],
                         'observed_model_mismatch:other-model')
        self.assertEqual(invalidation['marked_at'], _NOW)
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, _NOW + 1))
        self.assertEqual(code2, 0, receipt2)
        rows = [row for row in receipt2['retests']
                if row['evidence_tier'] == _WRITE_TIER]
        self.assertTrue(rows)
        self.assertEqual(rows[0]['reason'], 'stale')
        self.assertTrue(rows[0]['probed'])
        self.assertTrue(rows[0]['probe']['ok'])

    def test_audit_observed_model_mismatch_refuses_renewal_and_invalidates(self):
        _script, _profile, config_path, executors_path = _setup_audit_project(
            self.root, host_shared=True)
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        mismatch = {
            'ok': True, 'cancelled': False, 'exit_code': 0, 'error_code': None,
            'reply_text': 'VERDICT: PASS\n', 'stdout': 'VERDICT: PASS\n',
            'stderr': '', 'stderr_excerpt': '', 'duration_ms': 1,
            'observed_model_id': 'other-model'}
        original_mark = dc.mark_stale
        with mock.patch.object(dc, 'mark_stale', wraps=original_mark) as mark, \
                mock.patch.object(dc, 'run_declarative_executor',
                                  return_value=mismatch):
            code, receipt = self.run_dispatch(*self.audit_argv(
                self.root, now_ts=_NOW, config_path=config_path,
                executors_path=executors_path))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'observed_model_mismatch')
        self.assertEqual(receipt['execution']['semantic_state'],
                         'observed_model_mismatch')
        self.assertEqual(mark.call_count, 1)
        self.assertFalse((self.root / 'evidence' / 'wp.json').exists())
        self.assertFalse(receipt['evidence_renewal']['renewed'])
        self.assertEqual(receipt['evidence_renewal']['reason'],
                         'observed_model_mismatch')
        self.assertEqual(receipt['evidence_invalidation']['reason'],
                         'observed_model_mismatch:other-model')
        self.assertTrue(receipt['evidence_invalidation']['invalidated'])
        self.assertEqual(receipt['evidence_ttl']['effective_ttl_seconds'], 604800)
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})
        local = load_evidence_records(self.root)['pool-a']['model-a'][_READ_TIER]
        host = load_global_evidence_records(self.home)['pool-a']['model-a'][_READ_TIER]
        self.assertEqual(local['status'], 'stale')
        self.assertEqual(host['status'], 'stale')
        code2, receipt2 = self.run_dispatch(*self.audit_argv(
            self.root, now_ts=_NOW + 1, config_path=config_path,
            executors_path=executors_path))
        self.assertEqual(code2, 2)
        self.assertEqual(receipt2['code'], 'audit_readonly_evidence_missing')

    def test_compound_failure_single_stale_write_records_both_reasons(self):
        _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        original_ledger_mark = ledger.mark_stale
        original_dc_mark = dc.mark_stale

        def fake_run(runnable, prompt, root, *, evidence_policy=None,
                     evidence_now_ts=None, **_kwargs):
            base = {
                'ok': False, 'cancelled': False, 'exit_code': 2,
                'error_code': 'exit_2', 'reply_text': '', 'stdout': '',
                'stderr': 'boom', 'stderr_excerpt': 'boom', 'duration_ms': 1,
                'observed_model_id': 'other-model'}
            inv = ledger.invalidate_from_outcome(
                root, pool=runnable.get('pool'),
                model=runnable.get('resolved_model') or runnable.get('model_id'),
                outcome=base, policy=evidence_policy,
                now_ts=evidence_now_ts or _NOW)
            outcome = dict(base)
            if inv:
                entry = {
                    'invalidated': bool(inv.get('invalidated', True)),
                    'attempted': bool(inv.get('attempted', True)),
                    'reason': inv.get('reason'),
                    'marked_at': inv.get('marked_at')}
                if inv.get('error'):
                    entry['error'] = inv['error']
                outcome['evidence_invalidation'] = entry
            return outcome

        with mock.patch.object(ledger, 'mark_stale',
                               wraps=original_ledger_mark) as ledger_mark, \
                mock.patch.object(dc, 'mark_stale',
                                  wraps=original_dc_mark) as dc_mark, \
                mock.patch.object(dc, 'run_declarative_executor',
                                  side_effect=fake_run):
            code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(ledger_mark.call_count + dc_mark.call_count, 1)
        invalidation = receipt['evidence_invalidation']
        self.assertTrue(invalidation['invalidated'])
        self.assertEqual(invalidation['reason'], 'failure:exit_2')
        self.assertEqual(invalidation['observed_model_mismatch'], 'other-model')
        self.assertEqual(receipt['evidence_renewal']['reason'],
                         'observed_model_mismatch')

    def test_cancelled_by_user_never_calls_mark_stale(self):
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        policy = {'failure_invalidation': {
            'error_codes': ['cancelled_by_user', 'executor_timeout'],
            'stderr_patterns': ['unauthorized'], 'case_insensitive': True,
            'invalidate_on_nonzero_exit': True,
            'invalidate_on_semantic_error': True}}
        dispatch_policy, _meta = with_dispatch_evidence_defaults(policy)
        outcome = {'ok': False, 'cancelled': True,
                   'error_code': 'cancelled_by_user', 'exit_code': 130,
                   'stderr': 'unauthorized',
                   'observed_model_id': 'other-model'}
        with mock.patch.object(dc, 'mark_stale') as dc_mark, \
                mock.patch.object(ledger, 'mark_stale') as ledger_mark:
            renewal, invalidation = dc._post_invocation_evidence(
                self.root, pool='pool-exec', model='model-exec',
                tier=_WRITE_TIER, outcome=outcome,
                semantic_state='failed', verdict_ok=False, policy=policy,
                dispatch_policy=dispatch_policy, ttl_seconds=604800,
                ttl_source='dispatch_default', invoked_at=_NOW,
                completed_at=_NOW + 1, executor_fingerprint='fp')
        self.assertEqual(renewal, {'renewed': False,
                                   'reason': 'cancelled_by_user'})
        self.assertIsNone(invalidation)
        dc_mark.assert_not_called()
        ledger_mark.assert_not_called()
        self.assertIn(('pool-exec', 'model-exec', _WRITE_TIER),
                      read_valid_evidence(self.root, now_ts=_NOW + 2))

    def test_default_failure_invalidation_nonzero_exit_then_reprobe(self):
        script, _profile, _config = _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        _write_text(script, 'import sys\nsys.stdin.buffer.read()\n'
                            'sys.stderr.write("boom")\nsys.exit(2)\n')
        code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        invalidation = receipt['evidence_invalidation']
        self.assertEqual(invalidation['reason'], 'failure:exit_2')
        self.assertEqual(invalidation['marked_at'], _NOW)
        self.assertEqual(receipt['evidence_renewal']['reason'],
                         'invocation_failed')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})
        _write_text(script, _GOOD_WORK_SCRIPT)
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, _NOW + 1))
        self.assertEqual(code2, 0, receipt2)
        rows = [row for row in receipt2['retests']
                if row['evidence_tier'] == _WRITE_TIER]
        self.assertTrue(rows)
        self.assertEqual(rows[0]['reason'], 'stale')
        self.assertTrue(rows[0]['probed'])

    def test_probe_failure_marks_stale_on_attempt_clock_then_recovers(self):
        script, _profile, _config = _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=100, ttl_seconds=100)
        _write_text(script, 'import sys\nsys.stdin.buffer.read()\n'
                            'sys.stderr.write("boom")\nsys.exit(2)\n')
        code, receipt = self.run_dispatch(*self.work_argv(self.root, 1000))
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        row = load_evidence_records(
            self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(row['stale_marked_at'], 1000)
        _write_text(script, _GOOD_WORK_SCRIPT)
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, 1400))
        self.assertEqual(code2, 0, receipt2)
        row2 = load_evidence_records(
            self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row2['status'], 'valid')
        self.assertEqual(row2['recorded_at'], 1400)
        self.assertIn(('pool-exec', 'model-exec', _WRITE_TIER),
                      read_valid_evidence(self.root, now_ts=1401))
        self.assertEqual(receipt2['seats']['execution'][0]['pool'], 'pool-exec')

    def test_r6_live_clock_probe_failure_marks_stale_at_completion_time(self):
        root = self._fresh_root()
        script = root / 'probe-fail.py'
        _write_text(script, 'import sys\nsys.stdin.buffer.read()\n'
                            'sys.stderr.write("boom")\nsys.exit(2)\n')
        executor = {'pool': 'pool-exec', 'model_id': 'model-exec',
                    'modes': ['ask', 'work'],
                    'argv_template': [sys.executable, str(script)],
                    'stdin_mode': 'prompt'}
        models = [{'pool': 'pool-exec', 'model_id': 'model-exec',
                   'origin_family': 'fam-exec', 'capability_tier': 'tier_e2'}]
        quota = {('pool-exec', 'model-exec'): {
            'quota_exhausted': False, 'credit_multiplier': 0.8}}
        dispatch_policy, _meta = with_dispatch_evidence_defaults(None)
        observed_items = []

        def prober(items, **_kwargs):
            for item in items:
                observed_items.append(dict(item))
                record_evidence(
                    root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=105,
                    ttl_seconds=600)
                with mock.patch('synodx.orchestration.mobile.mobile_task_executor.time.time',
                                return_value=120):
                    dispatch_probe.probe_one(
                        item, executors=[executor], project_root=root,
                        evidence_policy=dispatch_policy, ttl_seconds=600)
            return [{'pool': item['pool'], 'model': item['model'],
                     'evidence_tier': item['evidence_tier'], 'ok': False,
                     'failure_reason': 'exit_2'} for item in items]

        select_seats(
            root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=[executor], exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=100, evidence_policy=dispatch_policy, quota_evidence=quota,
            prober=prober, explicit_now_ts=False)
        self.assertTrue(observed_items)
        self.assertEqual(observed_items[0]['now_ts'], 100)
        self.assertNotIn('evidence_now_ts', observed_items[0])
        row = load_evidence_records(root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(row['stale_marked_at'], 120)
        renewal = ledger.renew_evidence_on_invocation(
            root, pool='pool-exec', model='model-exec',
            evidence_tier=_WRITE_TIER, now_ts=130, ttl_seconds=600,
            invoked_at=110)
        self.assertFalse(renewal['renewed'])
        self.assertEqual(renewal['reason'], 'guarded_by_newer_stale')
        row2 = load_evidence_records(root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row2['status'], 'stale')

    def test_default_failure_invalidation_launch_failure_marks_stale(self):
        _setup_work_project(self.root, executor_extra={
            'argv_template': ['no-such-executable-xyz coop']})
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})
        planned = plan_retests(
            self.root, [('pool-exec', 'model-exec', _WRITE_TIER)],
            now_ts=_NOW + 1)
        self.assertEqual([item['reason'] for item in planned], ['stale'])
        row = load_evidence_records(self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(row['stale_marked_at'], _NOW)

    def test_default_failure_invalidation_exit_zero_semantic_error(self):
        script, _profile, _config = _setup_work_project(
            self.root, script_text=_SEMANTIC_FAIL_SCRIPT,
            executor_extra={'semantic_failure_patterns':
                            ['approval request failed']})
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['execution']['semantic_state'], 'semantic_error')
        invalidation = receipt['evidence_invalidation']
        self.assertEqual(invalidation['reason'], 'failure:semantic_error')
        self.assertEqual(invalidation['marked_at'], _NOW)
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})
        _write_text(script, _GOOD_WORK_SCRIPT)
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, _NOW + 1))
        self.assertEqual(code2, 0, receipt2)
        rows = [row for row in receipt2['retests']
                if row['evidence_tier'] == _WRITE_TIER]
        self.assertTrue(rows)
        self.assertEqual(rows[0]['reason'], 'stale')
        self.assertTrue(rows[0]['probed'])

    def test_work_separate_workspace_failure_invalidates_project_root(self):
        script, _profile, _config = _setup_work_project(self.root)
        _write_text(script, 'import sys\nsys.stdin.buffer.read()\n'
                            'sys.stderr.write("boom")\nsys.exit(2)\n')
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        isolated = self._fresh_root()
        (isolated / '.git').mkdir()
        code, receipt = self.run_dispatch(*self.work_argv(
            self.root, _NOW, '--work-workspace', str(isolated)))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['adapted_workspace'], str(isolated.resolve()))
        self.assertEqual(load_evidence_records(isolated), {})
        row = load_evidence_records(
            self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})
        _write_text(script, _GOOD_WORK_SCRIPT)
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, _NOW + 1))
        self.assertEqual(code2, 0, receipt2)
        rows = [item for item in receipt2['retests']
                if item['evidence_tier'] == _WRITE_TIER]
        self.assertTrue(rows)
        self.assertEqual(rows[0]['reason'], 'stale')

    def test_work_separate_workspace_launch_error_invalidates_project_root(self):
        _setup_work_project(self.root, executor_extra={
            'argv_template': ['no-such-executable-xyz coop']})
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        isolated = self._fresh_root()
        (isolated / '.git').mkdir()
        code, receipt = self.run_dispatch(*self.work_argv(
            self.root, _NOW, '--work-workspace', str(isolated)))
        self.assertEqual(code, 2)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(load_evidence_records(isolated), {})
        row = load_evidence_records(
            self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(row['stale_marked_at'], _NOW)
        _setup_work_project(self.root)
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, _NOW + 1, '--refresh-stale'))
        self.assertEqual(code2, 0, receipt2)
        rows = [item for item in receipt2['retests']
                if item['evidence_tier'] == _WRITE_TIER]
        self.assertTrue(rows)
        self.assertEqual(rows[0]['reason'], 'stale')

    def test_work_mismatch_invalidation_error_reports_honestly_exit_2(self):
        _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        mismatch = {
            'ok': True, 'cancelled': False, 'exit_code': 0, 'error_code': None,
            'reply_text': 'done', 'stdout': 'done', 'stderr': '',
            'stderr_excerpt': '', 'duration_ms': 1,
            'observed_model_id': 'other-model'}
        with mock.patch.object(dc, 'mark_stale',
                               side_effect=OSError('disk full')), \
                mock.patch.object(dc, 'run_declarative_executor',
                                  return_value=mismatch):
            code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        self.assertNotIn('auto_gc', receipt)
        invalidation = receipt['evidence_invalidation']
        self.assertIs(invalidation['invalidated'], False)
        self.assertIs(invalidation['attempted'], True)
        self.assertIsNone(invalidation['marked_at'])
        self.assertIn('disk full', invalidation['error'])
        self.assertEqual(invalidation['observed_model_mismatch'], 'other-model')

    def test_audit_mismatch_invalidation_error_reports_honestly_exit_2(self):
        _script, _profile, config_path, executors_path = _setup_audit_project(
            self.root, host_shared=True)
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        mismatch = {
            'ok': True, 'cancelled': False, 'exit_code': 0, 'error_code': None,
            'reply_text': 'VERDICT: PASS\n', 'stdout': 'VERDICT: PASS\n',
            'stderr': '', 'stderr_excerpt': '', 'duration_ms': 1,
            'observed_model_id': 'other-model'}
        with mock.patch.object(dc, 'mark_stale',
                               side_effect=OSError('disk full')), \
                mock.patch.object(dc, 'run_declarative_executor',
                                  return_value=mismatch):
            code, receipt = self.run_dispatch(*self.audit_argv(
                self.root, now_ts=_NOW, config_path=config_path,
                executors_path=executors_path))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'observed_model_mismatch')
        self.assertFalse((self.root / 'evidence' / 'wp.json').exists())
        invalidation = receipt['evidence_invalidation']
        self.assertIs(invalidation['invalidated'], False)
        self.assertIs(invalidation['attempted'], True)
        self.assertIsNone(invalidation['marked_at'])
        self.assertIn('disk full', invalidation['error'])
        self.assertEqual(invalidation['observed_model_mismatch'], 'other-model')

    def test_l4_failed_invalidation_and_mismatch_single_write(self):
        _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)

        def fake_run(runnable, prompt, root, *, evidence_policy=None,
                     evidence_now_ts=None, evidence_root=None, **_kwargs):
            base = {
                'ok': False, 'cancelled': False, 'exit_code': 2,
                'error_code': 'exit_2', 'reply_text': '', 'stdout': '',
                'stderr': 'boom', 'stderr_excerpt': 'boom', 'duration_ms': 1,
                'observed_model_id': 'other-model'}
            inv = ledger.invalidate_from_outcome(
                evidence_root or root, pool=runnable.get('pool'),
                model=(runnable.get('resolved_model')
                       or runnable.get('model_id')),
                outcome=base, policy=evidence_policy,
                now_ts=evidence_now_ts or _NOW)
            outcome = dict(base)
            if inv:
                entry = {
                    'invalidated': bool(inv.get('invalidated', True)),
                    'attempted': bool(inv.get('attempted', True)),
                    'reason': inv.get('reason'),
                    'marked_at': inv.get('marked_at')}
                if inv.get('error'):
                    entry['error'] = inv['error']
                outcome['evidence_invalidation'] = entry
            return outcome

        with mock.patch.object(ledger, 'mark_stale',
                               side_effect=OSError('disk full')) as ledger_mark, \
                mock.patch.object(dc, 'mark_stale',
                                  side_effect=OSError('disk full')) as dc_mark, \
                mock.patch.object(dc, 'run_declarative_executor',
                                  side_effect=fake_run):
            code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(ledger_mark.call_count, 1)
        self.assertEqual(dc_mark.call_count, 0)
        invalidation = receipt['evidence_invalidation']
        self.assertIs(invalidation['invalidated'], False)
        self.assertIs(invalidation['attempted'], True)
        self.assertIsNone(invalidation['marked_at'])
        self.assertIn('disk full', invalidation['error'])
        self.assertEqual(invalidation['observed_model_mismatch'], 'other-model')
        self.assertEqual(receipt['evidence_renewal']['reason'],
                         'observed_model_mismatch')

    def test_work_semantic_error_invalidates_before_output_write_error(self):
        _script, _profile, _config = _setup_work_project(
            self.root, script_text=_SEMANTIC_FAIL_SCRIPT,
            executor_extra={'semantic_failure_patterns':
                            ['approval request failed']})
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        output_dir = self.root / 'output-is-dir'
        output_dir.mkdir()
        original_mark = ledger.mark_stale
        with mock.patch.object(ledger, 'mark_stale',
                               wraps=original_mark) as ledger_mark, \
                mock.patch.object(dc, 'mark_stale',
                                  wraps=original_mark) as dc_mark:
            code, receipt = self.run_dispatch(*self.work_argv(
                self.root, _NOW, '--output', str(output_dir)))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(ledger_mark.call_count + dc_mark.call_count, 1)
        row = load_evidence_records(
            self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(row['stale_marked_at'], _NOW)
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})

    def test_audit_semantic_error_invalidates_before_raw_output_write_error(self):
        _script, _profile, config_path, executors_path = _setup_audit_project(
            self.root, script_text=_SEMANTIC_FAIL_SCRIPT, host_shared=True,
            profile_extra={'semantic_failure_patterns':
                           ['approval request failed']})
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        raw_dir = self.root / 'raw-is-dir'
        raw_dir.mkdir()
        original_mark = ledger.mark_stale
        with mock.patch.object(ledger, 'mark_stale',
                               wraps=original_mark) as ledger_mark, \
                mock.patch.object(dc, 'mark_stale',
                                  wraps=original_mark) as dc_mark:
            code, receipt = self.run_dispatch(*self.audit_argv(
                self.root, now_ts=_NOW, config_path=config_path,
                executors_path=executors_path,
                extra=('--raw-output', str(raw_dir),
                       '--receipt', str(self.root / 'dispatch.json'))))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(ledger_mark.call_count + dc_mark.call_count, 1)
        row = load_evidence_records(
            self.root)['pool-a']['model-a'][_READ_TIER]
        self.assertEqual(row['status'], 'stale')
        self.assertEqual(row['stale_marked_at'], _NOW)
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW + 1), {})

    def test_launch_failure_receipt_preserves_structured_invalidation(self):
        _setup_work_project(self.root, executor_extra={
            'argv_template': ['no-such-executable-xyz coop']})
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        original_mark = ledger.mark_stale
        with mock.patch.object(ledger, 'mark_stale',
                               wraps=original_mark) as mark:
            code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(mark.call_count, 1)
        invalidation = receipt['evidence_invalidation']
        self.assertIs(invalidation['invalidated'], True)
        self.assertIs(invalidation['attempted'], True)
        self.assertEqual(invalidation['reason'],
                         'failure:executor_launch_failed')
        self.assertEqual(invalidation['marked_at'], _NOW)

    def test_launch_failure_invalidation_error_receipt_reports_honestly(self):
        _setup_work_project(self.root, executor_extra={
            'argv_template': ['no-such-executable-xyz coop']})
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        with mock.patch.object(ledger, 'mark_stale',
                               side_effect=OSError('disk full')) as mark:
            code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(mark.call_count, 1)
        invalidation = receipt['evidence_invalidation']
        self.assertIs(invalidation['invalidated'], False)
        self.assertIs(invalidation['attempted'], True)
        self.assertEqual(invalidation['reason'],
                         'failure:executor_launch_failed')
        self.assertEqual(invalidation['error'], 'OSError:disk full')

    def test_launch_failure_oserror_carries_evidence_invalidation(self):
        executor = {'pool': 'pool-exec', 'model_id': 'model-exec',
                    'modes': ['ask'],
                    'argv_template': ['no-such-executable-xyz coop']}
        policy, _meta = with_dispatch_evidence_defaults(None)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        original_mark = ledger.mark_stale
        with mock.patch.object(ledger, 'mark_stale',
                               wraps=original_mark) as mark:
            with self.assertRaises(OSError) as caught:
                run_declarative_executor(
                    executor, 'do work', self.root, evidence_policy=policy,
                    evidence_now_ts=_NOW)
        self.assertEqual(mark.call_count, 1)
        invalidation = caught.exception.evidence_invalidation
        self.assertIs(invalidation['invalidated'], True)
        self.assertIs(invalidation['attempted'], True)
        self.assertEqual(invalidation['reason'],
                         'failure:executor_launch_failed')
        self.assertEqual(invalidation['marked_at'], _NOW)
        with mock.patch.object(ledger, 'mark_stale',
                               side_effect=OSError('disk full')) as mark:
            with self.assertRaises(OSError) as caught:
                run_declarative_executor(
                    executor, 'do work', self.root, evidence_policy=policy,
                    evidence_now_ts=_NOW)
        self.assertEqual(mark.call_count, 1)
        invalidation = caught.exception.evidence_invalidation
        self.assertIs(invalidation['invalidated'], False)
        self.assertIs(invalidation['attempted'], True)
        self.assertEqual(invalidation['reason'],
                         'failure:executor_launch_failed')
        self.assertEqual(invalidation['error'], 'OSError:disk full')

    def test_work_mismatch_output_error_receipt_preserves_evidence(self):
        _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        mismatch = {
            'ok': True, 'cancelled': False, 'exit_code': 0, 'error_code': None,
            'reply_text': 'done', 'stdout': 'done', 'stderr': '',
            'stderr_excerpt': '', 'duration_ms': 1,
            'observed_model_id': 'other-model'}
        output_dir = self.root / 'output-is-dir'
        output_dir.mkdir()
        original_mark = dc.mark_stale
        with mock.patch.object(dc, 'mark_stale', wraps=original_mark) as mark, \
                mock.patch.object(dc, 'run_declarative_executor',
                                  return_value=mismatch):
            code, receipt = self.run_dispatch(*self.work_argv(
                self.root, _NOW, '--output', str(output_dir)))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(mark.call_count, 1)
        self.assertEqual(receipt['evidence_renewal']['reason'],
                         'observed_model_mismatch')
        self.assertIs(receipt['evidence_invalidation']['invalidated'], True)

    def test_auto_escalation_scopes_evidence_to_attempt_and_clears_top_level(self):
        _setup_escalation_project(self.root)
        seats = {
            'EXEC-E3': {'role': 'EXEC-E3', 'pool': 'pool-e3',
                        'model': 'model-e3', 'family': 'fam-e3'},
            'EXEC-E2': {'role': 'EXEC-E2', 'pool': 'pool-e2',
                        'model': 'model-e2', 'family': 'fam-e2'},
        }

        def select_effect(*_a, **kwargs):
            roles = kwargs.get('exec_roles')
            return _step_selection(seats[roles[0]])

        def stop_proof(project_root, attempt_id, **kwargs):
            return {'schema': 'bound-stop-proof/1', 'attempt_id': attempt_id,
                    'qualified_stop_proven': True, 'checked_count': 1,
                    'owner_pid': 1234, 'lease_epoch': None,
                    'worktree_path': str(self.root),
                    'reason': 'verified_stopped', 'unproven_pids': []}

        task = self.root / 'task.md'
        task.write_text('do work', encoding='utf-8')
        argv = ('--task-file', str(task), '--exec-roles', 'auto',
                '--complexity', 'simple', '--project-root', str(self.root),
                '--now-ts', str(_NOW), '--audit-roles', '',
                '--quota-evidence', _write_quota(self.root))
        with mock.patch.object(dc, 'select_seats', side_effect=select_effect), \
                mock.patch.object(dc, 'issue_bound_stop_proof',
                                  side_effect=stop_proof):
            code, receipt = self.run_dispatch(*argv)
        self.assertEqual(code, 0, receipt)
        renewal = receipt['evidence_renewal']
        self.assertTrue(renewal['renewed'])
        self.assertEqual(renewal['model'], 'model-e2')
        self.assertNotIn('evidence_invalidation', receipt)
        trace = receipt['escalation_trace']
        self.assertEqual(len(trace), 2)
        self.assertIs(trace[0]['evidence_invalidation']['invalidated'], True)
        self.assertEqual(trace[0]['evidence_invalidation']['model'], 'model-e3')
        self.assertEqual(trace[1]['evidence_renewal']['model'], 'model-e2')

    def test_audit_mismatch_malformed_reply_still_invalidates_single_write(self):
        _script, _profile, config_path, executors_path = _setup_audit_project(
            self.root, host_shared=True)
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        mismatch = {
            'ok': True, 'cancelled': False, 'exit_code': 0, 'error_code': None,
            'reply_text': 'no verdict line here\n',
            'stdout': 'no verdict line here\n',
            'stderr': '', 'stderr_excerpt': '', 'duration_ms': 1,
            'observed_model_id': 'other-model'}
        original_mark = dc.mark_stale
        with mock.patch.object(dc, 'mark_stale', wraps=original_mark) as mark, \
                mock.patch.object(dc, 'run_declarative_executor',
                                  return_value=mismatch):
            code, receipt = self.run_dispatch(*self.audit_argv(
                self.root, now_ts=_NOW, config_path=config_path,
                executors_path=executors_path))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(mark.call_count, 1)
        self.assertEqual(receipt['status'], 'observed_model_mismatch')
        self.assertFalse((self.root / 'evidence' / 'wp.json').exists())
        self.assertTrue(receipt['evidence_invalidation']['invalidated'])
        code2, receipt2 = self.run_dispatch(*self.audit_argv(
            self.root, now_ts=_NOW + 1, config_path=config_path,
            executors_path=executors_path))
        self.assertEqual(code2, 2)
        self.assertEqual(receipt2['code'], 'audit_readonly_evidence_missing')

    def test_audit_wp_receipt_write_error_preserves_evidence(self):
        _script, _profile, config_path, executors_path = _setup_audit_project(
            self.root,
            script_text='import sys\nsys.stdin.buffer.read()\nsys.exit(2)\n',
            host_shared=True)
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        wp_dir = self.root / 'evidence' / 'wp-is-dir'
        wp_dir.mkdir(parents=True)
        original_mark = ledger.mark_stale
        with mock.patch.object(ledger, 'mark_stale',
                               wraps=original_mark) as ledger_mark, \
                mock.patch.object(dc, 'mark_stale',
                                  wraps=original_mark) as dc_mark:
            code, receipt = self.run_dispatch(*self.audit_argv(
                self.root, now_ts=_NOW, config_path=config_path,
                executors_path=executors_path,
                extra=('--wp-audit-receipt', str(wp_dir))))
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(ledger_mark.call_count + dc_mark.call_count, 1)
        self.assertIn('evidence_renewal', receipt)
        self.assertIs(receipt['evidence_invalidation']['invalidated'], True)
        self.assertTrue((self.root / 'evidence' / 'raw.txt').is_file())
        self.assertTrue((self.root / 'evidence' / 'dispatch.json').is_file())

    def test_auto_escalation_attempt_clock_marks_fresh_probe_stale(self):
        quota = _setup_unified_clock_escalation_project(self.root)
        record_evidence(self.root, pool='pool-b', model='model-b',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW,
                        ttl_seconds=1)
        task = self.root / 'task.md'
        task.write_text('do work', encoding='utf-8')

        def stop_proof(project_root, attempt_id, **kwargs):
            return {'schema': 'bound-stop-proof/1', 'attempt_id': attempt_id,
                    'qualified_stop_proven': True, 'checked_count': 1,
                    'owner_pid': 1234, 'lease_epoch': None,
                    'worktree_path': str(self.root),
                    'reason': 'verified_stopped', 'unproven_pids': []}

        def argv_for(now_ts):
            return ('--task-file', str(task), '--exec-roles', 'EXEC-E2',
                    '--auto-escalate', '--project-root', str(self.root),
                    '--now-ts', str(now_ts), '--audit-roles', '',
                    '--quota-evidence', quota)

        with mock.patch.object(dc, 'issue_bound_stop_proof',
                               side_effect=stop_proof):
            code, receipt = self.run_dispatch(*argv_for(_NOW))
            self.assertEqual(code, 2, receipt)
            trace = receipt['escalation_trace']
            self.assertEqual([row['role'] for row in trace],
                             ['EXEC-E2', 'EXEC-E1'])
            row = load_evidence_records(
                self.root)['pool-b']['model-b'][_WRITE_TIER]
            self.assertEqual(row['status'], 'stale')
            self.assertEqual(row['stale_marked_at'], _NOW + 1)
            self.assertNotIn(
                ('pool-b', 'model-b', _WRITE_TIER),
                read_valid_evidence(self.root, now_ts=_NOW + 2))
            code2, receipt2 = self.run_dispatch(*argv_for(_NOW + 2))
        self.assertEqual(code2, 2, receipt2)
        rows = [row for row in receipt2['retests']
                if row.get('model') == 'model-b'
                and row.get('evidence_tier') == _WRITE_TIER]
        self.assertTrue(rows)
        self.assertEqual(rows[0]['reason'], 'stale')


class ConfigChangeAndSwitchTests(_EvidenceCase):
    def test_executor_fingerprint_tracks_capability_fields_only(self):
        base = {
            'pool': 'pool-exec', 'model_id': 'model-exec',
            'modes': ['ask', 'work'],
            'argv_template': ['python', 'script.py'],
            'env': {'B': '2', 'A': '1'}, 'stdin_mode': 'prompt',
            'output_mode': 'stdout', 'cwd_mode': 'root',
            'declared_readonly': False,
            'non_interactive': {'argv': ['--yes']},
            'semantic_failure_patterns': ['failed'], 'effort': 'low',
            'timeout_sec': 180, 'idle_timeout_sec': 120,
            'liveness_mode': 'activity', '_resolved_env': {'X': '1'},
            'description': 'cosmetic'}
        fingerprint = compute_executor_fingerprint(base)
        self.assertEqual(fingerprint, compute_executor_fingerprint(dict(base)))
        self.assertEqual(fingerprint, compute_executor_fingerprint(
            {**base, 'env': {'A': '1', 'B': '2'}}))
        changes = (
            {'argv_template': ['python', 'other.py']},
            {'env': {'A': '1', 'B': '3'}},
            {'resolved_model': 'model-other'},
            {'effort': 'high'}, {'frozen_effort': 'high'},
            {'resolved_effort': 'high'},
            {'non_interactive': 'unsupported'},
            {'modes': ['work']}, {'output_mode': 'file'},
            {'cwd_mode': 'work'}, {'stdin_mode': 'file'},
            {'declared_readonly': True},
            {'semantic_failure_patterns': ['other']},
            {'model_id': 'model-other'}, {'pool': 'pool-other'},
        )
        for change in changes:
            with self.subTest(change=change):
                self.assertNotEqual(
                    compute_executor_fingerprint({**base, **change}), fingerprint)
        for no_change in ({'timeout_sec': 999}, {'idle_timeout_sec': 999},
                          {'liveness_mode': 'wall_only'},
                          {'description': 'x'},
                          {'_resolved_env': {'Y': '2'}}):
            with self.subTest(no_change=no_change):
                self.assertEqual(
                    compute_executor_fingerprint({**base, **no_change}),
                    fingerprint)
        self.assertIsNone(compute_executor_fingerprint(None))

    def test_probe_records_fingerprint_origin_and_rejects_identity_conflict(self):
        root = self._fresh_root()
        script = root / 'probe-exec.py'
        _write_text(script, _GOOD_WORK_SCRIPT)
        executor = {'pool': 'pool-exec', 'model_id': 'model-exec',
                    'modes': ['ask', 'work'],
                    'argv_template': [sys.executable, str(script)],
                    'stdin_mode': 'prompt'}
        item = {'pool': 'pool-exec', 'model': 'model-exec',
                'evidence_tier': _WRITE_TIER, 'reason': 'missing',
                'now_ts': _NOW}
        result = dispatch_probe.probe_one(
            item, executors=[executor], project_root=root,
            evidence_policy={}, ttl_seconds=600)
        self.assertTrue(result['ok'], result)
        key = ('pool-exec', 'model-exec', _WRITE_TIER)
        row = read_valid_evidence(root, now_ts=_NOW + 1)[key]
        self.assertEqual(row['executor_fingerprint'],
                         compute_executor_fingerprint(executor))
        self.assertEqual(row['evidence_origin'], 'probe')
        bad_executor = {**executor, 'resolved_model': 'other-model'}
        rejected = dispatch_probe.probe_one(
            item, executors=[bad_executor], project_root=root,
            evidence_policy={}, ttl_seconds=600)
        self.assertFalse(rejected['ok'])
        self.assertEqual(rejected['failure_reason'],
                         'executor_resolved_model_mismatch')

    def test_select_seats_identity_conflict_never_reuses_evidence(self):
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=3600)
        executor = {'pool': 'pool-exec', 'model_id': 'model-exec',
                    'resolved_model': 'other-model',
                    'modes': ['ask', 'work'],
                    'argv_template': ['python', 'x'], 'stdin_mode': 'prompt'}
        models = [{'pool': 'pool-exec', 'model_id': 'model-exec',
                   'origin_family': 'fam-exec', 'capability_tier': 'tier_e2'}]
        quota = {('pool-exec', 'model-exec'): {
            'quota_exhausted': False, 'credit_multiplier': 0.8}}

        def prober(items, **_kwargs):
            return [{'pool': item['pool'], 'model': item['model'],
                     'evidence_tier': item['evidence_tier'], 'ok': False,
                     'failure_reason': 'executor_resolved_model_mismatch'}
                    for item in items]

        result = select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=[executor], exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=_NOW, evidence_policy={}, quota_evidence=quota,
            prober=prober)
        self.assertFalse(result['ok'])
        skipped = result['skipped']['probe_or_evidence']
        self.assertIn({'pool': 'pool-exec', 'model': 'model-exec',
                       'reason': 'probe_failed:executor_resolved_model_mismatch'},
                      skipped)

    def test_identity_conflict_never_satisfies_pool_coverage_or_capacity(self):
        root = self._fresh_root()
        conflict_executor = {
            'pool': 'pool-exec', 'model_id': 'model-conflict',
            'resolved_model': 'other-model', 'modes': ['ask', 'work'],
            'argv_template': ['run'], 'stdin_mode': 'prompt', 'effort': 'low'}
        old_executor = {
            'pool': 'pool-exec', 'model_id': 'model-changed',
            'modes': ['ask', 'work'], 'argv_template': ['run'],
            'stdin_mode': 'prompt', 'effort': 'low'}
        changed_executor = {**old_executor, 'effort': 'high'}
        models = [
            {'pool': 'pool-exec', 'model_id': 'model-conflict',
             'origin_family': 'fam-conflict', 'capability_tier': 'tier_e2'},
            {'pool': 'pool-exec', 'model_id': 'model-changed',
             'origin_family': 'fam-changed', 'capability_tier': 'tier_e2'},
        ]
        for model_id in ('model-conflict', 'model-changed'):
            record_evidence(
                root, pool='pool-exec', model=model_id,
                evidence_tier=_WRITE_TIER, now_ts=_NOW - 10, ttl_seconds=3600,
                executor_fingerprint=compute_executor_fingerprint(old_executor))
        quota = {('pool-exec', model_id): {
                     'quota_exhausted': False, 'credit_multiplier': 0.5}
                 for model_id in ('model-conflict', 'model-changed')}
        calls = []

        def prober(items, **_kwargs):
            rows = []
            for item in items:
                calls.append((item['pool'], item['model'],
                              item['evidence_tier'], item.get('reason')))
                record_evidence(
                    root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                    ttl_seconds=3600,
                    executor_fingerprint=compute_executor_fingerprint(
                        changed_executor))
                rows.append({
                    'pool': item['pool'], 'model': item['model'],
                    'evidence_tier': item['evidence_tier'],
                    'ok': True, 'failure_reason': None})
            return rows

        result = select_seats(
            root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=[conflict_executor, changed_executor],
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=_NOW,
            evidence_policy={'change_driven_reprobe': True},
            quota_evidence=quota, pool_coverage_probe=True, probe_budget=4,
            prober=prober)
        self.assertTrue(result['ok'], result.get('hold'))
        self.assertEqual(result['exec_seats'][0]['model'], 'model-changed')
        self.assertEqual(calls, [('pool-exec', 'model-changed', _WRITE_TIER,
                                  'config_changed')])
        skipped = result['skipped']['probe_or_evidence']
        self.assertIn({'pool': 'pool-exec', 'model': 'model-conflict',
                       'reason': 'probe_failed:executor_resolved_model_mismatch'},
                      skipped)
        self.assertNotEqual((result.get('hold') or {}).get('code'),
                            'execution_pool_starved_or_quorum_conflict')

    def test_config_change_triggers_reprobe_and_timeout_change_does_not(self):
        script, _profile, _config = _setup_work_project(self.root)
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=3600)
        code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt['evidence_renewal']['renewed'])
        _setup_work_project(self.root, executor_extra={'timeout_sec': 999})
        code2, receipt2 = self.run_dispatch(*self.work_argv(self.root, _NOW + 1))
        self.assertEqual(code2, 0, receipt2)
        self.assertEqual(receipt2['retests'], [])
        self.assertTrue(receipt2['evidence_renewal']['renewed'])
        argv_v2 = [sys.executable, str(script), '--v2']
        _setup_work_project(self.root, executor_extra={'argv_template': argv_v2})
        code3, receipt3 = self.run_dispatch(*self.work_argv(self.root, _NOW + 2))
        self.assertEqual(code3, 0, receipt3)
        rows = [row for row in receipt3['retests']
                if row['evidence_tier'] == _WRITE_TIER]
        self.assertTrue(rows)
        self.assertEqual(rows[0]['reason'], 'config_changed')
        self.assertTrue(rows[0]['probed'])
        self.assertTrue(rows[0]['probe']['ok'])
        _setup_work_project(self.root, executor_extra={
            'argv_template': argv_v2, 'env': {'COOP_TEST': '1'}})
        code4, receipt4 = self.run_dispatch(
            *self.work_argv(self.root, _NOW + 3, '--refresh-stale'))
        self.assertEqual(code4, 0, receipt4)
        rows4 = [row for row in receipt4['retests']
                 if row['evidence_tier'] == _WRITE_TIER]
        self.assertTrue(rows4)
        self.assertEqual(rows4[0]['reason'], 'config_changed')
        self.assertTrue(rows4[0]['probed'])

    def test_audit_config_change_fails_closed(self):
        script, _profile, config_path, executors_path = _setup_audit_project(
            self.root, host_shared=True)
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=3600)
        code, receipt = self.run_dispatch(*self.audit_argv(
            self.root, now_ts=_NOW, config_path=config_path,
            executors_path=executors_path))
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt['evidence_renewal']['renewed'])
        old_fp = load_evidence_records(
            self.root)['pool-a']['model-a'][_READ_TIER]['executor_fingerprint']
        _script, new_profile, config_path, executors_path = _setup_audit_project(
            self.root, host_shared=True,
            profile_extra={'argv_template': [sys.executable, str(script), '--v2']})
        self.assertNotEqual(old_fp, compute_executor_fingerprint(new_profile))
        with mock.patch.object(dc, 'run_declarative_executor') as run_mock:
            code2, receipt2 = self.run_dispatch(*self.audit_argv(
                self.root, now_ts=_NOW + 1, config_path=config_path,
                executors_path=executors_path))
        self.assertEqual(code2, 2)
        self.assertEqual(receipt2['status'], 'invalid_dispatch_request')
        self.assertEqual(receipt2['code'],
                         'audit_readonly_evidence_config_changed')
        run_mock.assert_not_called()

    def test_passive_renewal_false_disables_work_and_audit_renewal(self):
        _setup_work_project(self.root, config={
            'capability_evidence_policy': {'passive_renewal': False}})
        record_evidence(self.root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        code, receipt = self.run_dispatch(*self.work_argv(self.root, _NOW))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['evidence_renewal'], {
            'renewed': False, 'reason': 'disabled_by_policy',
            'source': 'config'})
        row = load_evidence_records(self.root)['pool-exec']['model-exec'][_WRITE_TIER]
        self.assertEqual(row['recorded_at'], _NOW - 10)
        self.assertEqual(row['expires_at'], _NOW - 10 + 600)
        audit_root = self._fresh_root()
        _script, _profile, config_path, executors_path = _setup_audit_project(
            audit_root, host_shared=True, config={
                'capability_evidence_policy': {'passive_renewal': False}})
        record_evidence(audit_root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=600)
        code2, receipt2 = self.run_dispatch(*self.audit_argv(
            audit_root, now_ts=_NOW, config_path=config_path,
            executors_path=executors_path))
        self.assertEqual(code2, 0, receipt2)
        self.assertEqual(receipt2['evidence_renewal'], {
            'renewed': False, 'reason': 'disabled_by_policy',
            'source': 'config'})
        audit_row = load_evidence_records(
            audit_root)['pool-a']['model-a'][_READ_TIER]
        self.assertEqual(audit_row['recorded_at'], _NOW - 10)
        self.assertEqual(audit_row['expires_at'], _NOW - 10 + 600)

    def test_change_driven_reprobe_false_disables_filtering_and_reprobe(self):
        self.assertIn('config_changed', DEFAULT_RETEST_REASONS)
        self.assertIn('config_changed', REFRESH_STALE_REASONS)
        self.assertIn('config_changed', retest_reasons(False))
        self.assertIn('config_changed', retest_reasons(True))
        self.assertNotIn('config_changed', retest_reasons(False, change_driven=False))
        self.assertNotIn('config_changed', retest_reasons(True, change_driven=False))
        root = self._fresh_root()
        script = root / 'probe.py'
        _write_text(script, _GOOD_WORK_SCRIPT)
        executor = {'pool': 'pool-exec', 'model_id': 'model-exec',
                    'modes': ['ask', 'work'],
                    'argv_template': [sys.executable, str(script)],
                    'stdin_mode': 'prompt'}
        record_evidence(root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=3600, executor_fingerprint='old-fp')
        models = [{'pool': 'pool-exec', 'model_id': 'model-exec',
                   'origin_family': 'fam-exec', 'capability_tier': 'tier_e2'}]
        quota = {('pool-exec', 'model-exec'): {
            'quota_exhausted': False, 'credit_multiplier': 0.8}}
        calls = []

        def prober(items, **_kwargs):
            calls.extend((item['pool'], item['model'],
                          item['evidence_tier'], item.get('reason'))
                         for item in items)
            return [{'pool': item['pool'], 'model': item['model'],
                     'evidence_tier': item['evidence_tier'], 'ok': True,
                     'failure_reason': None} for item in items]

        disabled = select_seats(
            root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=[executor], exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=_NOW, evidence_policy={'change_driven_reprobe': False},
            quota_evidence=quota, prober=prober)
        self.assertTrue(disabled['ok'], disabled)
        self.assertEqual(calls, [])
        select_seats(
            root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=[executor], exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=_NOW, evidence_policy={'change_driven_reprobe': True},
            quota_evidence=quota, prober=prober)
        self.assertEqual(calls, [('pool-exec', 'model-exec', _WRITE_TIER,
                                  'config_changed')])
        cli_root = self._fresh_root()
        _setup_work_project(cli_root, config={
            'capability_evidence_policy': {'change_driven_reprobe': False}})
        record_evidence(cli_root, pool='pool-exec', model='model-exec',
                        evidence_tier=_WRITE_TIER, now_ts=_NOW - 10,
                        ttl_seconds=3600, executor_fingerprint='stale-fp')
        code, receipt = self.run_dispatch(*self.work_argv(cli_root, _NOW))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['retests'], [])
        self.assertTrue(receipt['evidence_renewal']['renewed'])
        audit_root = self._fresh_root()
        _script, _profile, config_path, executors_path = _setup_audit_project(
            audit_root, host_shared=True, config={
                'capability_evidence_policy': {'change_driven_reprobe': False}})
        record_evidence(audit_root, pool='pool-a', model='model-a',
                        evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                        ttl_seconds=3600,
                        executor_fingerprint='old-audit-fp')
        code2, receipt2 = self.run_dispatch(*self.audit_argv(
            audit_root, now_ts=_NOW, config_path=config_path,
            executors_path=executors_path))
        self.assertEqual(code2, 0, receipt2)


class KeywordAcceptanceRegressionTests(_EvidenceCase):
    def test_accepts_keyword_unwraps_callable_mock_side_effect(self):
        def fn_without_evidence_root(runnable, prompt_text, exec_root, *,
                                     evidence_policy):
            return {}

        def fn_with_evidence_root(runnable, prompt_text, exec_root, *,
                                  evidence_policy, evidence_root=None):
            return {}

        self.assertFalse(dc._accepts_keyword(
            mock.MagicMock(side_effect=fn_without_evidence_root),
            'evidence_root'))
        self.assertTrue(dc._accepts_keyword(
            mock.MagicMock(side_effect=fn_with_evidence_root),
            'evidence_root'))
        self.assertTrue(dc._accepts_keyword(
            mock.MagicMock(side_effect=OSError), 'evidence_root'))
        self.assertTrue(dc._accepts_keyword(
            mock.MagicMock(side_effect=OSError('boom')), 'evidence_root'))
        self.assertTrue(dc._accepts_keyword(
            mock.MagicMock(return_value={}), 'evidence_root'))

    def test_run_task_respects_mock_side_effect_without_evidence_root(self):
        seen = {}

        def fake_executor(runnable, prompt_text, exec_root, *,
                          evidence_policy):
            seen['evidence_policy'] = evidence_policy
            return {'ok': True, 'exit_code': 0, 'error_code': None,
                    'duration_ms': 0, 'stderr_excerpt': '', 'reply_text': ''}

        runnable = {'pool': 'generic-exec', 'model_id': 'generic-model',
                    'argv_template': [sys.executable, 'runner.py'],
                    'stdin_mode': 'prompt'}
        seat = {'pool': 'generic-exec', 'model': 'generic-model',
                'role': 'EXEC-E1'}
        root = self._fresh_root()
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(root)
        with mock.patch.object(dc, 'match_executor_profile',
                               return_value=object()), \
             mock.patch.object(
                 dc, 'effective_entry',
                 return_value=(runnable, {'status': 'supported'})), \
             mock.patch.object(dc, 'semantic_failure_patterns',
                               return_value=[]), \
             mock.patch.object(dc, 'run_declarative_executor',
                               side_effect=fake_executor):
            task = dc._run_task(seat, [runnable], 'do work', root, {})
        self.assertEqual(task['status'], 'dispatched', task)
        self.assertIn('evidence_policy', seen)


if __name__ == '__main__':
    unittest.main()
