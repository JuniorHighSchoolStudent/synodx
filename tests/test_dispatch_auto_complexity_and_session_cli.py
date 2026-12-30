"""WP-C3A E2E tests: auto routing, stop-proof gates, usage/cost and session CLI."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli, dispatch_command
from synodx.orchestration.dispatch import dispatch_plan_draft
from synodx.runtime.evidence.capability_evidence_ledger import mark_stale, record_evidence
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, resolve_dispatch_telemetry_path
from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest, load_effective_config
from synodx.interfaces.governance.dispatch_governance_gate import _receipt_tainted
from synodx.orchestration.dispatch.dispatch_prompt import load_task_prompt
from synodx.telemetry.watchdog.mobile_task_executor_process import load_registered_attempt_launch, register_attempt_launch, resolve_attempt_launch_path
from synodx.orchestration.mobile.mobile_task_turn_store import get_task_turn, list_task_turns
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.telemetry.watchdog.process_tree_stop_proof import issue_bound_stop_proof
from synodx.policy.lifecycle.semantic_checkpoint_policy import build_checkpoint_handoff_envelope, normalize_semantic_checkpoint
from synodx.orchestration.sessions.session_rotation_coordinator import SessionRotationError, plan_and_commit_session_rotation
from synodx.storage.ledgers.store_cost_quota_ledger import read_quota_ledger_summary
from synodx.storage.ledgers.store_semantic_checkpoints import commit_rotation_intent, freeze_execution_anchor, list_pending_rotation_intents, read_execution_anchor, read_rotation_intent, record_semantic_checkpoint
from synodx.storage.ledgers.store_session_thread_ledger import empty_session_ledger, load_session_ledger, save_session_ledger
from tests.test_dispatch_command import (
    make_project, seed_evidence, write_quota_evidence,
)
from tests.test_s6_dispatch_gate_and_carry import (
    _baseline, _receipt, _save_receipt, _verify,
)

_NOW = 12345
_TASK = '请实现功能并总结变更。'


def _probe_script(counter_path):
    return (
        'import re, sys\n'
        'prompt = sys.stdin.buffer.read().decode("utf-8")\n'
        'match = re.search(r"PROBE-ARTIFACT:(\\S+)", prompt)\n'
        'if match:\n'
        '    open(match.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
        f'open({str(counter_path)!r}, "a", encoding="utf-8").write("x")\n'
        'sys.stdout.write("PROBE-OK")\n'
    )


def _outcome(*, ok=True, error_code=None, exit_code=0, reply_text='done',
             duration_ms=5, stdout=None, process_spawned=True):
    return {'ok': ok, 'exit_code': exit_code, 'error_code': error_code,
            'duration_ms': duration_ms, 'stderr_excerpt': '',
            'reply_text': reply_text,
            'stdout': reply_text if stdout is None else stdout,
            'stderr': '', 'process_spawned': process_spawned}


def _seat(role, pool, model, family=None):
    return {'role': role, 'pool': pool, 'model': model, 'family': family}


def _selection(seats=(), *, audit=(), hold=None, diagnostics=None):
    body = {'retests': [], 'gate_summary': {'deselected': [], 'disabled_pools': []},
            'skipped': {}, 'cost_routing': None,
            'selection_diagnostics': diagnostics or {'filtered_out': []}}
    if hold is not None:
        return {**body, 'ok': False, 'hold': hold}
    return {**body, 'ok': True, 'exec_seats': list(seats),
            'audit_seats': list(audit), 'allocation': {}}


def _runner_by_pool(outcomes):
    def run(runnable, prompt, root, evidence_policy=None, **kwargs):
        return outcomes.get(runnable.get('pool'), _outcome())
    return run


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding='utf-8')
    return path


def _dead_pid():
    from synodx.telemetry.watchdog.watchdog_runtime_telemetry import is_pid_alive
    for candidate in range(999_999_996, 999_999_000, -4):
        if not is_pid_alive(candidate):
            return candidate
    proc = subprocess.Popen([sys.executable, '-c', 'pass'])
    proc.wait(timeout=30)
    return proc.pid


def _anchor_payload(anchor_id='ea-1', *, project_id='project-1', roster=None):
    return {
        'schema': 'execution-anchor/1', 'anchor_id': anchor_id,
        'project_id': project_id, 'plan_id': 'plan-1',
        'plan_sha256': 'a' * 64, 'base_commit': 'b' * 40,
        'goal_digest': 'goal-1', 'plan_anchor_digest': 'd' * 64,
        'plan_receipt_digest': 'r' * 64,
        'write_set': ['synodx/interfaces/governance/sample.py'],
        'execution_roster_intent': roster, 'superseded_by': None,
    }


def _checkpoint_payload(anchor, checkpoint_id='cp-1', *, session_id='sess-old',
                        workspace_head='c' * 40, attempt_id=None):
    raw = {
        'checkpoint_id': checkpoint_id, 'anchor_id': anchor['anchor_id'],
        'execution_anchor_digest': anchor['execution_anchor_digest'],
        'session_id': session_id, 'workspace_head': workspace_head,
        'verified_at': 1000, 'satisfied_criteria': [], 'open_gaps': [],
        'open_findings': [], 'failed_fingerprints': [],
        'next_recommended_action': 'continue implementation',
        'roster_utilization': {}, 'supersedes_checkpoint_id': None,
    }
    if attempt_id is not None:
        raw['attempt_id'] = attempt_id
    return raw


def _stop_proof(attempt_id='attempt-1', *, lease_epoch=7, worktree=''):
    return {'qualified_stop_proven': True, 'checked_count': 1,
            'attempt_id': attempt_id, 'owner_pid': 4321,
            'lease_epoch': lease_epoch, 'worktree_path': str(worktree),
            'reason': 'verified_stopped', 'unproven_pids': []}


def _native_envelope(anchor, checkpoint):
    """原生有界 envelope：真实同会话 checkpoint 经规范化策略生成。"""
    return build_checkpoint_handoff_envelope(
        anchor, normalize_semantic_checkpoint(checkpoint))


def _write_session_ledger(path, sessions):
    payload = empty_session_ledger()
    for session_id, overrides in sessions.items():
        row = {'session_id': session_id, 'project_id': 'project-1',
               'pool': 'pool-a', 'model': 'model-a',
               'permission_set': 'full_write', 'revision': 'rev-1',
               'native_session_id': f'native-{session_id}',
               'registered_at': 100, 'status': 'active'}
        row.update(overrides)
        payload['sessions'][session_id] = row
    save_session_ledger(path, payload)
    return payload


def _task_with_write_set(*paths, extra_lines=""):
    bullets = "\n".join(f"- `{path}`" for path in paths)
    return f"# Strict task\n{extra_lines}## Exclusive Write Set\n{bullets}\n"


def _write_trellis_task(root, task_id, packages, task_text=None):
    task_dir = root / '.trellis' / 'tasks' / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / 'prd.md').write_text('# PRD\n', encoding='utf-8')
    lines = ''.join(
        (item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))
        + '\n' for item in packages)
    (task_dir / 'implement.jsonl').write_text(lines, encoding='utf-8')
    if task_text is not None:
        (root / 'task.md').write_text(task_text, encoding='utf-8')
    return task_dir / 'implement.jsonl'


def _strict_package(wp_id, trait='adapter_integration', depends_on=(),
                    write_set=None, **extra):
    body = {
        'wp_id': wp_id,
        'task_trait': trait,
        'depends_on': list(depends_on),
        'write_set': list(write_set if write_set is not None
                          else ['synodx/low.py']),
    }
    body.update(extra)
    return body


def _write_escalation_project(root, *, e3_unsupported=False):
    (root / '.git').mkdir(parents=True, exist_ok=True)
    from tests._owner_auth_helper import write_active_test_config
    write_active_test_config(root)
    (root / 'task.md').write_text(_TASK, encoding='utf-8')
    e3 = {'pool': 'pool-e3', 'model_id': 'model-e3', 'modes': ['work'],
          'argv_template': [sys.executable, '-c', 'pass']}
    if e3_unsupported:
        e3['non_interactive'] = 'unsupported'
    e2 = {'pool': 'pool-e2', 'model_id': 'model-e2', 'modes': ['work'],
          'argv_template': [sys.executable, '-c', 'pass']}
    return _write_json(root / 'executors.json', {'executors': [e3, e2]})


class DispatchAndSessionCliE2ETests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.fake_home = self.root / '_isolated_home'
        self.fake_home.mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(os.environ, {
            'HOME': str(self.fake_home),
            'USERPROFILE': str(self.fake_home),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.parser = argparse.ArgumentParser()
        dispatch_command.register_dispatch_subcommand(
            self.parser.add_subparsers(dest='command', required=True))
        self.cli_parser = cli.parser()

    def _run_dispatch(self, root, *extra, exec_roles=None, task_file=None,
                      executors=None, select_effect=None, run_effect=None,
                      real_runner=False):
        discovered = root / '.git' / 'synodx' / 'discovered-models.json'
        models = []
        if discovered.is_file():
            models = json.loads(discovered.read_text(encoding='utf-8')).get(
                'models', [])
        path = Path(task_file) if task_file is not None else root / 'task.md'
        if task_file is None and not path.exists():
            root.mkdir(parents=True, exist_ok=True)
            path.write_text(_TASK, encoding='utf-8')
        argv = ['dispatch', '--task-file', str(path),
                '--project-root', str(root), '--now-ts', str(_NOW),
                '--audit-roles', '']
        if exec_roles is not None:
            argv += ['--exec-roles', exec_roles]
        if executors is not None:
            argv += ['--executors', str(executors)]
        argv += list(extra)
        args = self.parser.parse_args(argv)
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                dispatch_command, 'run_control_center_scan',
                return_value={'models': models}))
            select_mock = None
            if select_effect is not None:
                select_mock = stack.enter_context(mock.patch.object(
                    dispatch_command, 'select_seats', side_effect=select_effect))
            run_mock = None
            if not real_runner:
                if run_effect is not None:
                    run_mock = stack.enter_context(mock.patch.object(
                        dispatch_command, 'run_declarative_executor',
                        side_effect=run_effect))
                else:
                    run_mock = stack.enter_context(mock.patch.object(
                        dispatch_command, 'run_declarative_executor',
                        return_value=_outcome()))
            with contextlib.redirect_stdout(output):
                code = dispatch_command.execute_dispatch_subcommand(args)
        return code, json.loads(output.getvalue()), select_mock, run_mock

    def _write_telemetry(self, root, anchor_id):
        path = resolve_dispatch_telemetry_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [
            {'dispatch_id': 'd-exec-1', 'ts': 100, 'project_id': 'proj-drift',
             'anchor_id': anchor_id, 'pool': 'pool-exec',
             'model_id': 'model-exec', 'status': 'ok'},
            {'dispatch_id': 'h-old-1', 'ts': 200, 'project_id': 'proj-drift',
             'anchor_id': anchor_id, 'pool': 'pool-r0',
             'model_id': 'model-r0', 'status': 'hold'},
            {'dispatch_id': 'h-old-2', 'ts': 201, 'project_id': 'proj-drift',
             'anchor_id': anchor_id, 'pool': 'pool-r0',
             'model_id': 'model-r0', 'hold': {'code': 'quorum_hold'}},
        ]
        path.write_text(''.join(json.dumps(row) + '\n' for row in records),
                        encoding='utf-8')

    def _run_session_cli(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.execute(self.cli_parser.parse_args(list(argv)))
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def test_drift_20261218_default_auto_routes_simple_to_e3_and_emits_scheduling_decision(self):
        root = self.root / 'drift'
        config = {'project_id': 'proj-drift',
                  'pool_preferred_models': {'pool-r0': ['model-r0']},
                  'model_credit_multipliers': {'model-r0': 0.0}}
        make_project(root, exec_tier='tier_e3', project_config=config)
        seed_evidence(root)
        quota = write_quota_evidence(root)
        owner = freeze_execution_anchor(root, _anchor_payload(
            'ea-owner', project_id='proj-drift',
            roster={'declared_by': 'owner',
                    'preferred_profiles': ['pool-r0:model-r0']}))
        self._write_telemetry(root, owner['anchor_id'])
        code, receipt, _, _ = self._run_dispatch(
            root, '--quota-evidence', quota, '--anchor-id', owner['anchor_id'])
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['exec_roles'], ['EXEC-E3'])
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E3')
        self.assertEqual(receipt['seats']['execution'][0]['pool'], 'pool-exec')
        self.assertEqual(receipt['anchor_id'], owner['anchor_id'])
        self.assertEqual(receipt['execution_anchor_digest'],
                         owner['execution_anchor_digest'])
        decision = receipt['scheduling_decision']
        self.assertEqual(decision['schema'], 'dispatch-scheduling-decision/1')
        self.assertEqual(decision['why'], 'selected')
        alerts = decision['roster_drift_alerts']
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]['code'], alerts[0]['model']),
                         ('preferred_roster_underutilized', 'model-r0'))
        window = decision['utilization_window']
        self.assertEqual(window['hold_or_nondispatched_excluded'], 2)
        self.assertEqual(window['unique_executed_dispatches'], 1)
        self.assertEqual(window['window_dispatches'], 1)

        operator = freeze_execution_anchor(root, _anchor_payload(
            'ea-operator', project_id='proj-drift',
            roster={'declared_by': 'operator',
                    'preferred_profiles': ['pool-r0:model-r0']}))
        self._write_telemetry(root, operator['anchor_id'])
        code, receipt, _, _ = self._run_dispatch(
            root, '--quota-evidence', quota, '--anchor-id', operator['anchor_id'])
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['scheduling_decision']['roster_drift_alerts'], [])
        self.assertTrue(all(row['declared_by'] != 'owner'
                            for row in receipt['scheduling_decision'][
                                'skipped_preferred_models']))

        code, held, _, _ = self._run_dispatch(
            root, '--no-auto-escalate', '--exec-roles', 'auto')
        self.assertEqual(code, 1, held)
        self.assertEqual(held['status'], 'hold')
        held_decision = held['scheduling_decision']
        self.assertEqual(held_decision['schema'], 'dispatch-scheduling-decision/1')
        self.assertEqual(held_decision['why'], f"hold:{held['hold']['code']}")

        invalid_args = self.parser.parse_args([
            'dispatch', '--task-file', str(root / 'missing.md'),
            '--project-root', str(root), '--now-ts', str(_NOW)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            invalid_code = dispatch_command.execute_dispatch_subcommand(invalid_args)
        invalid = json.loads(output.getvalue())
        self.assertEqual(invalid_code, 2)
        self.assertEqual(invalid['status'], 'invalid_dispatch_request')
        invalid_decision = invalid['scheduling_decision']
        self.assertEqual(invalid_decision['schema'],
                         'dispatch-scheduling-decision/1')
        self.assertEqual(invalid_decision['why'], 'invalid_dispatch_request')

    def test_multi_escalation_accumulates_tainted_families_and_gate_enforces(self):
        root = self.root / 'multi-taint'
        _write_escalation_project(root)
        steps = [_seat('EXEC-E3', 'pool-e3', 'model-e3', 'family-a'),
                 _seat('EXEC-E2', 'pool-e2', 'model-e2', 'family-b')]
        calls = []

        def select_effect(*args, **kwargs):
            calls.append(dict(kwargs))
            return _selection([steps.pop(0)])

        outcomes = {
            'pool-e3': _outcome(ok=False, error_code='timeout', exit_code=1,
                                reply_text='', duration_ms=7),
            'pool-e2': _outcome(),
        }

        def proof(project_root, attempt_id, **kwargs):
            return _stop_proof(attempt_id, lease_epoch=None,
                               worktree=project_root)

        with mock.patch.object(dispatch_command, 'issue_bound_stop_proof',
                               side_effect=proof):
            code, receipt, select_mock, _ = self._run_dispatch(
                root, '--author-family', 'fam-author',
                executors=root / 'executors.json',
                select_effect=select_effect,
                run_effect=_runner_by_pool(outcomes))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(select_mock.call_count, 2)
        self.assertEqual(calls[0]['author_families'], {'fam-author'})
        self.assertEqual(calls[1]['author_families'],
                         {'fam-author', 'family-a'})
        trace = receipt['escalation_trace']
        self.assertEqual([row['origin_family'] for row in trace],
                         ['family-a', 'family-b'])
        self.assertEqual(receipt['cumulative_exec_families'],
                         ['family-a', 'family-b'])
        self.assertEqual(receipt['effective_tainted_families'],
                         ['fam-author', 'family-a', 'family-b'])
        tainted = _receipt_tainted(receipt)
        self.assertIn('family-a', tainted)
        self.assertIn('family-b', tainted)

        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            gate_receipt = _receipt(fx)
            gate_receipt['escalation_trace'] = [
                {'attempt_index': 1, 'role': 'EXEC-E3', 'status': 'failed',
                 'origin_family': 'family-a'},
                {'attempt_index': 2, 'role': 'EXEC-E2', 'status': 'ok',
                 'origin_family': 'family-b'},
            ]
            _save_receipt(fx, gate_receipt)
            expected_taint = sorted({'fam-exec', 'family-a', 'family-b'})
            ok = _verify(fx, cumulative_tainted_families=expected_taint)
            self.assertTrue(ok['ok'], ok['violations'])
            tampered = dict(gate_receipt)
            tampered['escalation_trace'] = [
                gate_receipt['escalation_trace'][0],
                {**gate_receipt['escalation_trace'][1],
                 'origin_family': 'fam-1'},
            ]
            _save_receipt(fx, tampered)
            rejected = _verify(fx, cumulative_tainted_families=expected_taint)
            self.assertFalse(rejected['ok'])
            codes = {item.get('code') for item in rejected['violations']}
            self.assertTrue({'tainted_audit_family',
                             'tainted_families_mismatch'} & codes)

    def test_stop_proof_blocks_post_launch_escalation_but_allows_not_started(self):
        proof_cases = [
            ('empty', {}),
            ('missing_launch', {
                'schema': 'bound-stop-proof/1', 'attempt_id': 'ignored',
                'qualified_stop_proven': False, 'checked_count': 0,
                'reason': 'launch_record_missing', 'unproven_pids': []}),
            ('forged_dead_pid', {
                'schema': 'bound-stop-proof/1', 'attempt_id': 'ignored',
                'qualified_stop_proven': True, 'checked_count': 0,
                'owner_pid': 4321, 'reason': 'verified_stopped',
                'unproven_pids': []}),
        ]
        for label, returned_proof in proof_cases:
            with self.subTest(case=label):
                root = self.root / f'block-{label}'
                _write_escalation_project(root)
                steps = [_seat('EXEC-E3', 'pool-e3', 'model-e3', 'family-e3'),
                         _seat('EXEC-E2', 'pool-e2', 'model-e2', 'family-e2')]
                outcomes = {
                    'pool-e3': _outcome(ok=False, error_code='timeout',
                                        exit_code=1, reply_text='',
                                        duration_ms=7),
                    'pool-e2': _outcome(),
                }
                with mock.patch.object(
                        dispatch_command, 'issue_bound_stop_proof',
                        return_value=returned_proof):
                    code, receipt, select_mock, run_mock = self._run_dispatch(
                        root, executors=root / 'executors.json',
                        select_effect=lambda *a, **k: _selection([steps.pop(0)]),
                        run_effect=_runner_by_pool(outcomes))
                self.assertEqual(code, 2, receipt)
                self.assertEqual(receipt['escalation_blocked_reason'],
                                 'stop_proof_unproven')
                self.assertEqual(receipt['stop_proof'], returned_proof)
                self.assertEqual(select_mock.call_count, 1)
                self.assertEqual(run_mock.call_count, 1)
                trace = receipt['escalation_trace'][0]
                self.assertEqual(trace['stop_proof_status'], 'unproven')
                self.assertEqual(trace['stop_proof'], returned_proof)
                self.assertEqual(receipt['scheduling_decision']['schema'],
                                 'dispatch-scheduling-decision/1')

        root = self.root / 'not-started-spawn'
        _write_escalation_project(root)
        steps = [_seat('EXEC-E3', 'pool-e3', 'model-e3', 'family-e3'),
                 _seat('EXEC-E2', 'pool-e2', 'model-e2', 'family-e2')]
        outcomes = {
            'pool-e3': _outcome(ok=False, error_code='timeout', exit_code=1,
                                reply_text='', process_spawned=False),
            'pool-e2': _outcome(),
        }
        with mock.patch.object(dispatch_command, 'issue_bound_stop_proof',
                               side_effect=AssertionError('must not be called')):
            code, receipt, select_mock, run_mock = self._run_dispatch(
                root, executors=root / 'executors.json',
                select_effect=lambda *a, **k: _selection([steps.pop(0)]),
                run_effect=_runner_by_pool(outcomes))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(select_mock.call_count, 2)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(receipt['escalation_trace'][0]['stop_proof_status'],
                         'not_started')
        self.assertEqual(receipt['escalation_trace'][1]['status'], 'ok')

        root = self.root / 'not-started-unsupported'
        executors = _write_escalation_project(root, e3_unsupported=True)
        steps = [_seat('EXEC-E3', 'pool-e3', 'model-e3', 'family-e3'),
                 _seat('EXEC-E2', 'pool-e2', 'model-e2', 'family-e2')]
        with mock.patch.object(dispatch_command, 'issue_bound_stop_proof',
                               side_effect=AssertionError('must not be called')):
            code, receipt, select_mock, run_mock = self._run_dispatch(
                root, executors=executors,
                select_effect=lambda *a, **k: _selection([steps.pop(0)]),
                run_effect=_runner_by_pool({'pool-e2': _outcome()}))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(select_mock.call_count, 2)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(receipt['escalation_trace'][0]['status'], 'failed')
        self.assertEqual(receipt['escalation_trace'][0]['stop_proof_status'],
                         'not_started')
        self.assertEqual(receipt['escalation_trace'][1]['status'], 'ok')

    def test_anchor_id_fail_closed_and_usage_cost_policy_degradation(self):
        root = self.root / 'anchor-usage'
        make_project(root, exec_tier='tier_e3',
                     project_config={'project_id': 'project-1'})
        seed_evidence(root)
        quota = write_quota_evidence(root)
        first = freeze_execution_anchor(root, _anchor_payload('ea-old'))
        second = freeze_execution_anchor(root, _anchor_payload('ea-active'))
        self.assertEqual(read_execution_anchor(root, 'ea-old')['superseded_by'],
                         second['anchor_id'])

        code, missing, _, _ = self._run_dispatch(
            root, '--quota-evidence', quota, '--anchor-id', 'ea-missing')
        self.assertEqual(code, 1, missing)
        self.assertEqual(missing['status'], 'hold')
        self.assertEqual(missing['hold']['code'], 'execution_anchor_not_found')
        self.assertEqual(missing['scheduling_decision']['why'],
                         'hold:execution_anchor_not_found')
        self.assertEqual(missing['scheduling_decision']['schema'],
                         'dispatch-scheduling-decision/1')

        code, superseded, _, _ = self._run_dispatch(
            root, '--quota-evidence', quota, '--anchor-id', first['anchor_id'])
        self.assertEqual(code, 1, superseded)
        self.assertEqual(superseded['status'], 'hold')
        self.assertEqual(superseded['hold']['code'],
                         'execution_anchor_superseded')
        self.assertEqual(superseded['scheduling_decision']['why'],
                         'hold:execution_anchor_superseded')

        runtime_dir = resolve_project_runtime_dir(root)
        usage_stdout = json.dumps({'usage': {
            'input_tokens': 1000000, 'output_tokens': 500000,
            'total_tokens': 1500000}})
        policy = {
            'schema': 'cost-quota-policy/1',
            'model_pricing_table': {
                'pool-exec:model-exec': {'input_per_1m_usd': 2.0,
                                         'output_per_1m_usd': 4.0}},
            'pool_quota_policies': {
                'pool-exec': {'period_limit': 100.0, 'period_unit': 'usd',
                              'reserve_flagship_threshold': 0.1,
                              'account_id': 'acct-usage'}},
        }
        policy_path = runtime_dir / 'cost-quota-policy.json'
        _write_json(policy_path, policy)
        code, receipt, _, _ = self._run_dispatch(
            root, '--quota-evidence', quota,
            '--anchor-id', second['anchor_id'],
            run_effect=_runner_by_pool({
                'pool-exec': _outcome(stdout=usage_stdout)}))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['anchor_id'], second['anchor_id'])
        self.assertEqual(receipt['execution_anchor_digest'],
                         second['execution_anchor_digest'])
        self.assertEqual(receipt['token_usage']['usage_source'],
                         'runtime_reported')
        self.assertEqual(receipt['token_usage']['total_tokens'], 1500000)
        self.assertEqual(receipt['cost_estimate']['cost_source'], 'pricing_table')
        self.assertEqual(receipt['cost_estimate']['cost_usd'], 4.0)
        decision = receipt['scheduling_decision']
        self.assertEqual(decision['cost_quota_policy_source'], 'project_runtime')
        self.assertIsNotNone(decision['cost_quota_policy_digest'])
        summary = read_quota_ledger_summary(root)
        self.assertEqual(summary['pools']['pool-exec']['consumed'], 4.0)

        degraded = self.root / 'degraded-policy'
        make_project(degraded, exec_tier='tier_e3',
                     project_config={'project_id': 'degraded'})
        seed_evidence(degraded)
        degraded_quota = write_quota_evidence(degraded)
        code, receipt, _, _ = self._run_dispatch(
            degraded, '--quota-evidence', degraded_quota,
            '--anchor-id', 'missing-not-used',
            run_effect=_runner_by_pool({
                'pool-exec': _outcome(stdout=usage_stdout)}))
        self.assertEqual(code, 1, receipt)
        code, receipt, _, _ = self._run_dispatch(
            degraded, '--quota-evidence', degraded_quota,
            run_effect=_runner_by_pool({
                'pool-exec': _outcome(stdout=usage_stdout)}))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['token_usage']['usage_source'],
                         'runtime_reported')
        self.assertEqual(receipt['cost_estimate']['cost_source'], 'unknown')
        self.assertIsNone(receipt['cost_estimate']['cost_usd'])
        self.assertEqual(
            receipt['scheduling_decision']['cost_quota_policy_source'],
            'missing')
        self.assertIsNone(
            receipt['scheduling_decision']['cost_quota_policy_digest'])
        self.assertFalse(
            (resolve_project_runtime_dir(degraded)
             / 'cost-quota-ledger.json').exists())

    def test_real_dispatch_registers_launch_and_bound_stop_proof_escalates(self):
        root = self.root / 'real-b1'
        (root / '.git').mkdir(parents=True, exist_ok=True)
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(root)
        (root / 'task.md').write_text(_TASK, encoding='utf-8')
        e3 = root / 'e3.py'
        e3.write_text(
            "import sys\nsys.stdin.read()\nsys.stderr.write('boom')\nsys.exit(1)\n",
            encoding='utf-8')
        e2 = root / 'e2.py'
        e2.write_text("import sys\nsys.stdin.read()\nprint('done')\n", encoding='utf-8')
        executors = _write_json(root / 'executors.json', {'executors': [
            {'pool': 'pool-e3', 'model_id': 'model-e3', 'modes': ['work'],
             'argv_template': [sys.executable, str(e3)], 'stdin_mode': 'prompt'},
            {'pool': 'pool-e2', 'model_id': 'model-e2', 'modes': ['work'],
             'argv_template': [sys.executable, str(e2)], 'stdin_mode': 'prompt'},
        ]})
        steps = [_seat('EXEC-E3', 'pool-e3', 'model-e3', 'family-e3'),
                 _seat('EXEC-E2', 'pool-e2', 'model-e2', 'family-e2')]
        code, receipt, select_mock, _ = self._run_dispatch(
            root, executors=executors,
            select_effect=lambda *a, **k: _selection([steps.pop(0)]),
            real_runner=True)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(select_mock.call_count, 2)
        trace = receipt['escalation_trace']
        self.assertEqual([row['role'] for row in trace], ['EXEC-E3', 'EXEC-E2'])
        self.assertEqual(trace[0]['stop_proof_status'], 'proven')
        self.assertEqual(trace[1]['status'], 'ok')
        attempt_id = receipt['dispatch_id'] + ':a1'
        launch_path = resolve_attempt_launch_path(root, attempt_id)
        self.assertTrue(launch_path.is_file(), launch_path)
        self.assertEqual(launch_path.parent.name, 'active-attempts')
        record = load_registered_attempt_launch(root, attempt_id)
        self.assertIsNotNone(record)
        self.assertGreater(record['owner_pid'], 0)
        self.assertEqual(Path(record['worktree_path']).resolve(), root.resolve())

    def test_rotate_spec_rejects_forged_stop_proof_until_launch_registered(self):
        root = self.root / 'rotate-b2'
        root.mkdir(parents=True, exist_ok=True)
        ledger = root / 'session-ledger.json'
        _write_session_ledger(ledger, {'sess-b2': {}})
        anchor = freeze_execution_anchor(root, _anchor_payload('ea-b2'))
        forged_spec = _write_json(root / 'rotate-forged.json', {
            'old_session_id': 'sess-b2', 'anchor_id': anchor['anchor_id'],
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-b2', session_id='sess-b2', attempt_id='att-b2'),
            'new_permission_set': 'readonly', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-b2',
            'stop_proof': _stop_proof('att-b2', lease_epoch=7, worktree=root),
        })
        code, failed = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(forged_spec))
        self.assertEqual((code, failed['schema'], failed['code']),
                         (2, 'session-cli-error/1', 'stop_proof_unproven'))
        self.assertEqual(
            load_session_ledger(ledger)['sessions']['sess-b2']['status'], 'active')
        unbound_spec = _write_json(root / 'rotate-unbound.json', {
            'old_session_id': 'sess-b2', 'anchor_id': anchor['anchor_id'],
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-b2-unbound', session_id='sess-b2'),
            'new_permission_set': 'readonly', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-b2-unbound',
            'stop_proof': _stop_proof('att-forged-only', lease_epoch=7, worktree=root),
        })
        code, unbound = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(unbound_spec))
        self.assertEqual((code, unbound['code']), (2, 'stop_proof_unproven'))
        dead = _dead_pid()
        register_attempt_launch(
            root, attempt_id='att-b2', owner_pid=dead, create_time_ns=123456,
            worktree_path=str(root), lease_epoch=7)
        code, rotated = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(forged_spec))
        self.assertEqual(code, 0, rotated)
        self.assertEqual((rotated['rotation_id'], rotated['stage']),
                         ('rot-b2', 'completed'))
        self.assertEqual(
            load_session_ledger(ledger)['sessions']['sess-b2']['status'], 'superseded')

    def _register_b2_pair_attempts(self, root, *, old_session_id, other_session_id):
        dead = _dead_pid()
        live = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(lambda: (live.kill(), live.wait(timeout=10)))
        register_attempt_launch(
            root, attempt_id='att-a', owner_pid=dead, create_time_ns=123456,
            worktree_path=str(root), lease_epoch=7, session_id=other_session_id)
        register_attempt_launch(
            root, attempt_id='att-b', owner_pid=live.pid, create_time_ns=654321,
            worktree_path=str(root), lease_epoch=7, session_id=old_session_id)
        return live

    def test_rotate_spec_rejects_conflicting_top_and_checkpoint_attempt_ids(self):
        root = self.root / 'rotate-b2-attempt-mismatch'
        root.mkdir(parents=True, exist_ok=True)
        ledger = root / 'session-ledger.json'
        old_session_id = 'sess-b2-mismatch'
        _write_session_ledger(ledger, {old_session_id: {}})
        anchor = freeze_execution_anchor(root, _anchor_payload('ea-b2-mismatch'))
        self._register_b2_pair_attempts(
            root, old_session_id=old_session_id, other_session_id='sess-other')
        spec = _write_json(root / 'rotate-mismatch.json', {
            'old_session_id': old_session_id, 'anchor_id': anchor['anchor_id'],
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-mismatch', session_id=old_session_id, attempt_id='att-b'),
            'attempt_id': 'att-a',
            'new_permission_set': 'readonly', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-b2-mismatch',
        })
        code, failed = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(spec))
        self.assertNotEqual(code, 0)
        self.assertEqual(failed['code'], 'attempt_id_mismatch')
        self.assertEqual(
            load_session_ledger(ledger)['sessions'][old_session_id]['status'], 'active')
        self.assertEqual(list_pending_rotation_intents(root), [])
        self.assertIsNone(read_rotation_intent(root, 'rot-b2-mismatch'))

    def test_rotate_spec_rejects_stop_proof_bound_to_other_session(self):
        root = self.root / 'rotate-b2-session-mismatch'
        root.mkdir(parents=True, exist_ok=True)
        ledger = root / 'session-ledger.json'
        old_session_id = 'sess-b2-bound'
        _write_session_ledger(ledger, {old_session_id: {}})
        anchor = freeze_execution_anchor(root, _anchor_payload('ea-b2-bound'))
        self._register_b2_pair_attempts(
            root, old_session_id=old_session_id, other_session_id='sess-other')
        spec = _write_json(root / 'rotate-session-mismatch.json', {
            'old_session_id': old_session_id, 'anchor_id': anchor['anchor_id'],
            'attempt_id': 'att-a',
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-session-mismatch', session_id=old_session_id),
            'new_permission_set': 'readonly', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-b2-session-mismatch',
        })
        code, failed = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(spec))
        self.assertNotEqual(code, 0)
        self.assertEqual(failed['code'], 'stop_proof_unproven')
        self.assertEqual(
            load_session_ledger(ledger)['sessions'][old_session_id]['status'], 'active')
        self.assertEqual(list_pending_rotation_intents(root), [])
        self.assertIsNone(read_rotation_intent(root, 'rot-b2-session-mismatch'))

    def test_cli_recover_refuses_to_overwrite_newer_rotation(self):
        root = self.root / 'recover-b2'
        root.mkdir(parents=True, exist_ok=True)
        ledger = root / 'session-ledger.json'
        _write_session_ledger(ledger, {'sess-r': {}})
        anchor = freeze_execution_anchor(root, _anchor_payload('ea-r'))
        dead = _dead_pid()
        register_attempt_launch(
            root, attempt_id='att-r', owner_pid=dead, create_time_ns=123456,
            worktree_path=str(root), lease_epoch=7)
        abort_spec = _write_json(root / 'abort.json', {
            'old_session_id': 'sess-r', 'anchor_id': anchor['anchor_id'],
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-r-abort', session_id='sess-r', attempt_id='att-r'),
            'new_permission_set': 'readonly', 'expected_head': 'e' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-r-abort',
        })
        code, aborted = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(abort_spec))
        self.assertEqual((code, aborted['stage']), (0, 'aborted_conflict'))
        newer_spec = _write_json(root / 'newer.json', {
            'old_session_id': 'sess-r', 'anchor_id': anchor['anchor_id'],
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-r-new', session_id='sess-r', attempt_id='att-r'),
            'new_permission_set': 'readonly', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-r-newer',
        })
        code, newer = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(newer_spec))
        self.assertEqual((code, newer['stage']), (0, 'completed'))
        sessions = load_session_ledger(ledger)['sessions']
        newer_id = sessions['sess-r']['superseded_by']
        self.assertTrue(newer_id.startswith('rot-'))
        code, refused = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--recover', 'rot-r-abort')
        self.assertEqual((code, refused['code']),
                         (2, 'old_session_superseded_by_another_rotation'))
        sessions = load_session_ledger(ledger)['sessions']
        self.assertEqual(sessions['sess-r']['status'], 'superseded')
        self.assertEqual(sessions['sess-r']['superseded_by'], newer_id)
        self.assertIn(newer_id, sessions)

    def _checkpoint_cli_flow(self, root):
        anchor_file = _write_json(root / 'anchor.json', _anchor_payload(
            'ea-cli', roster={'declared_by': 'owner',
                              'preferred_profiles': ['p:model-a']}))
        code, anchor = self._run_session_cli(
            'session', 'checkpoint', '--project', str(root),
            '--freeze-anchor', str(anchor_file))
        self.assertEqual(code, 0, anchor)
        self.assertEqual(anchor['anchor_id'], 'ea-cli')
        record_file = _write_json(
            root / 'checkpoint.json',
            _checkpoint_payload(anchor, 'cp-cli-1', session_id='sess-cli'))
        code, checkpoint = self._run_session_cli(
            'session', 'checkpoint', '--project', str(root),
            '--record', str(record_file))
        self.assertEqual(code, 0, checkpoint)
        self.assertEqual(checkpoint['checkpoint_id'], 'cp-cli-1')
        code, latest = self._run_session_cli(
            'session', 'checkpoint', '--project', str(root),
            '--latest', '--anchor-id', 'ea-cli')
        self.assertEqual(code, 0, latest)
        self.assertEqual(latest['schema'], 'session-checkpoint-read/1')
        self.assertEqual(latest['checkpoint']['checkpoint_id'], 'cp-cli-1')
        code, listing = self._run_session_cli(
            'session', 'checkpoint', '--project', str(root),
            '--anchor-id', 'ea-cli')
        self.assertEqual(code, 0, listing)
        self.assertEqual(listing['schema'], 'session-checkpoint-list/1')
        self.assertEqual(listing['anchor']['anchor_id'], 'ea-cli')
        self.assertEqual(len(listing['checkpoints']), 1)
        code, bare = self._run_session_cli(
            'session', 'checkpoint', '--project', str(root))
        self.assertEqual(code, 0, bare)
        self.assertIsNone(bare['anchor'])
        return anchor

    def _rotation_cli_flow(self, root, anchor):
        ledger = root / 'session-ledger.json'
        _write_session_ledger(ledger, {'sess-rot': {}})
        dead_pid = _dead_pid()
        for attempt_id in ('att-cli-1', 'att-cli-abort'):
            register_attempt_launch(
                root, attempt_id=attempt_id, owner_pid=dead_pid,
                create_time_ns=123456, worktree_path=str(root), lease_epoch=7)
        trigger_spec = _write_json(root / 'rotate.json', {
            'old_session_id': 'sess-rot', 'anchor_id': anchor['anchor_id'],
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-rot-1', session_id='sess-rot',
                attempt_id='att-cli-1'),
            'new_permission_set': 'readonly', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-cli-1',
            'stop_proof': _stop_proof('forged-ignored', lease_epoch=7,
                                      worktree=root),
        })
        code, rotated = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(trigger_spec))
        self.assertEqual(code, 0, rotated)
        self.assertEqual((rotated['rotation_id'], rotated['stage']),
                         ('rot-cli-1', 'completed'))
        self.assertEqual(
            load_session_ledger(ledger)['sessions']['sess-rot']['status'],
            'superseded')

        self._rotation_reconcile_cases(root, anchor, ledger)

        payload = load_session_ledger(ledger)
        payload['sessions']['sess-rec-2'] = {
            'session_id': 'sess-rec-2', 'project_id': 'project-1',
            'pool': 'pool-a', 'model': 'model-a',
            'permission_set': 'full_write', 'revision': 'rev-1',
            'native_session_id': 'native-rec-2', 'registered_at': 100,
            'status': 'active'}
        save_session_ledger(ledger, payload)
        abort_spec = _write_json(root / 'rotate-abort.json', {
            'old_session_id': 'sess-rec-2', 'anchor_id': anchor['anchor_id'],
            'checkpoint_data': _checkpoint_payload(
                anchor, 'cp-abort-1', session_id='sess-rec-2',
                attempt_id='att-cli-abort'),
            'new_permission_set': 'readonly', 'expected_head': 'e' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'rotation_id': 'rot-abort-1',
            'stop_proof': _stop_proof('forged-ignored', lease_epoch=7,
                                      worktree=root),
        })
        code, aborted = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--spec', str(abort_spec))
        self.assertEqual(code, 0, aborted)
        self.assertEqual(aborted['stage'], 'aborted_conflict')
        code, denied = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--recover', 'rot-abort-1',
            '--actor-role', 'operator')
        self.assertEqual((code, denied['schema'], denied['code']),
                         (2, 'session-cli-error/1', 'owner_required'))
        code, recovered = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--recover', 'rot-abort-1')
        self.assertEqual(code, 0, recovered)
        self.assertTrue(recovered['recovered'])
        self.assertEqual(recovered['old_session_status'], 'resumable')
        self.assertEqual(
            load_session_ledger(ledger)['sessions']['sess-rec-2']['status'],
            'resumable')
        code, missing_action = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root))
        self.assertEqual((code, missing_action['code']),
                         (2, 'rotate_action_required'))

    def _rotation_reconcile_cases(self, root, anchor, ledger):
        """真实同会话正例与缺正文/跨会话反例，均不改生产校验。"""
        # 正例：真实同会话完整 checkpoint + 原生 envelope，经 CLI 对账完成。
        payload = load_session_ledger(ledger)
        payload['sessions']['sess-rec'] = {
            'session_id': 'sess-rec', 'project_id': 'project-1',
            'pool': 'pool-a', 'model': 'model-a',
            'permission_set': 'full_write', 'revision': 'rev-1',
            'native_session_id': 'native-rec', 'registered_at': 100,
            'status': 'active'}
        save_session_ledger(ledger, payload)
        rec_checkpoint = _checkpoint_payload(
            anchor, 'cp-rec-1', session_id='sess-rec')
        rec_checkpoint['next_recommended_action'] = '继续-中文-未决事项'
        rec_checkpoint['open_gaps'] = ['gap-sentinel']
        record_semantic_checkpoint(root, rec_checkpoint)
        commit_rotation_intent(root, {
            'rotation_id': 'rot-rec-1', 'project_id': 'project-1',
            'old_session_id': 'sess-rec', 'new_session_id': 'rot-new-rec',
            'new_turn_id': 'turn-rec-1', 'anchor_id': anchor['anchor_id'],
            'execution_anchor_digest': anchor['execution_anchor_digest'],
            'checkpoint_id': 'cp-rec-1', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'new_permission_set': 'readonly',
            'handoff_envelope': _native_envelope(anchor, rec_checkpoint),
        })
        code, reconciled = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--reconcile-pending')
        self.assertEqual(code, 0, reconciled)
        self.assertEqual(reconciled['schema'], 'session-rotation-reconcile/1')
        stages = {row['rotation_id']: row['stage']
                  for row in reconciled['results']}
        self.assertEqual(stages.get('rot-rec-1'), 'completed')
        rec_turn = get_task_turn(root, 'turn-rec-1')
        self.assertIsNotNone(rec_turn)
        self.assertEqual(rec_turn['status'], 'queued')
        self.assertEqual(rec_turn['priority_class'], 'session_rotation')
        self.assertEqual(rec_turn['rotation_id'], 'rot-rec-1')
        total_turns = len(list_task_turns(root))
        self.assertEqual(total_turns, 2)  # 首次 rot-cli-1 与本次 rot-rec-1 各一回合
        code, replay = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--reconcile-pending')
        self.assertEqual(code, 0, replay)
        self.assertEqual(len(list_task_turns(root)), total_turns)

        # 反例：缺正文（envelope 仅 next_recommended_action）拒绝且不建回合。
        payload = load_session_ledger(ledger)
        payload['sessions']['sess-missing'] = {
            'session_id': 'sess-missing', 'project_id': 'project-1',
            'pool': 'pool-a', 'model': 'model-a',
            'permission_set': 'full_write', 'revision': 'rev-1',
            'native_session_id': 'native-missing', 'registered_at': 100,
            'status': 'active'}
        save_session_ledger(ledger, payload)
        commit_rotation_intent(root, {
            'rotation_id': 'rot-missing-1', 'project_id': 'project-1',
            'old_session_id': 'sess-missing', 'new_session_id': 'rot-new-missing',
            'new_turn_id': 'turn-missing-1', 'anchor_id': anchor['anchor_id'],
            'execution_anchor_digest': anchor['execution_anchor_digest'],
            'checkpoint_id': 'cp-rec-1', 'expected_head': 'c' * 40,
            'worktree_path': str(root), 'lease_epoch': 7,
            'new_permission_set': 'readonly',
            'handoff_envelope': {'next_recommended_action': 'continue'},
        })
        code, rejected = self._run_session_cli(
            'session', 'rotate', '--ledger', str(ledger),
            '--project', str(root), '--reconcile-pending')
        self.assertEqual(code, 0, rejected)
        rejected_stages = {row['rotation_id']: row['stage']
                           for row in rejected['results']}
        self.assertEqual(rejected_stages.get('rot-missing-1'), 'aborted_conflict')
        self.assertIsNone(get_task_turn(root, 'turn-missing-1'))

        # 反例：跨会话 checkpoint 由原生规划入口拒绝，不放松生产校验。
        payload = load_session_ledger(ledger)
        payload['sessions']['sess-cross'] = {
            'session_id': 'sess-cross', 'project_id': 'project-1',
            'pool': 'pool-a', 'model': 'model-a',
            'permission_set': 'full_write', 'revision': 'rev-1',
            'native_session_id': 'native-cross', 'registered_at': 100,
            'status': 'active'}
        save_session_ledger(ledger, payload)
        with self.assertRaises(SessionRotationError) as cross:
            plan_and_commit_session_rotation(
                root, ledger, 'sess-cross', anchor['anchor_id'],
                _checkpoint_payload(anchor, 'cp-cross-1', session_id='sess-rec',
                                    attempt_id='att-cli-1'),
                _stop_proof('att-cli-1', worktree=root), 'readonly', 'c' * 40,
                str(root), lease_epoch=7, rotation_id='rot-cross-1')
        self.assertEqual(cross.exception.code, 'checkpoint_session_mismatch')
        self.assertIsNone(read_rotation_intent(root, 'rot-cross-1'))

    def test_session_checkpoint_and_rotate_cli_including_recover(self):
        root = self.root / 'session-cli'
        root.mkdir(parents=True, exist_ok=True)
        anchor = self._checkpoint_cli_flow(root)
        self._rotation_cli_flow(root, anchor)


class DispatchWorkPackageAndPlanDraftTests(unittest.TestCase):
    """WP-Z2: work-package auto routing, Trellis holds and read-only drafts."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.fake_home = self.root / '_isolated_home'
        self.fake_home.mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(os.environ, {
            'HOME': str(self.fake_home), 'USERPROFILE': str(self.fake_home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.parser = argparse.ArgumentParser()
        dispatch_command.register_dispatch_subcommand(
            self.parser.add_subparsers(dest='command', required=True))

    def _base_project(self, config=None, exec_tier='tier_e3'):
        make_project(self.root, exec_tier=exec_tier,
                     project_config={'project_id': 'wp-z2', **(config or {})})
        seed_evidence(self.root)
        (self.root / 'task.md').write_text(_TASK, encoding='utf-8')
        # 共享 make_project 夹具只有一条 ask+work 混用执行器且无审监执行器；
        # 这里如实申报：真实工作执行器为 work，审监执行器显式只读。
        base = self.root / '.git' / 'synodx'
        script = self.root / 'fake-executor.py'
        executors = [
            {'pool': 'pool-exec', 'model_id': 'model-exec', 'modes': ['work'],
             'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}]
        executors += [
            {'pool': f'pool-r{index}', 'model_id': f'model-r{index}',
             'modes': ['ask'], 'declared_readonly': True,
             'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}
            for index in range(5)]
        (base / 'turn-executors.json').write_text(
            json.dumps({'executors': executors}), encoding='utf-8')
        return write_quota_evidence(self.root)

    def _models(self):
        path = self.root / '.git' / 'synodx' / 'discovered-models.json'
        if path.is_file():
            return json.loads(path.read_text(encoding='utf-8')).get('models', [])
        return []

    def _run(self, argv, *, select_effect=None, run_effect=None, patch_plan=False):
        args = self.parser.parse_args(argv)
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            target = dispatch_plan_draft if patch_plan else dispatch_command
            stack.enter_context(mock.patch.object(
                dispatch_command, 'run_control_center_scan',
                return_value={'models': self._models()}))
            select_mock = None
            if select_effect is not None:
                select_mock = stack.enter_context(mock.patch.object(
                    target, 'select_seats', side_effect=select_effect))
            run_mock = None
            if run_effect is not None:
                run_mock = stack.enter_context(mock.patch.object(
                    target, 'run_declarative_executor', side_effect=run_effect))
            with contextlib.redirect_stdout(output):
                code = dispatch_command.execute_dispatch_subcommand(args)
        return code, json.loads(output.getvalue()), select_mock, run_mock

    def _argv(self, *extra, audit_roles=''):
        argv = ['dispatch', '--task-file', str(self.root / 'task.md'),
                '--project-root', str(self.root), '--now-ts', str(_NOW)]
        if audit_roles is not None:
            argv += ['--audit-roles', audit_roles]
        return [*argv, *extra]

    def _plan_project(self, *, readonly=True, executor_extra=None, config=None):
        make_project(self.root, exec_tier='tier_s1',
                     project_config={'project_id': 'wp-z2', **(config or {})})
        (self.root / 'task.md').write_text(_TASK, encoding='utf-8')
        base = self.root / '.git' / 'synodx'
        script = self.root / 'fake-executor.py'
        models = [{'pool': 'pool-plan', 'model_id': 'model-plan',
                   'runtime': 'pool-plan', 'origin_family': 'fam-plan',
                   'capability_tier': 'tier_s1', 'model_source': 'official'}]
        profile = {'pool': 'pool-plan', 'model_id': 'model-plan',
                   'modes': ['ask'],
                   'argv_template': [sys.executable, str(script)],
                   'stdin_mode': 'prompt'}
        if readonly:
            profile['declared_readonly'] = True
        profile.update(executor_extra or {})
        (base / 'discovered-models.json').write_text(
            json.dumps({'models': models}), encoding='utf-8')
        (base / 'turn-executors.json').write_text(
            json.dumps({'executors': [profile]}), encoding='utf-8')
        record_evidence(self.root, pool='pool-plan', model='model-plan',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=12000, ttl_seconds=3600)
        quota = self.root / 'quota-plan.json'
        quota.write_text(json.dumps([
            {'pool': 'pool-plan', 'model': 'model-plan',
             'quota_exhausted': False, 'credit_multiplier': 0.5}]), encoding='utf-8')
        return str(quota)

    def _free_conflict_project(self, *, free_cost=0.0, paid_cost=0.5,
                               e3_evidence=True, e2_evidence=True,
                               gates=None, role_model_bindings=None,
                               include_e1=False, e1_cost=None, extra_config=None):
        config = {'project_id': 'wp-z2', 'cost_balance_mode': 'free_first_weighted'}
        config.update(extra_config or {})
        if gates:
            config['pool_gates'] = gates
        if role_model_bindings:
            config['role_model_bindings'] = role_model_bindings
        make_project(self.root, exec_tier='tier_e3', project_config=config)
        (self.root / 'task.md').write_text(_TASK, encoding='utf-8')
        base = self.root / '.git' / 'synodx'
        script = self.root / 'fake-executor.py'
        script.write_text(_probe_script(self.root / 'probe-calls.log'),
                          encoding='utf-8')
        models = [
            {'pool': 'pool-e3', 'model_id': 'model-e3', 'runtime': 'pool-e3',
             'origin_family': 'fam-e3', 'capability_tier': 'tier_e3',
             'model_source': 'official'},
            {'pool': 'pool-e2', 'model_id': 'model-e2', 'runtime': 'pool-e2',
             'origin_family': 'fam-e2', 'capability_tier': 'tier_e2',
             'model_source': 'official'},
        ]
        exec_pairs = [('pool-e3', 'model-e3'), ('pool-e2', 'model-e2')]
        evidence_pairs = [
            (e3_evidence, 'pool-e3', 'model-e3'),
            (e2_evidence, 'pool-e2', 'model-e2'),
        ]
        if include_e1:
            models.append({
                'pool': 'pool-e1', 'model_id': 'model-e1', 'runtime': 'pool-e1',
                'origin_family': 'fam-e1', 'capability_tier': 'tier_e1',
                'model_source': 'official'})
            exec_pairs.append(('pool-e1', 'model-e1'))
            evidence_pairs.append((True, 'pool-e1', 'model-e1'))
        for index in range(5):
            models.append({
                'pool': f'pool-r{index}', 'model_id': f'model-r{index}',
                'runtime': f'pool-r{index}', 'origin_family': f'fam-r{index}',
                'capability_tier': 'tier_s1', 'model_source': 'official'})
        (base / 'discovered-models.json').write_text(
            json.dumps({'models': models}), encoding='utf-8')
        executors = [
            {'pool': pool, 'model_id': model, 'modes': ['work'],
             'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}
            for pool, model in exec_pairs]
        executors += [
            {'pool': f'pool-r{index}', 'model_id': f'model-r{index}',
             'modes': ['ask'], 'declared_readonly': True,
             'argv_template': [sys.executable, str(script)],
             'stdin_mode': 'prompt'}
            for index in range(5)]
        (base / 'turn-executors.json').write_text(
            json.dumps({'executors': executors}), encoding='utf-8')
        for enabled, pool, model in evidence_pairs:
            if enabled:
                record_evidence(self.root, pool=pool, model=model,
                                evidence_tier='verified_isolated_write',
                                now_ts=12000, ttl_seconds=3600)
        for index in range(5):
            record_evidence(self.root, pool=f'pool-r{index}',
                            model=f'model-r{index}',
                            evidence_tier='verified_readonly_invocation',
                            now_ts=12000, ttl_seconds=3600)
        rows = [
            {'pool': 'pool-e3', 'model': 'model-e3',
             'quota_exhausted': False, 'credit_multiplier': free_cost},
            {'pool': 'pool-e2', 'model': 'model-e2',
             'quota_exhausted': False, 'credit_multiplier': paid_cost},
        ]
        if include_e1:
            rows.append({
                'pool': 'pool-e1', 'model': 'model-e1',
                'quota_exhausted': False,
                'credit_multiplier': paid_cost if e1_cost is None else e1_cost})
        rows += [{'pool': f'pool-r{index}', 'model': f'model-r{index}',
                  'quota_exhausted': False, 'credit_multiplier': 0.8}
                 for index in range(5)]
        quota = self.root / 'quota-conflict.json'
        quota.write_text(json.dumps(rows), encoding='utf-8')
        return str(quota)

    def _observe_real_selection(self):
        calls = []
        real_select = dispatch_command.select_seats

        def observe(*args, **kwargs):
            calls.append(dict(kwargs))
            return real_select(*args, **kwargs)

        return calls, mock.patch.object(
            dispatch_command, 'select_seats', side_effect=observe)

    def _probe_calls(self):
        log = self.root / 'probe-calls.log'
        return log.read_text(encoding='utf-8').count('x') if log.exists() else 0

    def test_auto_work_package_uses_all_exec_roles_and_records_package_routing(self):
        quota = self._base_project(config={'cost_balance_mode': 'free_first_weighted'})
        seat = _seat('EXEC-E3', 'pool-exec', 'model-exec', 'fam-exec')
        seat['profile_id'] = 'pool-exec:model-exec'
        routing = {'purpose': 'work', 'selected_role': 'EXEC-E3',
                   'eligible_exec_roles': ['EXEC-E3', 'EXEC-E2', 'EXEC-E1'],
                   'min_exec_rank': 1, 'candidates': [], 'sample_count': 0}
        selection = _selection([seat])
        selection['package_routing'] = routing
        calls = []

        def select_effect(*a, **kw):
            calls.append(dict(kw))
            return selection

        code, receipt, _, _ = self._run(
            self._argv('--wp-id', 'WP-Z2', '--quota-evidence', quota),
            select_effect=select_effect,
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual({'EXEC-E1', 'EXEC-E2', 'EXEC-E3'},
                         set(calls[0]['eligible_exec_roles']))
        self.assertEqual(calls[0]['min_exec_rank'], 1)
        self.assertEqual(calls[0]['purpose'], 'work')
        self.assertEqual(calls[0]['project_id'], 'wp-z2')
        self.assertEqual(receipt['package_routing'], routing)
        self.assertEqual(receipt['exec_roles'], ['EXEC-E3'])

    def test_expected_exec_claim_matches_and_mismatches_hold_before_start(self):
        quota = self._base_project(config={'cost_balance_mode': 'free_first_weighted'})
        routing = {
            'purpose': 'work',
            'selected_role': 'EXEC-E3',
            'eligible_exec_roles': ['EXEC-E3', 'EXEC-E2', 'EXEC-E1'],
            'min_exec_rank': 1,
            'candidates': [],
            'sample_count': 0,
        }

        def _make_selection(seats):
            selection = _selection(list(seats))
            selection['package_routing'] = routing
            return selection

        matched_seat = _seat('EXEC-E3', 'pool-exec', 'model-exec', 'fam-exec')
        matched_seat['profile_id'] = 'pool-exec:model-exec'
        calls = []

        def select_matched(*a, **kw):
            calls.append(dict(kw))
            return _make_selection([matched_seat])

        code, receipt, _, run_mock = self._run(
            self._argv(
                '--wp-id', 'WP-Z2',
                '--expected-exec-profile', 'pool-exec:model-exec',
                '--expected-exec-role', 'EXEC-E3',
                '--quota-evidence', quota,
            ),
            select_effect=select_matched,
            run_effect=lambda *a, **k: _outcome(),
        )
        self.assertEqual(code, 0, receipt)
        self.assertEqual({'EXEC-E1', 'EXEC-E2', 'EXEC-E3'},
                         set(calls[0]['eligible_exec_roles']))
        self.assertTrue(receipt['execution_claim_check']['matched'])
        self.assertEqual(run_mock.call_count, 1)

        wrong_profile_seat = _seat('EXEC-E3', 'pool-exec', 'model-other', 'fam-exec')
        wrong_profile_seat['profile_id'] = 'pool-exec:model-other'

        wrong_role_seat = _seat('EXEC-E2', 'pool-exec', 'model-exec', 'fam-exec')
        wrong_role_seat['profile_id'] = 'pool-exec:model-exec'

        missing_profile_seat = _seat('EXEC-E3', 'pool-exec', 'model-exec', 'fam-exec')

        second_seat = _seat('EXEC-E3', 'pool-exec-2', 'model-exec-2', 'fam-exec-2')
        second_seat['profile_id'] = 'pool-exec-2:model-exec-2'

        mismatch_cases = [
            ('wrong_profile', [wrong_profile_seat]),
            ('wrong_role', [wrong_role_seat]),
            ('missing_profile', [missing_profile_seat]),
            ('multiple_seats', [matched_seat, second_seat]),
        ]
        for label, seats in mismatch_cases:
            with self.subTest(case=label):
                mismatch_calls = []

                def select_mismatch(*a, **kw):
                    mismatch_calls.append(dict(kw))
                    return _make_selection(seats)

                code, receipt, _, run_mock = self._run(
                    self._argv(
                        '--wp-id', 'WP-Z2',
                        '--expected-exec-profile', 'pool-exec:model-exec',
                        '--expected-exec-role', 'EXEC-E3',
                        '--quota-evidence', quota,
                    ),
                    select_effect=select_mismatch,
                    run_effect=lambda *a, **k: _outcome(),
                )
                self.assertEqual(code, 1, receipt)
                self.assertEqual(receipt['status'], 'hold')
                self.assertEqual(receipt['hold']['code'], 'execution_claim_mismatch')
                self.assertEqual({'EXEC-E1', 'EXEC-E2', 'EXEC-E3'},
                                 set(mismatch_calls[0]['eligible_exec_roles']))
                self.assertEqual(run_mock.call_count, 0)

    def test_execution_claim_unavailable_preserves_original_hold(self):
        quota = self._base_project(config={'cost_balance_mode': 'free_first_weighted'})
        original_hold = {'code': 'execution_seat_missing',
                         'message': 'no execution seat allocated', 'gaps': []}
        selection = _selection(hold=original_hold)
        selection['package_routing'] = {
            'candidates': [], 'eligible_exec_roles': ['EXEC-E3'],
        }
        calls = []

        def select_unavailable(*a, **kw):
            calls.append(dict(kw))
            return selection

        code, receipt, _, run_mock = self._run(
            self._argv(
                '--wp-id', 'WP-Z2',
                '--expected-exec-profile', 'pool-exec:model-exec',
                '--expected-exec-role', 'EXEC-E3',
                '--quota-evidence', quota,
            ),
            select_effect=select_unavailable,
            run_effect=lambda *a, **k: _outcome(),
        )
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], original_hold['code'])
        self.assertEqual(run_mock.call_count, 0)
        check = receipt['execution_claim_check']
        self.assertEqual(check['expected_profile'], 'pool-exec:model-exec')
        self.assertEqual(check['expected_role'], 'EXEC-E3')
        self.assertTrue(check['enabled'])
        self.assertEqual(check['cost_balance_mode'], 'free_first_weighted')
        self.assertIsNone(check['matched'])
        self.assertEqual(check['selection_status'], 'unavailable')
        self.assertEqual(check['gate_summary'], selection['gate_summary'])
        self.assertEqual(check['skipped'], selection['skipped'])
        self.assertEqual(check['candidates'], selection['package_routing']['candidates'])

    def test_invalid_execution_claim_args_rejected_by_cli(self):
        quota = self._base_project()
        cases = (
            ('role_padded', ['--expected-exec-profile', 'pool-exec:model-exec',
                             '--expected-exec-role', ' EXEC-E3 ']),
            ('role_leading_space', ['--expected-exec-profile', 'pool-exec:model-exec',
                                    '--expected-exec-role', 'EXEC-E3 ']),
            ('profile_only', ['--expected-exec-profile', 'pool-exec:model-exec']),
            ('role_only', ['--expected-exec-role', 'EXEC-E3']),
            ('explicit_role', ['--expected-exec-profile', 'pool-exec:model-exec',
                               '--expected-exec-role', 'EXEC-E3',
                               '--exec-roles', 'EXEC-E2']),
            ('plan_draft', ['--expected-exec-profile', 'pool-exec:model-exec',
                            '--expected-exec-role', 'EXEC-E3', '--plan-draft']),
            ('audit_exec_seat', ['--expected-exec-profile', 'pool-exec:model-exec',
                                 '--expected-exec-role', 'EXEC-E3',
                                 '--audit-exec-seat', 'EXEC-E1']),
        )
        for label, extras in cases:
            with self.subTest(case=label):
                code, receipt, _, run_mock = self._run(
                    self._argv('--wp-id', 'WP-Z2', '--quota-evidence', quota,
                               *extras),
                    run_effect=lambda *a, **k: _outcome())
                self.assertEqual(code, 2, receipt)
                self.assertEqual(receipt['status'], 'invalid_dispatch_request')
                self.assertEqual(receipt['code'], 'invalid_execution_claim')
                self.assertEqual(run_mock.call_count, 0)

    def test_explicit_positive_cost_conflict_holds_before_start(self):
        quota = self._free_conflict_project()
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                       '--quota-evidence', quota, audit_roles=None),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
        self.assertEqual(receipt['scheduling_decision']['why'],
                         'hold:free_first_conflict')
        self.assertEqual(run_mock.call_count, 0)

    def test_explicit_e3_paid_binding_holds_for_feasible_free_e2(self):
        bindings = {'EXEC-E3': 'pool-e3:model-e3',
                    'EXEC-E2': 'pool-e2:model-e2'}
        quota = self._free_conflict_project(
            free_cost=0.5, paid_cost=0.0, role_model_bindings=bindings)
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E3',
                       '--quota-evidence', quota, audit_roles=None),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
        self.assertEqual(receipt['scheduling_decision']['why'],
                         'hold:free_first_conflict')
        self.assertEqual(run_mock.call_count, 0)

    def test_auto_selects_bound_free_e2_without_starting_paid_e3(self):
        bindings = {'EXEC-E3': 'pool-e3:model-e3',
                    'EXEC-E2': 'pool-e2:model-e2'}
        quota = self._free_conflict_project(
            free_cost=0.5, paid_cost=0.0, role_model_bindings=bindings)
        seen_pools = []

        def run_effect(runnable, *a, **k):
            seen_pools.append(runnable.get('pool'))
            return _outcome()

        calls, observed = self._observe_real_selection()
        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--wp-id', 'WP-Z2', '--quota-evidence', quota,
                           audit_roles=None),
                run_effect=run_effect)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(seen_pools, ['pool-e2'])
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
        self.assertEqual(receipt['seats']['execution'][0]['pool'], 'pool-e2')
        self.assertEqual(receipt['seats']['execution'][0]['credit_multiplier'], 0.0)
        self.assertTrue(calls)
        self.assertEqual(calls[0]['exec_roles'], ())

    def test_explicit_e1_positive_cost_holds_for_feasible_free_e3(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5, include_e1=True)
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E1',
                       '--quota-evidence', quota, audit_roles=None),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
        self.assertEqual(run_mock.call_count, 0)

    def test_hard_lower_bound_keeps_real_explicit_paid_selection(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5, include_e1=True)
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E1',
                       '--complexity', 'complex', '--quota-evidence', quota,
                       audit_roles=None),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertNotEqual((receipt.get('hold') or {}).get('code'),
                            'free_first_conflict')
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E1')
        self.assertEqual(receipt['seats']['execution'][0]['pool'], 'pool-e1')

    def test_work_package_single_seat_real_selection_passes_empty_exec_roles(self):
        quota = self._free_conflict_project(free_cost=0.5, paid_cost=0.5)
        calls, observed = self._observe_real_selection()
        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                           '--quota-evidence', quota, audit_roles=None),
                run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(len(receipt['seats']['execution']), 1)
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls[0]['eligible_exec_roles']),
                         {'EXEC-E1', 'EXEC-E2', 'EXEC-E3'})
        self.assertEqual(calls[1]['eligible_exec_roles'], ('EXEC-E2',))
        self.assertTrue(all(call['exec_roles'] == () for call in calls))

    def test_legacy_non_package_selection_keeps_step_exec_roles(self):
        quota = self._base_project()
        calls, observed = self._observe_real_selection()
        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--quota-evidence', quota, audit_roles=None),
                run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(calls[0]['exec_roles'], ('EXEC-E3',))
        self.assertNotIn('eligible_exec_roles', calls[0])

    def test_explicit_parallel_multi_seat_keeps_exec_roles_without_package(self):
        quota = self._free_conflict_project(free_cost=0.0, paid_cost=0.5)
        calls, observed = self._observe_real_selection()
        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2,EXEC-E3',
                           '--quota-evidence', quota, audit_roles=None),
                run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(calls[0]['exec_roles'], ('EXEC-E2', 'EXEC-E3'))
        self.assertNotIn('eligible_exec_roles', calls[0])
        seats = receipt['seats']['execution']
        self.assertEqual(len(seats), 2)
        self.assertEqual({seat['role'] for seat in seats},
                         {'EXEC-E2', 'EXEC-E3'})

    def test_explicit_free_selection_probes_once_with_budget_one(self):
        bindings = {'EXEC-E3': 'pool-e3:model-e3',
                    'EXEC-E2': 'pool-e2:model-e2'}
        quota = self._free_conflict_project(
            free_cost=0.5, paid_cost=0.0, e2_evidence=False,
            role_model_bindings=bindings)
        calls, observed = self._observe_real_selection()
        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                           '--probe-budget', '1', '--quota-evidence', quota,
                           audit_roles=None),
                run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls[0]['eligible_exec_roles']),
                         {'EXEC-E1', 'EXEC-E2', 'EXEC-E3'})
        self.assertEqual(calls[0]['probe_budget'], 1)
        self.assertEqual(calls[1]['eligible_exec_roles'], ('EXEC-E2',))
        self.assertEqual(calls[1]['probe_budget'], 0)
        self.assertIsNot(calls[0]['probe_budget_state'],
                         calls[1]['probe_budget_state'])
        self.assertEqual(self._probe_calls(), 1)
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
        self.assertEqual(receipt['seats']['execution'][0]['credit_multiplier'], 0.0)
        self.assertEqual(receipt['probe_budget']['remaining'], 0)
        self.assertEqual(receipt['probe_budget']['p1_used']
                         + receipt['probe_budget']['p23_used'], 1)
        self.assertEqual(receipt['probe_budget']['probed_count'], 1)

    def test_conflict_free_check_uses_zero_extra_probe_budget_and_state(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5, e2_evidence=False)
        calls, observed = self._observe_real_selection()
        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                           '--probe-budget', '1', '--quota-evidence', quota,
                           audit_roles=None),
                run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
        self.assertEqual(run_mock.call_count, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls[0]['eligible_exec_roles']),
                         {'EXEC-E1', 'EXEC-E2', 'EXEC-E3'})
        self.assertEqual(calls[0]['probe_budget'], 1)
        self.assertEqual(calls[1]['eligible_exec_roles'], ('EXEC-E2',))
        self.assertEqual(calls[1]['probe_budget'], 0)
        self.assertIsNot(calls[0]['probe_budget_state'],
                         calls[1]['probe_budget_state'])
        self.assertEqual(calls[1]['probe_budget_state'],
                         calls[0]['probe_budget_state'])
        self.assertEqual(self._probe_calls(), 1)

    def test_explicit_conflict_gives_budget_to_all_roles_before_explicit_seat(self):
        quota = self._free_conflict_project(free_cost=0.0, paid_cost=0.5)
        for pool, model in (('pool-e3', 'model-e3'), ('pool-e2', 'model-e2')):
            mark_stale(self.root, pool=pool, model=model,
                       reason='needs_refresh', now_ts=_NOW - 1)
        free_seat = _seat('EXEC-E3', 'pool-e3', 'model-e3', 'fam-e3')
        free_seat.update(credit_multiplier=0.0,
                         profile_id='pool-e3:model-e3')
        paid_seat = _seat('EXEC-E2', 'pool-e2', 'model-e2', 'fam-e2')
        paid_seat.update(credit_multiplier=0.5,
                         profile_id='pool-e2:model-e2')
        all_roles = {'EXEC-E1', 'EXEC-E2', 'EXEC-E3'}
        calls = []

        def select_effect(*a, **kw):
            calls.append({**kw, 'budget_state_obj': kw.get('probe_budget_state')})
            eligible = set(kw.get('eligible_exec_roles') or ())
            if eligible == all_roles and kw.get('probe_budget') == 1:
                return _selection([free_seat])
            if eligible == all_roles:
                return _selection([paid_seat])
            return _selection([paid_seat])

        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                       '--probe-budget', '1', '--quota-evidence', quota,
                       audit_roles=None),
            select_effect=select_effect,
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
        self.assertEqual(receipt['scheduling_decision']['why'],
                         'hold:free_first_conflict')
        self.assertEqual(run_mock.call_count, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls[0]['eligible_exec_roles']), all_roles)
        self.assertEqual(calls[0]['probe_budget'], 1)
        self.assertEqual(calls[1]['eligible_exec_roles'], ('EXEC-E2',))
        self.assertEqual(calls[1]['probe_budget'], 0)
        self.assertIsNot(calls[0]['budget_state_obj'],
                         calls[1]['budget_state_obj'])
        self.assertEqual(calls[1]['budget_state_obj'],
                         calls[0]['budget_state_obj'])

    def test_free_first_conflict_not_raised_when_free_pool_disabled(self):
        quota = self._free_conflict_project(
            gates={'pool-e3': {'enabled': False, 'reason': 'paused'}})
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                       '--quota-evidence', quota, audit_roles=None),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(receipt['package_routing']['selected_role'], 'EXEC-E2')
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
        self.assertEqual(receipt['seats']['execution'][0]['pool'], 'pool-e2')
        self.assertNotEqual((receipt.get('hold') or {}).get('code'),
                            'free_first_conflict')

    def test_free_first_conflict_requires_feasible_explicit_and_free_combo(self):
        base_root = self.root
        cases = (
            ('missing_free_evidence', {'e3_evidence': False}, ('--probe-budget', '0')),
            ('explicit_selects_free', {'paid_cost': 0.0}, ()),
            ('explicit_role_infeasible', {'e2_evidence': False}, ('--probe-budget', '0')),
        )
        for name, options, extra in cases:
            with self.subTest(case=name):
                self.root = base_root / name
                self.root.mkdir()
                quota = self._free_conflict_project(**options)
                code, receipt, _, run_mock = self._run(
                    self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                               '--quota-evidence', quota, audit_roles=None, *extra),
                    run_effect=lambda *a, **k: _outcome())
                self.assertNotEqual(
                    (receipt.get('hold') or {}).get('code'), 'free_first_conflict')
                if name == 'explicit_role_infeasible':
                    self.assertEqual(code, 1, receipt)
                    self.assertEqual(run_mock.call_count, 0)
                else:
                    self.assertEqual(code, 0, receipt)
                    self.assertEqual(run_mock.call_count, 1)

    def test_hard_complexity_lower_bound_suppresses_free_first_conflict(self):
        quota = self._base_project(config={'cost_balance_mode': 'free_first_weighted'})
        rows = json.loads(Path(quota).read_text(encoding='utf-8'))
        for row in rows:
            row['credit_multiplier'] = 0.0
        Path(quota).write_text(json.dumps(rows), encoding='utf-8')
        seat = _seat('EXEC-E2', 'pool-exec', 'model-exec', 'fam-exec')
        seat['profile_id'] = 'pool-exec:model-exec'
        code, receipt, _, _ = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                       '--complexity', 'complex', '--quota-evidence', quota),
            select_effect=lambda *a, **k: _selection([seat]),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertNotEqual((receipt.get('hold') or {}).get('code'),
                            'free_first_conflict')

    def test_strict_package_floor_conflict_and_auto_selection(self):
        packages = [
            _strict_package('WP-SCAFFOLD', trait='test_scaffold',
                            write_set=['synodx/low.py']),
            _strict_package('WP-ADAPTER', trait='adapter_integration',
                            write_set=['synodx/mid.py']),
            _strict_package('WP-CORE', trait='core_architecture',
                            write_set=['synodx/core.py']),
        ]
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.0, e1_cost=0.5, include_e1=True,
            extra_config={'enabled_plugins': ['project_spec.trellis']})
        _write_trellis_task(self.root, 'strict-task', packages)
        auto_cases = (
            ('WP-SCAFFOLD', 'synodx/low.py', 0.0, None),
            ('WP-ADAPTER', 'synodx/mid.py', 0.0, None),
            ('WP-CORE', 'synodx/core.py', 0.5, 'model-e1'),
        )
        for wp_id, write_path, cost, model in auto_cases:
            with self.subTest(mode='auto', wp_id=wp_id):
                (self.root / 'task.md').write_text(
                    _task_with_write_set(write_path), encoding='utf-8')
                code, receipt, _, run_mock = self._run(
                    self._argv('--trellis-task', 'strict-task', '--wp-id', wp_id,
                               '--quota-evidence', quota),
                    run_effect=lambda *a, **k: _outcome())
                self.assertEqual(code, 0, receipt)
                self.assertEqual(run_mock.call_count, 1)
                seat = receipt['seats']['execution'][0]
                self.assertEqual(seat['credit_multiplier'], cost)
                if model is not None:
                    self.assertEqual(seat['model'], model)
                    self.assertEqual(seat['pool'], 'pool-e1')
                else:
                    self.assertNotEqual(seat['pool'], 'pool-e1')
        conflict_cases = (
            ('WP-SCAFFOLD', 'synodx/low.py'),
            ('WP-ADAPTER', 'synodx/mid.py'),
        )
        for wp_id, write_path in conflict_cases:
            with self.subTest(mode='explicit', wp_id=wp_id):
                (self.root / 'task.md').write_text(
                    _task_with_write_set(write_path), encoding='utf-8')
                code, receipt, _, run_mock = self._run(
                    self._argv('--trellis-task', 'strict-task', '--wp-id', wp_id,
                               '--exec-roles', 'EXEC-E1',
                               '--quota-evidence', quota),
                    run_effect=lambda *a, **k: _outcome())
                self.assertEqual(code, 1, receipt)
                self.assertEqual(receipt['status'], 'hold')
                self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
                self.assertEqual(receipt['hold']['gaps'], ['free_first_conflict'])
                self.assertEqual(receipt['scheduling_decision']['why'],
                                 'hold:free_first_conflict')
                self.assertEqual(run_mock.call_count, 0)
        (self.root / 'task.md').write_text(
            _task_with_write_set('synodx/core.py'), encoding='utf-8')
        code, receipt, _, run_mock = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-CORE',
                       '--exec-roles', 'EXEC-E1', '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E1')
        self.assertEqual(receipt['seats']['execution'][0]['pool'], 'pool-e1')
        self.assertEqual(
            receipt['seats']['execution'][0]['credit_multiplier'], 0.5)

    def test_non_trellis_work_package_explicit_medium_auto_and_explicit(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.0, e1_cost=0.5, include_e1=True)
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--complexity', 'medium',
                       '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        seat = receipt['seats']['execution'][0]
        self.assertEqual(seat['credit_multiplier'], 0.0)
        self.assertNotEqual(seat['pool'], 'pool-e1')
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--complexity', 'medium',
                       '--exec-roles', 'EXEC-E1', '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
        self.assertEqual(receipt['scheduling_decision']['why'],
                         'hold:free_first_conflict')
        self.assertEqual(run_mock.call_count, 0)

    def test_explicit_trellis_task_holds_when_plugin_disabled_then_task_missing(self):
        quota = self._base_project()
        code, receipt, _, _ = self._run(
            self._argv('--trellis-task', 'some-task', '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['hold']['code'], 'trellis_plugin_disabled')

        cfg = self.root / '.git' / 'synodx' / 'project-config.json'
        data = json.loads(cfg.read_text(encoding='utf-8'))
        data['enabled_plugins'] = ['project_spec.trellis']
        cfg.write_text(json.dumps(data), encoding='utf-8')
        code, receipt, _, _ = self._run(
            self._argv('--trellis-task', 'missing-task', '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertIn(receipt['hold']['code'],
                      ('trellis_task_diagnostics', 'trellis_task_unavailable'))

    def test_enabled_trellis_task_exposes_material_summary(self):
        quota = self._base_project(config={
            'enabled_plugins': ['project_spec.trellis']})
        task_dir = self.root / '.trellis' / 'tasks' / 'free-first-routing-20261220'
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / 'prd.md').write_text('task prd', encoding='utf-8')
        (task_dir / 'implement.jsonl').write_text('{"wp_id":"WP-Z2"}\n',
                                                  encoding='utf-8')
        seat = _seat('EXEC-E3', 'pool-exec', 'model-exec', 'fam-exec')
        seat['profile_id'] = 'pool-exec:model-exec'
        code, receipt, _, _ = self._run(
            self._argv('--trellis-task', 'free-first-routing-20261220',
                       '--quota-evidence', quota),
            select_effect=lambda *a, **k: _selection([seat]),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        context = receipt['trellis_context']
        self.assertEqual(context['plugin_state'], 'enabled')
        self.assertTrue(context['task_info']['has_prd'])
        self.assertTrue(context['task_info']['has_implement_jsonl'])
        self.assertIn('.trellis/tasks/free-first-routing-20261220/prd.md',
                      context['material_paths'])

    def test_strict_package_real_selection_low_and_high_traits(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5,
            extra_config={'enabled_plugins': ['project_spec.trellis']})
        packages = [
            _strict_package('WP-LOW', trait='test_scaffold',
                            write_set=['synodx/low.py']),
            _strict_package('WP-HIGH', trait='adapter_integration',
                            write_set=['synodx/high.py']),
        ]
        _write_trellis_task(
            self.root, 'strict-task', packages,
            _task_with_write_set('synodx/low.py'))
        code, low, _, run_mock = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-LOW',
                       '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, low)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(low['seats']['execution'][0]['model'], 'model-e3')
        self.assertEqual(low['trellis_package']['wp_id'], 'WP-LOW')
        self.assertEqual(low['trellis_package']['task_trait'], 'test_scaffold')
        self.assertEqual(low['trellis_package']['min_exec_rank'], 1)
        self.assertEqual(low['trellis_package']['depends_on'], [])
        self.assertEqual(low['trellis_package']['eligible_exec_roles'],
                         ['EXEC-E1', 'EXEC-E2', 'EXEC-E3'])
        manifest = self.root / '.trellis' / 'tasks' / 'strict-task' / 'implement.jsonl'
        self.assertEqual(low['trellis_package']['manifest_sha256'],
                         hashlib.sha256(manifest.read_bytes()).hexdigest())
        (self.root / 'task.md').write_text(
            _task_with_write_set('synodx/high.py'), encoding='utf-8')
        code, high, _, run_mock = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-HIGH',
                       '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, high)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(high['seats']['execution'][0]['model'], 'model-e3')
        self.assertEqual(high['seats']['execution'][0]['pool'], 'pool-e3')
        self.assertEqual(high['cascade_routing']['free_trial_min_rank'], 1)
        self.assertEqual(high['trellis_package']['task_trait'],
                         'adapter_integration')
        self.assertEqual(high['trellis_package']['min_exec_rank'], 2)
        self.assertNotIn(_TASK, json.dumps(high['trellis_package']))
        self.assertNotIn('synodx/high.py',
                         json.dumps(high['trellis_package']))
        for label, extra_cfg, extra_args in (
            ('restricted_traits',
             {'cascade_routing_policy': {
                 'free_first_try_traits': ['test_scaffold', 'fixture_generation']}},
             []),
            ('weighted_then_cost',
             {'cost_balance_mode': 'weighted_then_cost'},
             []),
            ('no_auto_escalate', {}, ['--no-auto-escalate']),
        ):
            with self.subTest(control=label):
                ctrl_quota = self._free_conflict_project(
                    free_cost=0.0, paid_cost=0.5,
                    extra_config={'enabled_plugins': ['project_spec.trellis'],
                                  **extra_cfg})
                code, ctrl, _, _ = self._run(
                    self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-HIGH',
                               '--quota-evidence', ctrl_quota, *extra_args),
                    run_effect=lambda *a, **k: _outcome())
                self.assertEqual(code, 0, ctrl)
                self.assertEqual(ctrl['seats']['execution'][0]['model'], 'model-e2')
                self.assertEqual(ctrl['seats']['execution'][0]['pool'], 'pool-e2')

    def test_strict_package_receipt_and_real_dispatch_binding(self):
        quota = self._base_project(config={
            'enabled_plugins': ['project_spec.trellis']})
        packages = [_strict_package(
            'WP-LOW', trait='test_scaffold',
            write_set=['synodx/low.py'])]
        manifest = _write_trellis_task(
            self.root, 'strict-task', packages,
            _task_with_write_set('synodx/low.py'))
        code, receipt, _, run_mock = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-LOW',
                       '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        summary = receipt['trellis_package']
        self.assertEqual(set(summary), {
            'task_id', 'wp_id', 'task_trait', 'depends_on',
            'manifest_sha256', 'min_exec_rank', 'eligible_exec_roles'})
        self.assertEqual(summary['task_id'], 'strict-task')
        self.assertEqual(summary['manifest_sha256'],
                         hashlib.sha256(manifest.read_bytes()).hexdigest())
        self.assertEqual(receipt['seats']['execution'][0]['model'], 'model-exec')
        self.assertNotIn('Strict task', json.dumps(summary))

    def test_strict_package_floor_honors_explicit_and_prompt_but_not_attachment(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5,
            extra_config={'enabled_plugins': ['project_spec.trellis']})
        packages = [
            _strict_package('WP-LOW', trait='test_scaffold',
                            write_set=['synodx/low.py']),
            _strict_package('WP-HIGH', trait='adapter_integration',
                            write_set=['synodx/high.py']),
        ]
        _write_trellis_task(
            self.root, 'strict-task', packages,
            _task_with_write_set('synodx/high.py'))
        code, simple, _, run_mock = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-HIGH',
                       '--complexity', 'simple', '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, simple)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(simple['trellis_package']['min_exec_rank'], 2)
        self.assertEqual(simple['seats']['execution'][0]['model'], 'model-e2')
        (self.root / 'note.md').write_text('complexity: simple\n',
                                           encoding='utf-8')
        (self.root / 'task.md').write_text(
            _task_with_write_set('synodx/high.py',
                                 extra_lines='complexity: complex\n\n'),
            encoding='utf-8')
        code, complex_hold, _, run_mock = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-HIGH',
                       '--complexity', 'auto', '--inline-file', 'note.md',
                       '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, complex_hold)
        self.assertEqual(run_mock.call_count, 0)
        self.assertEqual(complex_hold['trellis_package']['min_exec_rank'], 3)
        _write_trellis_task(
            self.root, 'strict-task', packages,
            _task_with_write_set('synodx/low.py'))
        (self.root / 'task.md').write_text(
            _task_with_write_set('synodx/low.py'),
            encoding='utf-8')
        code, explicit_complex, _, _ = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-LOW',
                       '--complexity', 'complex', '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, explicit_complex)
        self.assertEqual(explicit_complex['trellis_package']['min_exec_rank'], 3)

    def test_strict_package_negative_holds_before_scan_probe_and_run(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5,
            extra_config={'enabled_plugins': ['project_spec.trellis']})
        valid = [_strict_package(
            'WP-LOW', trait='test_scaffold',
            write_set=['synodx/low.py'])]
        low_task = _task_with_write_set('synodx/low.py')
        a_task = _task_with_write_set('synodx/a.py')
        dep_packages = [
            _strict_package('WP-A', trait='test_scaffold',
                            depends_on=['WP-B'],
                            write_set=['synodx/a.py']),
            _strict_package('WP-B', trait='test_scaffold',
                            write_set=['synodx/b.py']),
        ]
        cycle_packages = [
            _strict_package('WP-A', trait='test_scaffold',
                            depends_on=['WP-B'],
                            write_set=['synodx/a.py']),
            _strict_package('WP-B', trait='test_scaffold',
                            depends_on=['WP-A'],
                            write_set=['synodx/b.py']),
        ]
        cases = (
            ('missing_package', valid, 'WP-NOPE', low_task, [],
             'trellis_package_missing'),
            ('bad_json', ['{bad json}'], 'WP-LOW', low_task, [],
             'trellis_manifest_invalid'),
            ('untyped', [{'wp_id': 'WP-LOW', 'depends_on': [],
                          'write_set': ['synodx/low.py']}],
             'WP-LOW', low_task, [], 'trellis_manifest_invalid'),
            ('forbidden_role', [_strict_package(
                'WP-LOW', trait='test_scaffold',
                write_set=['synodx/low.py'], target_role='EXEC-E1')],
             'WP-LOW', low_task, [], 'trellis_manifest_invalid'),
            ('cycle', cycle_packages, 'WP-A', a_task, [],
             'trellis_dependency_invalid'),
            ('requires_dag', dep_packages, 'WP-A', a_task, [],
             'trellis_dependency_requires_dag'),
            ('write_set_mismatch', valid, 'WP-LOW',
             _task_with_write_set('synodx/other.py'), [],
             'trellis_write_set_mismatch'),
            ('attachment_only_write_set', valid, 'WP-LOW',
             '# no write set\n', ['--inline-file', 'attachment.md'],
             'trellis_write_set_mismatch'),
            ('multi_exec', valid, 'WP-LOW', low_task,
             ['--exec-roles', 'EXEC-E2,EXEC-E3'],
             'trellis_package_multi_exec'),
        )
        (self.root / 'attachment.md').write_text(
            '## Exclusive Write Set\n- `synodx/low.py`\n',
            encoding='utf-8')
        for name, packages, wp_id, task_text, extra, expected in cases:
            with self.subTest(case=name):
                _write_trellis_task(
                    self.root, 'strict-task', packages, task_text)
                argv = self._argv(
                    '--trellis-task', 'strict-task', '--wp-id', wp_id,
                    '--quota-evidence', quota, *extra)
                with mock.patch.object(
                        dispatch_command, '_scan_project',
                        side_effect=AssertionError('scan called')), \
                     mock.patch.object(
                        dispatch_command, '_load_executors',
                        side_effect=AssertionError('executors called')), \
                     mock.patch.object(
                        dispatch_command, 'select_seats',
                        side_effect=AssertionError('select called')):
                    code, receipt, _, run_mock = self._run(
                        argv,
                        run_effect=lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError('runner called')))
                self.assertEqual(code, 1, (name, receipt))
                self.assertEqual(receipt['status'], 'hold')
                self.assertEqual(receipt['hold']['code'], expected, name)
                self.assertEqual(receipt['scheduling_decision']['why'],
                                 f'hold:{expected}')
                self.assertEqual(run_mock.call_count, 0)
                self.assertEqual(self._probe_calls(), 0)

    def test_strict_package_material_mismatch_on_newline_change(self):
        quota = self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5,
            extra_config={'enabled_plugins': ['project_spec.trellis']})
        packages = [_strict_package(
            'WP-LOW', trait='test_scaffold',
            write_set=['synodx/low.py'])]
        manifest = _write_trellis_task(
            self.root, 'strict-task', packages,
            _task_with_write_set('synodx/low.py'))
        real_build = dispatch_command.build_trellis_dispatch_context

        def build_then_append(*args, **kwargs):
            context = real_build(*args, **kwargs)
            manifest.write_bytes(manifest.read_bytes() + b'\n')
            return context

        with mock.patch.object(
                dispatch_command, 'build_trellis_dispatch_context',
                side_effect=build_then_append), \
             mock.patch.object(
                dispatch_command, '_scan_project',
                side_effect=AssertionError('scan called')), \
             mock.patch.object(
                dispatch_command, 'select_seats',
                side_effect=AssertionError('select called')):
            code, receipt, _, run_mock = self._run(
                self._argv('--trellis-task', 'strict-task', '--wp-id',
                           'WP-LOW', '--quota-evidence', quota),
                run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'trellis_material_mismatch')
        self.assertEqual(receipt['scheduling_decision']['why'],
                         'hold:trellis_material_mismatch')
        self.assertEqual(run_mock.call_count, 0)
        self.assertEqual(self._probe_calls(), 0)

    def test_retry_forwards_failed_attempts_after_proven_stop(self):
        executors = _write_escalation_project(self.root)
        steps = [_seat('EXEC-E3', 'pool-e3', 'model-e3', 'family-a'),
                 _seat('EXEC-E2', 'pool-e2', 'model-e2', 'family-b')]
        for step in steps:
            step['profile_id'] = f"{step['pool']}:{step['model']}"
        calls = []

        def select_effect(*a, **kw):
            calls.append(dict(kw))
            return _selection([steps.pop(0)])

        outcomes = {
            'pool-e3': _outcome(ok=False, error_code='timeout', exit_code=1,
                                reply_text='', duration_ms=7),
            'pool-e2': _outcome(),
        }

        def proof(project_root, attempt_id, **kwargs):
            return _stop_proof(attempt_id, worktree=project_root)

        with mock.patch.object(dispatch_command, 'issue_bound_stop_proof',
                               side_effect=proof):
            code, receipt, _, _ = self._run(
                self._argv('--wp-id', 'WP-Z2', '--executors', str(executors)),
                select_effect=select_effect,
                run_effect=_runner_by_pool(outcomes))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['failed_attempts'], ())
        self.assertEqual(calls[1]['failed_attempts'],
                         (('EXEC-E3', 'pool-e3:model-e3'),))

    def test_attempt_started_stop_proof_distinguishes_three_cases(self):
        base_root = self.root
        proven = {
            'schema': 'bound-stop-proof/1', 'qualified_stop_proven': True,
            'checked_count': 1, 'owner_pid': 4321, 'reason': 'verified_stopped',
            'unproven_pids': []}
        unproven = {
            'schema': 'bound-stop-proof/1', 'qualified_stop_proven': False,
            'checked_count': 0, 'reason': 'launch_record_missing',
            'unproven_pids': []}
        cases = (
            ('proven', proven, _outcome(ok=False, error_code='timeout',
                                        exit_code=1, reply_text='',
                                        duration_ms=7),
             0, 2, (('EXEC-E3', 'pool-e3:model-e3'),), 'proven'),
            ('not_started', None, _outcome(ok=False, error_code='timeout',
                                           exit_code=1, reply_text='',
                                           duration_ms=7, process_spawned=False),
             2, 3, (), 'not_started'),
            ('unproven', unproven, _outcome(ok=False, error_code='timeout',
                                            exit_code=1, reply_text='',
                                            duration_ms=7),
             2, 1, None, 'unproven'),
        )
        for label, proof, first_outcome, expected_code, expected_runs, failed, status in cases:
            with self.subTest(case=label):
                self.root = base_root / label
                self.root.mkdir()
                quota = self._free_conflict_project(free_cost=0.5, paid_cost=0.8)
                calls, observed = self._observe_real_selection()
                outcomes = {'pool-e3': first_outcome, 'pool-e2': _outcome()}
                if proof is None:
                    proof_mock = mock.patch.object(
                        dispatch_command, 'issue_bound_stop_proof',
                        side_effect=AssertionError('must not be called'))
                else:
                    proof_mock = mock.patch.object(
                        dispatch_command, 'issue_bound_stop_proof',
                        side_effect=lambda root, attempt_id, **kw: {
                            **proof, 'attempt_id': attempt_id})
                with observed, proof_mock:
                    code, receipt, _, run_mock = self._run(
                        self._argv('--wp-id', 'WP-Z2', '--complexity', 'simple',
                                   '--quota-evidence', quota, audit_roles=None),
                        run_effect=_runner_by_pool(outcomes))
                self.assertEqual(code, expected_code, receipt)
                self.assertEqual(run_mock.call_count, expected_runs)
                self.assertEqual(len(calls), expected_runs)
                self.assertEqual(calls[0]['failed_attempts'], ())
                if label == 'proven':
                    self.assertEqual(calls[1]['failed_attempts'], failed)
                else:
                    self.assertTrue(all(call['failed_attempts'] == ()
                                        for call in calls))
                self.assertEqual(
                    receipt['escalation_trace'][0]['stop_proof_status'], status)
                if label == 'not_started':
                    self.assertEqual(
                        receipt['seats']['execution'][0]['role'], 'EXEC-E3')
                    self.assertEqual(
                        [row['stop_proof_status']
                         for row in receipt['escalation_trace'][:2]],
                        ['not_started', 'not_started'])
                if label == 'unproven':
                    self.assertEqual(receipt['escalation_blocked_reason'],
                                     'stop_proof_unproven')
                records, corrupt = load_dispatch_telemetry(self.root)
                self.assertEqual(corrupt, 0)
                if label == 'proven':
                    expected_records = [('EXEC-E3', False), ('EXEC-E2', True)]
                elif label == 'not_started':
                    expected_records = []
                else:
                    expected_records = [('EXEC-E3', False)]
                self.assertEqual(
                    [(row['role'], row['ok']) for row in records],
                    expected_records)

    def test_explicit_paid_conflict_refreshes_stale_free_with_budget_one(self):
        quota = self._free_conflict_project(free_cost=0.0, paid_cost=0.5)
        mark_stale(self.root, pool='pool-e3', model='model-e3',
                   reason='needs_refresh', now_ts=_NOW - 1)
        calls, observed = self._observe_real_selection()
        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                           '--probe-budget', '1', '--refresh-stale',
                           '--quota-evidence', quota, audit_roles=None),
                run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'free_first_conflict')
        self.assertEqual(run_mock.call_count, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls[0]['eligible_exec_roles']),
                         {'EXEC-E1', 'EXEC-E2', 'EXEC-E3'})
        self.assertEqual(calls[0]['probe_budget'], 1)
        self.assertEqual(calls[1]['eligible_exec_roles'], ('EXEC-E2',))
        self.assertEqual(calls[1]['probe_budget'], 0)
        self.assertIsNot(calls[0]['probe_budget_state'],
                         calls[1]['probe_budget_state'])
        self.assertEqual(calls[1]['probe_budget_state'],
                         calls[0]['probe_budget_state'])
        probed = ('pool-e3', 'model-e3', 'verified_isolated_write')
        self.assertIn(probed, calls[0]['probe_budget_state']['probed_keys'])
        self.assertEqual(self._probe_calls(), 1)

    def test_explicit_paid_conflict_does_not_treat_stale_free_as_available(self):
        quota = self._free_conflict_project(free_cost=0.0, paid_cost=0.5)
        mark_stale(self.root, pool='pool-e3', model='model-e3',
                   reason='needs_refresh', now_ts=_NOW - 1)
        code, receipt, _, run_mock = self._run(
            self._argv('--wp-id', 'WP-Z2', '--exec-roles', 'EXEC-E2',
                       '--probe-budget', '0', '--quota-evidence', quota,
                       audit_roles=None),
            run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
        self.assertNotEqual((receipt.get('hold') or {}).get('code'),
                            'free_first_conflict')

    def test_work_package_real_reselection_uses_fresh_selection_not_cached(self):
        quota = self._free_conflict_project(free_cost=0.0, paid_cost=0.5)
        calls, observed = self._observe_real_selection()
        outcomes = {
            'pool-e3': _outcome(ok=False, error_code='timeout', exit_code=1,
                                reply_text='', duration_ms=7),
            'pool-e2': _outcome(),
        }

        def proof(project_root, attempt_id, **kwargs):
            return _stop_proof(attempt_id, worktree=project_root)

        with observed, mock.patch.object(
                dispatch_command, 'issue_bound_stop_proof', side_effect=proof):
            code, receipt, _, run_mock = self._run(
                self._argv('--wp-id', 'WP-Z2', '--quota-evidence', quota,
                           audit_roles=None),
                run_effect=_runner_by_pool(outcomes))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call['exec_roles'] == () for call in calls))
        self.assertEqual(calls[0]['failed_attempts'], ())
        self.assertEqual(calls[1]['failed_attempts'],
                         (('EXEC-E3', 'pool-e3:model-e3'),))
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
        self.assertEqual(receipt['seats']['execution'][0]['pool'], 'pool-e2')

    def test_plan_draft_is_read_only_and_emits_truthful_receipt(self):
        self._plan_project()
        task = self.root / 'task.md'
        task.write_text('请制定只读方案。', encoding='utf-8')
        output, receipt_path = self.root / 'plan.md', self.root / 'receipt.json'
        seat = _seat('PLAN', 'pool-plan', 'model-plan', 'fam-plan')
        routing = {'purpose': 'plan', 'selected_role': 'PLAN',
                   'eligible_exec_roles': [], 'candidates': []}
        selection = _selection(audit=[seat])
        selection['package_routing'] = routing
        selection['allocation'] = {
            'audit_assignments': {'PLAN': {
                'backend_pool_id': 'pool-plan', 'model_id': 'model-plan',
                'origin_family': 'fam-plan'}},
            'package_routing': routing}

        def select_effect(*a, **kw):
            self.assertEqual(kw.get('purpose'), 'plan')
            self.assertEqual(kw.get('eligible_exec_roles'), ())
            self.assertEqual(kw.get('audit_roles'), ('PLAN',))
            self.assertIsNotNone(kw.get('quota_evidence'))
            return selection

        code, receipt, _, _ = self._run([
            'dispatch', '--plan-draft', '--task-file', str(task),
            '--project-root', str(self.root), '--now-ts', str(_NOW),
            '--output', str(output), '--receipt', str(receipt_path)],
            select_effect=select_effect,
            run_effect=lambda *a, **k: _outcome(reply_text='draft text'),
            patch_plan=True)
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt['read_only'])
        self.assertEqual(receipt['votes'], [])
        self.assertIsNone(receipt['approval'])
        self.assertEqual(receipt['plan_seat']['role'], 'PLAN')
        self.assertEqual(receipt['identity']['family'], 'fam-plan')
        self.assertIsNotNone(receipt['policy_digest'])
        self.assertEqual(receipt['package_routing'], routing)
        self.assertNotIn('reply_text', receipt['output'])
        self.assertEqual(output.read_text(encoding='utf-8'), 'draft text')
        self.assertEqual(
            json.loads(receipt_path.read_text(encoding='utf-8'))['schema'],
            'dispatch-plan-draft/1')

    def test_plan_draft_rejects_write_args_and_never_fakes_failure(self):
        quota = self._plan_project()
        task = self.root / 'task.md'
        code, receipt, _, _ = self._run([
            'dispatch', '--plan-draft', '--task-file', str(task),
            '--project-root', str(self.root), '--wp-id', 'WP-X',
            '--output', str(self.root / 'p.md'),
            '--receipt', str(self.root / 'r.json')], patch_plan=True)
        self.assertEqual(code, 2, receipt)
        self.assertEqual(receipt['status'], 'invalid_plan_draft_request')
        self.assertIn('wp_id', receipt['conflicts'])

        seat = _seat('PLAN', 'pool-plan', 'model-plan', 'fam-plan')
        code, receipt, _, _ = self._run([
            'dispatch', '--plan-draft', '--task-file', str(task),
            '--project-root', str(self.root), '--now-ts', str(_NOW),
            '--quota-evidence', quota, '--probe-budget', '0',
            '--output', str(self.root / 'p.md'),
            '--receipt', str(self.root / 'r.json')],
            select_effect=lambda *a, **k: _selection(audit=[seat]),
            run_effect=lambda *a, **k: _outcome(
                ok=False, error_code='boom', exit_code=1),
            patch_plan=True)
        self.assertEqual(code, 1, receipt)
        self.assertEqual(receipt['status'], 'draft_failed')
        self.assertEqual(receipt['output']['error_code'], 'boom')
        self.assertFalse((self.root / 'p.md').exists())
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]['role'], records[0]['source_kind'],
                          records[0]['ok']), ('PLAN', 'cli_dispatch', False))

    def test_plan_draft_real_selection_policy_quota_and_telemetry(self):
        quota = self._plan_project()
        task = self.root / 'task.md'
        task.write_text('请制定只读方案。', encoding='utf-8')
        policy_path = self.root / 'policy.json'
        policy_path.write_text(json.dumps({
            'schema': 'project-coop-config/1', 'project_id': 'policy-z2',
            'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2,
            'model_credit_multipliers': {'model-plan': 0.5}}), encoding='utf-8')
        output, receipt_path = self.root / 'plan.md', self.root / 'receipt.json'
        code, receipt, select_mock, run_mock = self._run([
            'dispatch', '--plan-draft', '--task-file', str(task),
            '--project-root', str(self.root), '--now-ts', str(_NOW),
            '--probe-budget', '0', '--quota-evidence', quota,
            '--policy', str(policy_path), '--output', str(output),
            '--receipt', str(receipt_path)],
            run_effect=lambda *a, **k: _outcome(reply_text='real draft text'),
            patch_plan=True)
        self.assertEqual(code, 0, receipt)
        self.assertIsNone(select_mock)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(receipt['status'], 'drafted')
        self.assertEqual(receipt['identity'], {
            'pool': 'pool-plan', 'model': 'model-plan', 'family': 'fam-plan'})
        expected = load_effective_config(
            self.root, project_config_path=policy_path)
        digest = compute_effective_governance_policy_digest(expected['effective'])
        self.assertEqual(receipt['policy_digest'], digest)
        self.assertEqual(receipt['project_id'], 'policy-z2')
        self.assertEqual(receipt['package_routing']['purpose'], 'plan')
        self.assertEqual(receipt['package_routing']['selected_role'], 'PLAN')
        self.assertEqual(receipt['probe_budget']['remaining'], 0)
        raw = output.read_bytes()
        self.assertEqual(raw, 'real draft text'.encode('utf-8'))
        self.assertEqual(receipt['output']['bytes'], len(raw))
        self.assertEqual(receipt['output']['sha256'],
                         hashlib.sha256(raw).hexdigest())
        self.assertNotIn('reply_text', receipt['output'])
        self.assertNotIn('real draft text', json.dumps(receipt, ensure_ascii=False))
        records, corrupt = load_dispatch_telemetry(self.root)
        self.assertEqual(corrupt, 0)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual((record['role'], record['source_kind'], record['ok']),
                         ('PLAN', 'cli_dispatch', True))
        self.assertEqual(record['policy_digest'], digest)
        self.assertIn('token_usage', record)
        self.assertIn('cost_estimate', record)

    def test_plan_draft_rejects_empty_semantic_and_exit_code_failures(self):
        base_root = self.root
        cases = (
            ('empty', {}, _outcome(ok=True, exit_code=0, reply_text='', stdout='')),
            ('nonzero_exit', {}, _outcome(ok=True, exit_code=1, reply_text='draft')),
            ('semantic', {'semantic_failure_patterns': ['approval request failed']},
             _outcome(ok=True, exit_code=0,
                      reply_text='approval request failed\n')),
            ('model_mismatch', {}, {**_outcome(reply_text='draft'),
                                    'observed_model_id': 'other-model'}),
        )
        for name, extra, outcome in cases:
            with self.subTest(case=name):
                self.root = base_root / name
                self.root.mkdir()
                quota = self._plan_project(executor_extra=extra or None)
                task = self.root / 'task.md'
                task.write_text('请制定只读方案。', encoding='utf-8')
                output = self.root / 'plan.md'
                code, receipt, select_mock, run_mock = self._run([
                    'dispatch', '--plan-draft', '--task-file', str(task),
                    '--project-root', str(self.root), '--now-ts', str(_NOW),
                    '--probe-budget', '0', '--quota-evidence', quota,
                    '--output', str(output),
                    '--receipt', str(self.root / 'receipt.json')],
                    run_effect=lambda *a, **k: dict(outcome),
                    patch_plan=True)
                self.assertEqual(code, 1, receipt)
                self.assertIsNone(select_mock)
                self.assertEqual(run_mock.call_count, 1)
                self.assertEqual(receipt['status'], 'draft_failed')
                self.assertFalse(output.exists())
                self.assertNotIn('reply_text', receipt['output'])
                records, _ = load_dispatch_telemetry(self.root)
                self.assertEqual(len(records), 1)
                self.assertEqual((records[0]['role'], records[0]['source_kind'],
                                  records[0]['ok']),
                                 ('PLAN', 'cli_dispatch', False))

    def test_plan_draft_rejects_non_readonly_profile_and_identity_mismatch(self):
        base_root = self.root
        cases = (
            ('non_readonly', {'readonly': False, 'executor_extra': None},
             'plan_profile_not_readonly'),
            ('resolved_mismatch', {'readonly': True,
                                   'executor_extra': {'resolved_model': 'other'}},
             'plan_seat_unavailable'),
        )
        for name, options, expected_code in cases:
            with self.subTest(case=name):
                self.root = base_root / name
                self.root.mkdir()
                quota = self._plan_project(**options)
                task = self.root / 'task.md'
                task.write_text('请制定只读方案。', encoding='utf-8')
                output = self.root / 'plan.md'
                code, receipt, select_mock, run_mock = self._run([
                    'dispatch', '--plan-draft', '--task-file', str(task),
                    '--project-root', str(self.root), '--now-ts', str(_NOW),
                    '--probe-budget', '0', '--quota-evidence', quota,
                    '--output', str(output),
                    '--receipt', str(self.root / 'receipt.json')],
                    run_effect=lambda *a, **k: _outcome(reply_text='draft'),
                    patch_plan=True)
                self.assertEqual(code, 1, receipt)
                self.assertIsNone(select_mock)
                self.assertEqual(run_mock.call_count, 0)
                self.assertEqual(receipt['code'], expected_code)
                self.assertFalse(output.exists())
                records, _ = load_dispatch_telemetry(self.root)
                self.assertEqual(records, [])

    def _write_executor_specs(self, count, chars=120):
        spec_dir = self.root / '.trellis' / 'spec'
        spec_dir.mkdir(parents=True, exist_ok=True)
        for index in range(count):
            (spec_dir / f'executor-spec-{index}.md').write_text(
                '# Work package spec\n' + 'x' * chars, encoding='utf-8')
        return count

    def _free_first_trellis_project(self, *, cost_mode='free_first_weighted',
                                    include_e1=False, e1_cost=0.5):
        return self._free_conflict_project(
            free_cost=0.0, paid_cost=0.5, include_e1=include_e1,
            e1_cost=e1_cost,
            extra_config={'enabled_plugins': ['project_spec.trellis'],
                          'cost_balance_mode': cost_mode})

    def test_hard_min_rank_stacks_cli_and_prompt_complexity_monotonically(self):
        quota = self._free_first_trellis_project()
        packages = [_strict_package(
            'WP-LOW', trait='test_scaffold',
            write_set=['synodx/low.py'])]
        task_text = _task_with_write_set(
            'synodx/low.py', extra_lines='complexity: complex\n\n')
        _write_trellis_task(self.root, 'strict-task', packages, task_text)
        argv = self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-LOW',
                          '--complexity', 'simple', '--quota-evidence', quota)
        args = self.parser.parse_args(argv)
        task_prompt = load_task_prompt(self.root / 'task.md')
        self.assertEqual(dispatch_command._hard_min_rank(args, task_prompt), 3)
        code, receipt, _, run_mock = self._run(
            argv, run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 1, receipt)
        self.assertEqual(run_mock.call_count, 0)
        self.assertEqual(receipt['trellis_package']['min_exec_rank'], 3)
        self.assertEqual(receipt['complexity_routing']['classification']['complexity'],
                         'simple')

    def test_pure_task_prompt_ignores_injected_specs_and_inline_attachment(self):
        quota = self._free_first_trellis_project()
        self._write_executor_specs(1, chars=2600)
        (self.root / 'attachment.md').write_text(
            'architecture redesign\ncomplexity: complex\n', encoding='utf-8')
        packages = [_strict_package(
            'WP-LOW', trait='test_scaffold',
            write_set=['synodx/low.py'])]
        task_text = _task_with_write_set('synodx/low.py')
        _write_trellis_task(self.root, 'strict-task', packages, task_text)
        argv = self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-LOW',
                          '--inline-file', 'attachment.md',
                          '--quota-evidence', quota)
        args = self.parser.parse_args(argv)
        task_prompt = load_task_prompt(self.root / 'task.md')
        self.assertEqual(dispatch_command._hard_min_rank(args, task_prompt), 1)
        code, receipt, _, run_mock = self._run(
            argv, run_effect=lambda *a, **k: _outcome())
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        routing = receipt['complexity_routing']
        self.assertEqual(routing['initial_roles'], ['EXEC-E3'])
        self.assertEqual(routing['classification']['complexity'], 'simple')
        self.assertEqual(
            routing['classification']['metrics']['prompt_chars'],
            len(task_prompt))
        self.assertEqual(receipt['trellis_package']['min_exec_rank'], 1)
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E3')

    def test_spec_count_4_5_free_first_auto_escalate_suppresses_trellis_hint(self):
        for spec_count in (4, 5):
            with self.subTest(spec_count=spec_count):
                self.setUp()
                quota = self._free_first_trellis_project()
                self._write_executor_specs(spec_count)
                code, receipt, _, _ = self._run(
                    self._argv('--exec-roles', 'auto', '--complexity', 'auto',
                               '--quota-evidence', quota, audit_roles=None),
                    run_effect=lambda *a, **k: _outcome())
                routing = receipt['complexity_routing']
                self.assertEqual(code, 0, receipt)
                self.assertEqual(routing['trellis_spec_count'], spec_count)
                self.assertEqual(routing['initial_roles'], ['EXEC-E3'])
                self.assertEqual(routing['escalation_chain'],
                                 ['EXEC-E3', 'EXEC-E2', 'EXEC-E1'])
                self.assertEqual(routing['trellis_hint_suppressed_reason'],
                                 'free_first_weighted_auto_escalate')

    def test_spec_count_4_5_no_auto_escalate_or_weighted_promotes_medium(self):
        cases = (
            ('no_auto_escalate', 'free_first_weighted',
             ['--no-auto-escalate']),
            ('weighted_then_cost', 'weighted_then_cost', []),
        )
        for spec_count in (2, 4, 5):
            for name, cost_mode, extra in cases:
                with self.subTest(spec_count=spec_count, case=name):
                    self.setUp()
                    quota = self._free_first_trellis_project(cost_mode=cost_mode)
                    self._write_executor_specs(spec_count)
                    code, receipt, _, _ = self._run(
                        self._argv('--exec-roles', 'auto', '--complexity', 'auto',
                                   '--quota-evidence', quota, audit_roles=None,
                                   *extra),
                        run_effect=lambda *a, **k: _outcome())
                    routing = receipt['complexity_routing']
                    self.assertEqual(code, 0, receipt)
                    self.assertEqual(routing['initial_roles'], ['EXEC-E2'])
                    self.assertEqual(routing['classification']['complexity'],
                                     'medium')
                    self.assertIsNone(
                        routing.get('trellis_hint_suppressed_reason'))

    def test_strict_test_scaffold_floor_suppresses_trellis_hint(self):
        quota = self._free_first_trellis_project(
            cost_mode='weighted_then_cost')
        self._write_executor_specs(5)
        packages = [_strict_package(
            'WP-LOW', trait='test_scaffold',
            write_set=['synodx/low.py'])]
        _write_trellis_task(self.root, 'strict-task', packages,
                            _task_with_write_set('synodx/low.py'))
        code, receipt, _, run_mock = self._run(
            self._argv('--trellis-task', 'strict-task', '--wp-id', 'WP-LOW',
                       '--quota-evidence', quota),
            run_effect=lambda *a, **k: _outcome())
        routing = receipt['complexity_routing']
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(receipt['trellis_context']['spec_count'], 5)
        self.assertEqual(receipt['trellis_package']['min_exec_rank'], 1)
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E3')
        self.assertEqual(routing['initial_roles'], ['EXEC-E3'])
        self.assertEqual(routing['trellis_hint_suppressed_reason'],
                         'strict_package_floor_e3')

    def test_strict_higher_package_floors_enforce_min_rank(self):
        cases = (('adapter_integration', 2), ('high_risk_contract', 3))
        for trait, expected_rank in cases:
            with self.subTest(trait=trait):
                self.setUp()
                quota = self._free_first_trellis_project(include_e1=True)
                self._write_executor_specs(4)
                wp_id = f'WP-{trait.upper()}'
                packages = [_strict_package(
                    wp_id, trait=trait, write_set=['synodx/low.py'])]
                _write_trellis_task(
                    self.root, 'strict-task', packages,
                    _task_with_write_set('synodx/low.py'))
                code, receipt, _, run_mock = self._run(
                    self._argv('--trellis-task', 'strict-task', '--wp-id', wp_id,
                               '--quota-evidence', quota),
                    run_effect=lambda *a, **k: _outcome())
                self.assertEqual(code, 0, receipt)
                self.assertEqual(run_mock.call_count, 1)
                self.assertEqual(receipt['trellis_package']['min_exec_rank'],
                                 expected_rank)
                expected_role = 'EXEC-E3' if trait == 'adapter_integration' else 'EXEC-E1'
                self.assertEqual(receipt['seats']['execution'][0]['role'],
                                 expected_role)
                if trait == 'adapter_integration':
                    self.assertEqual(
                        receipt['cascade_routing']['free_trial_min_rank'], 1)
                else:
                    self.assertIsNone(
                        receipt['cascade_routing']['free_trial_min_rank'])
                routing = receipt['complexity_routing']
                self.assertIsNone(routing.get('trellis_hint_suppressed_reason'))
                # Floor >= 2 does not suppress the hint: spec_count 4 raises
                # simple to medium, so domain_module starts at EXEC-E2 while
                # adapter_integration starts at free EXEC-E3 under default policy.
                expected_initial = ['EXEC-E3'] if trait == 'adapter_integration' else ['EXEC-E2']
                self.assertEqual(routing.get('initial_roles'), expected_initial)
                self.assertNotEqual(
                    routing.get('trellis_hint_suppressed_reason'),
                    'free_first_weighted_auto_escalate')
        for label, extra_cfg, extra_args in (
            ('restricted_traits',
             {'cascade_routing_policy': {
                 'free_first_try_traits': ['test_scaffold', 'fixture_generation']}},
             []),
            ('weighted_then_cost',
             {'cost_balance_mode': 'weighted_then_cost'},
             []),
            ('no_auto_escalate', {}, ['--no-auto-escalate']),
        ):
            with self.subTest(control=label):
                self.setUp()
                quota = self._free_conflict_project(
                    free_cost=0.0, paid_cost=0.5,
                    extra_config={'enabled_plugins': ['project_spec.trellis'],
                                  **extra_cfg})
                self._write_executor_specs(4)
                packages = [_strict_package(
                    'WP-ADAPTER_INTEGRATION', trait='adapter_integration',
                    write_set=['synodx/low.py'])]
                _write_trellis_task(
                    self.root, 'strict-task', packages,
                    _task_with_write_set('synodx/low.py'))
                code, ctrl, _, _ = self._run(
                    self._argv('--trellis-task', 'strict-task', '--wp-id',
                               'WP-ADAPTER_INTEGRATION', '--quota-evidence',
                               quota, *extra_args),
                    run_effect=lambda *a, **k: _outcome())
                self.assertEqual(code, 0, ctrl)
                self.assertEqual(ctrl['seats']['execution'][0]['role'], 'EXEC-E2')

    def test_real_package_free_e3_failure_escalates_to_paid_e2(self):
        # WP-CF-TESTS: 升级快照校验要求真实 Git 仓库（rev-parse/HEAD 有效），
        # 先初始化真实 .git，再让夹具写入 .git/synodx/ 配置。
        for git_args in (
            ['init'],
            ['config', 'user.email', 't@example.com'],
            ['config', 'user.name', 't'],
            ['commit', '--allow-empty', '-m', 'init'],
        ):
            subprocess.run(['git', '-C', str(self.root), *git_args],
                           check=True, capture_output=True)
        quota = self._free_first_trellis_project()
        self._write_executor_specs(2)
        packages = [_strict_package(
            'WP-SCAFFOLD', trait='test_scaffold',
            write_set=['synodx/low.py'])]
        _write_trellis_task(
            self.root, 'free-first-task', packages,
            _task_with_write_set('synodx/low.py'))
        calls, observed = self._observe_real_selection()
        outcomes = {
            'pool-e3': _outcome(ok=False, error_code='timeout', exit_code=1,
                                reply_text='', duration_ms=7),
            'pool-e2': _outcome(),
        }

        def run_with_bound_launch(runnable, prompt, exec_root, **kwargs):
            binding = kwargs.get('attempt_launch_record') or {}
            if binding.get('attempt_id'):
                register_attempt_launch(
                    self.root, attempt_id=binding['attempt_id'],
                    owner_pid=_dead_pid(), create_time_ns=123456,
                    worktree_path=binding['worktree_path'])
            return outcomes.get(runnable.get('pool'), _outcome())

        with observed:
            code, receipt, _, run_mock = self._run(
                self._argv('--trellis-task', 'free-first-task',
                           '--wp-id', 'WP-SCAFFOLD', '--quota-evidence', quota,
                           audit_roles=None),
                run_effect=run_with_bound_launch)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['failed_attempts'], ())
        self.assertEqual(calls[1]['failed_attempts'],
                         (('EXEC-E3', 'pool-e3:model-e3'),))
        trace = receipt['escalation_trace']
        self.assertEqual((trace[0]['role'], trace[0]['status'],
                          trace[0]['stop_proof_status']),
                         ('EXEC-E3', 'failed', 'proven'))
        stop_proof = issue_bound_stop_proof(
            self.root, receipt['dispatch_id'] + ':a1',
            expected_worktree=str(self.root))
        self.assertIs(stop_proof['qualified_stop_proven'], True)
        self.assertEqual((trace[1]['role'], trace[1]['status']),
                         ('EXEC-E2', 'ok'))
        self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
        self.assertEqual(receipt['package_routing']['selected_role'], 'EXEC-E2')


if __name__ == '__main__':
    unittest.main()
