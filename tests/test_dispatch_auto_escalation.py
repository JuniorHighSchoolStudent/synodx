"""End-to-end tests for auto complexity routing, escalation and attempt telemetry."""

import argparse
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_command
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest, load_effective_config
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key, load_project_active_cooldowns, load_project_capability_matrix, record_project_model_cooldown

_NOW = 1000
_TASK = '请实现功能并总结变更。'


def _outcome(*, ok=True, error_code=None, exit_code=0, reply_text='done', duration_ms=5):
    return {'ok': ok, 'exit_code': exit_code, 'error_code': error_code,
            'duration_ms': duration_ms, 'stderr_excerpt': '',
            'reply_text': reply_text, 'stdout': reply_text, 'stderr': ''}


def _seat(role, pool, model):
    return {'role': role, 'pool': pool, 'model': model}


def _selection(seats=(), *, hold=None):
    body = {'retests': [], 'gate_summary': {'deselected': [], 'disabled_pools': []},
            'skipped': {}, 'cost_routing': None}
    if hold is not None:
        return {**body, 'ok': False, 'hold': hold}
    return {**body, 'ok': True, 'exec_seats': list(seats), 'audit_seats': [],
            'allocation': {}}


class DispatchAutoEscalationTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        (self.root / '.git').mkdir()
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, self.root)
        write_active_test_config(self.root)
        self.task = self.root / 'task.md'
        self.task.write_text(_TASK, encoding='utf-8')
        self.executors = self.root / 'executors.json'
        self.executors.write_text(json.dumps({'executors': [
            {'pool': 'pool-e3', 'model_id': 'model-e3', 'modes': ['ask', 'work'],
             'argv_template': [sys.executable, '-c', 'pass']},
            {'pool': 'pool-e2', 'model_id': 'model-e2', 'modes': ['ask', 'work'],
             'argv_template': [sys.executable, '-c', 'pass']}]}), encoding='utf-8')

    def _run(self, *, exec_roles='auto', select_effect=None, run_effect=None, extra=()):
        parser = argparse.ArgumentParser()
        dispatch_command.register_dispatch_subcommand(
            parser.add_subparsers(dest='command', required=True))
        argv = ['dispatch', '--task-file', str(self.task), '--exec-roles', exec_roles,
                '--project-root', str(self.root), '--now-ts', str(_NOW),
                '--audit-roles', '', '--executors', str(self.executors), *extra]
        scan_patch = mock.patch.object(
            dispatch_command, 'run_control_center_scan', return_value={'models': []})
        select_patch = mock.patch.object(
            dispatch_command, 'select_seats', side_effect=select_effect)
        run_patch = mock.patch.object(
            dispatch_command, 'run_declarative_executor', side_effect=run_effect)
        scan_patch.start()
        select_mock = select_patch.start()
        run_mock = run_patch.start()
        self.addCleanup(run_patch.stop)
        self.addCleanup(select_patch.stop)
        self.addCleanup(scan_patch.stop)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = dispatch_command.execute_dispatch_subcommand(parser.parse_args(argv))
        return code, json.loads(out.getvalue()), select_mock, run_mock

    @staticmethod
    def _runner_by_pool(outcomes):
        def run(runnable, prompt, root, evidence_policy=None, **kwargs):
            return outcomes.get(runnable['pool'], _outcome())
        return run

    def test_auto_simple_starts_at_e3_and_succeeds(self):
        record_project_model_cooldown(
            self.root, 'pool-e3', 'model-e3', reason='timeout', now_ts=_NOW)
        seat = _seat('EXEC-E3', 'pool-e3', 'model-e3')
        code, receipt, select_mock, _ = self._run(
            select_effect=lambda *a, **k: _selection([seat]),
            run_effect=self._runner_by_pool({}))

        self.assertEqual(code, 0)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertEqual(receipt['exec_roles'], ['EXEC-E3'])
        plan = receipt['complexity_routing']
        self.assertEqual(plan['mode'], 'auto')
        self.assertEqual(plan['classification']['complexity'], 'simple')
        self.assertEqual(plan['initial_roles'], ['EXEC-E3'])
        self.assertTrue(receipt['dispatch_id'].startswith('dsp-'))
        self.assertEqual(receipt['escalation_trace'], [{
            'attempt_index': 1, 'role': 'EXEC-E3', 'pool': 'pool-e3',
            'model': 'model-e3', 'origin_family': None, 'status': 'ok',
            'error_code': None, 'duration_ms': 5, 'stop_proof_status': None}])
        self.assertEqual(select_mock.call_count, 1)

        records, corrupt = load_dispatch_telemetry(self.root)
        self.assertEqual(corrupt, 0)
        self.assertEqual(len(records), 1)
        expected_digest = compute_effective_governance_policy_digest(
            load_effective_config(self.root)['effective'])
        self.assertIsInstance(records[0]['policy_digest'], str)
        started_ms = records[0]['started_at_ms']
        finished_ms = records[0]['finished_at_ms']
        self.assertIsInstance(started_ms, int)
        self.assertNotIsInstance(started_ms, bool)
        self.assertGreaterEqual(started_ms, 0)
        self.assertIsInstance(finished_ms, int)
        self.assertNotIsInstance(finished_ms, bool)
        self.assertGreaterEqual(finished_ms, started_ms)
        self.assertEqual(records[0], {
            'schema': 'dispatch-telemetry-record/1', 'ts': _NOW,
            'source_kind': 'cli_dispatch', 'task_terminal': True, 'cancelled': False,
            'pool': 'pool-e3', 'model': 'model-e3', 'role': 'EXEC-E3',
            'ok': True, 'semantic_state': 'ok', 'error_code': None,
            'timed_out': False, 'duration_ms': 5.0, 'credit_multiplier': None,
            'complexity': 'simple', 'initial_role': 'EXEC-E3', 'escalated': False,
            'dispatch_id': receipt['dispatch_id'], 'attempt_index': 1,
            'project_id': self.root.name,
            'started_at_ms': started_ms, 'finished_at_ms': finished_ms,
            'token_usage': receipt['token_usage'],
            'cost_estimate': receipt['cost_estimate'],
            'scheduling_decision': receipt['scheduling_decision'],
            'policy_digest': expected_digest})
        self.assertEqual(load_project_active_cooldowns(self.root, now_ts=_NOW), {})

    def test_auto_timeout_escalates_e3_to_e2(self):
        steps = [_seat('EXEC-E3', 'pool-e3', 'model-e3'),
                 _seat('EXEC-E2', 'pool-e2', 'model-e2')]

        def select_effect(*a, **k):
            return _selection([steps.pop(0)])

        def stop_proof(project_root, attempt_id, **kwargs):
            return {'schema': 'bound-stop-proof/1', 'attempt_id': attempt_id,
                    'qualified_stop_proven': True, 'checked_count': 1,
                    'owner_pid': 1234, 'lease_epoch': None,
                    'worktree_path': str(self.root), 'reason': 'verified_stopped',
                    'unproven_pids': []}

        outcomes = {'pool-e3': _outcome(ok=False, error_code='timeout',
                                        exit_code=1, reply_text='', duration_ms=7),
                    'pool-e2': _outcome()}
        with mock.patch.object(dispatch_command, 'issue_bound_stop_proof',
                               side_effect=stop_proof):
            code, receipt, select_mock, run_mock = self._run(
                select_effect=select_effect,
                run_effect=self._runner_by_pool(outcomes))

        self.assertEqual(code, 0)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertEqual(select_mock.call_count, 2)
        self.assertEqual(run_mock.call_count, 2)
        trace = receipt['escalation_trace']
        self.assertEqual([row['attempt_index'] for row in trace], [1, 2])
        self.assertEqual([row['role'] for row in trace], ['EXEC-E3', 'EXEC-E2'])
        self.assertEqual([row['status'] for row in trace], ['failed', 'ok'])
        self.assertEqual(trace[0]['error_code'], 'timeout')

        records, corrupt = load_dispatch_telemetry(self.root)
        self.assertEqual(corrupt, 0)
        self.assertEqual(len(records), 2)
        self.assertEqual({row['dispatch_id'] for row in records},
                         {receipt['dispatch_id']})
        first, second = records
        self.assertEqual((first['attempt_index'], first['role'], first['ok'],
                          first['timed_out'], first['escalated']),
                         (1, 'EXEC-E3', False, True, False))
        self.assertEqual((second['attempt_index'], second['role'], second['ok'],
                          second['escalated'], second['initial_role']),
                         (2, 'EXEC-E2', True, True, 'EXEC-E3'))

        doc = load_project_capability_matrix(self.root)
        key = encode_model_key('pool-e3', 'model-e3')
        self.assertEqual(doc['model_cooldowns'][key]['cooldown_reason'], 'timeout')
        self.assertIn(('pool-e3', 'model-e3'),
                      load_project_active_cooldowns(self.root, now_ts=_NOW + 1))

    def test_preflight_hold_on_e3_escalates_to_e2(self):
        seat = _seat('EXEC-E2', 'pool-e2', 'model-e2')
        calls = []

        def select_effect(*a, **k):
            calls.append(k.get('exec_roles'))
            if len(calls) == 1:
                return _selection(hold={'code': 'quota_exhausted'})
            return _selection([seat])

        code, receipt, select_mock, run_mock = self._run(
            select_effect=select_effect,
            run_effect=self._runner_by_pool({}))

        self.assertEqual(code, 0)
        self.assertEqual(select_mock.call_count, 2)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(calls, [('EXEC-E3',), ('EXEC-E2',)])
        trace = receipt['escalation_trace']
        self.assertEqual(trace[0], {'attempt_index': 1, 'role': 'EXEC-E3',
                                    'status': 'hold_escalated',
                                    'reason': 'quota_exhausted'})
        self.assertEqual((trace[1]['attempt_index'], trace[1]['role'],
                          trace[1]['status']), (2, 'EXEC-E2', 'ok'))
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]['attempt_index'], records[0]['escalated']),
                         (2, True))

    def test_explicit_role_without_auto_escalate_does_not_escalate(self):
        seat = _seat('EXEC-E3', 'pool-e3', 'model-e3')
        code, receipt, select_mock, _ = self._run(
            exec_roles='EXEC-E3',
            select_effect=lambda *a, **k: _selection([seat]),
            run_effect=self._runner_by_pool({
                'pool-e3': _outcome(ok=False, error_code='execution_failed',
                                    exit_code=1, reply_text='', duration_ms=3)}))

        self.assertEqual(code, 2)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertEqual(select_mock.call_count, 1)
        plan = receipt['complexity_routing']
        self.assertEqual((plan['mode'], plan['auto_escalate'],
                          plan['classification']), ('explicit', False, None))
        self.assertEqual(receipt['escalation_trace'], [{
            'attempt_index': 1, 'role': 'EXEC-E3', 'pool': 'pool-e3',
            'model': 'model-e3', 'origin_family': None, 'status': 'failed',
            'error_code': 'execution_failed', 'duration_ms': 3,
            'stop_proof_status': None}])
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]['ok'], records[0]['timed_out'],
                          records[0]['escalated']), (False, False, False))


if __name__ == '__main__':
    unittest.main()
