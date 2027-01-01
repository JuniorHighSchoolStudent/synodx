"""Tests for confirmed process_exited recovery of canonical working-tree audit seats."""
import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli import dispatch_working_tree_retry as retry_mod

_DROP = object()


class AuditSeatExitRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        policy = {'effective': {'audit_capability_policy': {
            'audit_auto_failover_enabled': True, 'audit_max_failover_attempts': 1}}}
        self._policy_patch = mock.patch.object(
            retry_mod, 'load_effective_config', return_value=policy)
        self._policy_patch.start()
        self.addCleanup(self._policy_patch.stop)

    def _setup_case(self, role: str = 'REVIEW-1', *, seed_files: bool = True):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / 'repo'
        root.mkdir()
        subprocess.run(['git', '-C', str(root), 'init'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(root), 'config', 'user.email', 't@example.com'], check=True)
        subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'T'], check=True)
        (root / 'src.py').write_text('value = 1\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(root), 'add', 'src.py'], check=True)
        subprocess.run(['git', '-C', str(root), 'commit', '-m', 'init'], check=True, capture_output=True)
        (root / 'src.py').write_text('value = 2\n', encoding='utf-8')
        run_dir = root / '.runtime' / 'self-host-audits' / 'run-1'
        run_dir.mkdir(parents=True)
        anchor = retry_mod.compute_working_tree_anchor(root, ['src.py'])
        args = SimpleNamespace(
            project_root=str(root), working_tree=True, working_tree_audit=False,
            _auto_preallocated_pool=True, _review_only=True, audit_exec_seat=role,
            audit_seat_model='model-a', audit_seat_pool='pool-a',
            wave_id='wave-1', logical_audit_id=f'wave-1:WP-1:{role}',
            code_anchor=anchor['code_anchor'], write_set=['src.py'],
            raw_output=str(run_dir / f'{role}-raw.md'),
            wp_audit_receipt=str(run_dir / f'{role}-wp-receipt.json'),
            receipt=str(run_dir / f'{role}-dispatch-receipt.json'),
            attempt_id='attempt-1', _audit_attempt_id='attempt-1', attempt_index=1,
            _probe_budget_state=None,
        )
        if seed_files:
            Path(args.raw_output).write_text('old raw output', encoding='utf-8')
            Path(args.wp_audit_receipt).write_text(json.dumps({'verdict': None}), encoding='utf-8')
            Path(args.receipt).write_text(
                json.dumps({'status': 'dispatched', 'dispatch_id': 'old-dispatch-file'}),
                encoding='utf-8')
        return root, args, run_dir, anchor

    def _failure_rec(self, args, role=None, rec_extra=None, exec_extra=None):
        rec = {
            'status': 'dispatched', 'dispatch_id': 'dispatch-old', 'attempt_id': 'attempt-old',
            'logical_audit_id': args.logical_audit_id, 'wave_id': args.wave_id,
            'process_spawned': True,
            'execution': {
                'error_code': 'process_exited', 'exit_code': 1,
                'qualified_stop_proven': True, 'semantic_state': 'failed',
                'executed_seat': {
                    'role': role or args.audit_exec_seat, 'model_id': args.audit_seat_model,
                    'pool': 'pool-a', 'family': 'fam-a'},
            },
        }
        if rec_extra:
            rec.update(rec_extra)
        if exec_extra:
            for key, value in exec_extra.items():
                if value is _DROP:
                    rec['execution'].pop(key, None)
                else:
                    rec['execution'][key] = value
        return rec

    def _success_rec(self, args, role=None):
        return {
            'status': 'completed', 'dispatch_id': 'dispatch-new', 'attempt_id': 'attempt-new',
            'logical_audit_id': args.logical_audit_id, 'wave_id': args.wave_id,
            'process_spawned': True,
            'execution': {
                'exit_code': 0, 'semantic_state': 'ok', 'qualified_stop_proven': True,
                'executed_seat': {
                    'role': role or args.audit_exec_seat, 'model_id': args.audit_seat_model,
                    'pool': 'pool-a', 'family': 'fam-a'},
            },
        }

    def _invoke_failing(self, args, rec, *, max_probe_rounds=3):
        calls = []

        def fake(seat_args):
            calls.append({
                'attempt_id': getattr(seat_args, 'attempt_id', None),
                '_audit_attempt_id': getattr(seat_args, '_audit_attempt_id', None),
                'attempt_index': getattr(seat_args, 'attempt_index', None),
            })
            return copy.deepcopy(rec), 2

        outcome, code = retry_mod._invoke_seat_with_cold_start_retry(
            args, fake, max_probe_rounds=max_probe_rounds)
        return outcome, code, calls

    def _assert_no_recovery_artifacts(self, run_dir: Path) -> None:
        self.assertEqual(list(run_dir.glob('*exit-recovery*')), [])
        self.assertEqual([p for p in run_dir.iterdir() if p.is_dir() and '-first-attempt-' in p.name], [])
        self.assertEqual(list(run_dir.glob('*-failed-dispatch-*.json')), [])

    def test_confirmed_stop_exit_recovers_once_and_preserves_originals(self) -> None:
        root, args, run_dir, anchor = self._setup_case()
        fail_rec = self._failure_rec(args)
        calls = []

        def fake(seat_args):
            calls.append({
                'attempt_id': getattr(seat_args, 'attempt_id', None),
                '_audit_attempt_id': getattr(seat_args, '_audit_attempt_id', None),
                'attempt_index': getattr(seat_args, 'attempt_index', None),
            })
            if len(calls) == 1:
                return copy.deepcopy(fail_rec), 2
            seat_args.attempt_id = 'attempt-new'
            seat_args._audit_attempt_id = 'attempt-new'
            Path(seat_args.raw_output).write_text('new raw output', encoding='utf-8')
            Path(seat_args.wp_audit_receipt).write_text(
                json.dumps({'verdict': 'PASS'}), encoding='utf-8')
            return self._success_rec(args), 0

        outcome, code = retry_mod._invoke_seat_with_cold_start_retry(args, fake)
        self.assertEqual(code, 0)
        self.assertEqual(outcome['status'], 'completed')
        self.assertIs(outcome['process_spawned'], True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['attempt_id'], 'attempt-1')
        self.assertIsNone(calls[1]['attempt_id'])
        self.assertIsNone(calls[1]['_audit_attempt_id'])
        self.assertEqual(calls[1]['attempt_index'], 2)
        self.assertEqual(args.logical_audit_id, 'wave-1:WP-1:REVIEW-1')
        self.assertEqual(args.attempt_id, 'attempt-new')
        standard = json.loads(Path(args.receipt).read_text(encoding='utf-8'))
        self.assertEqual(standard['status'], 'completed')
        self.assertEqual(standard['logical_audit_id'], args.logical_audit_id)
        markers = list(run_dir.glob('*exit-recovery.marker.json'))
        self.assertEqual(len(markers), 1)
        marker = json.loads(markers[0].read_text(encoding='utf-8'))
        self.assertEqual(marker['wave_id'], 'wave-1')
        self.assertEqual(marker['logical_audit_id'], 'wave-1:WP-1:REVIEW-1')
        self.assertEqual(marker['code_anchor'], anchor['code_anchor'])
        self.assertEqual(marker['working_tree_sha256'], anchor['working_tree_sha256'])
        archives = [p for p in run_dir.iterdir() if p.is_dir() and '-first-attempt-' in p.name]
        self.assertEqual(len(archives), 1)
        self.assertEqual((archives[0] / 'REVIEW-1-raw.md').read_text(encoding='utf-8'), 'old raw output')
        self.assertIn('old-dispatch-file', (archives[0] / 'REVIEW-1-dispatch-receipt.json').read_text(encoding='utf-8'))
        self.assertIn('"verdict": null', (archives[0] / 'REVIEW-1-wp-receipt.json').read_text(encoding='utf-8'))
        histories = list(run_dir.glob('*-failed-dispatch-*.json'))
        self.assertEqual(len(histories), 1)
        self.assertEqual(json.loads(histories[0].read_text(encoding='utf-8')), fail_rec)

    def test_explicit_vote_or_veto_blocks_retry(self) -> None:
        cases = (
            ('top_verdict', {'verdict': 'CHANGES_REQUESTED'}, None),
            ('exec_veto', None, {'verdict': 'BLOCK'}),
            ('vote_field', {'vote': 'SUPPORT'}, None),
            ('wp_verdict', None, None),
        )
        for name, rec_extra, exec_extra in cases:
            with self.subTest(name=name):
                _root, args, run_dir, _anchor = self._setup_case()
                if name == 'wp_verdict':
                    Path(args.wp_audit_receipt).write_text(
                        json.dumps({'verdict': 'CHANGES_REQUESTED'}), encoding='utf-8')
                rec = self._failure_rec(args, rec_extra=rec_extra, exec_extra=exec_extra)
                outcome, code, calls = self._invoke_failing(args, rec)
                self.assertEqual(code, 2)
                self.assertEqual(outcome['execution']['error_code'], 'process_exited')
                self.assertEqual(len(calls), 1)
                self._assert_no_recovery_artifacts(run_dir)

    def test_cancellation_blocks_retry(self) -> None:
        cases = (
            ('top_cancelled', {'cancelled': True}, None),
            ('exec_cancelled', None, {'cancelled': True}),
            ('cancel_code', {'error_code': 'cancelled_by_user'}, None),
        )
        for name, rec_extra, exec_extra in cases:
            with self.subTest(name=name):
                _root, args, run_dir, _anchor = self._setup_case()
                rec = self._failure_rec(args, rec_extra=rec_extra, exec_extra=exec_extra)
                outcome, code, calls = self._invoke_failing(args, rec)
                self.assertEqual(code, 2)
                self.assertEqual(outcome['status'], 'dispatched')
                self.assertEqual(len(calls), 1)
                self._assert_no_recovery_artifacts(run_dir)

    def test_unproven_or_unknown_stop_blocks_retry(self) -> None:
        cases = (
            ('unproven', None, {'qualified_stop_proven': False}),
            ('missing_stop', None, {'qualified_stop_proven': _DROP}),
            ('zero_exit', None, {'exit_code': 0}),
            ('missing_exit', None, {'exit_code': _DROP}),
            ('wrong_error', None, {'error_code': 'timeout'}),
        )
        for name, rec_extra, exec_extra in cases:
            with self.subTest(name=name):
                _root, args, run_dir, _anchor = self._setup_case()
                rec = self._failure_rec(args, rec_extra=rec_extra, exec_extra=exec_extra)
                _outcome, _code, calls = self._invoke_failing(args, rec)
                self.assertEqual(len(calls), 1)
                self._assert_no_recovery_artifacts(run_dir)

    def test_actual_working_tree_drift_blocks_retry(self) -> None:
        root, args, run_dir, _anchor = self._setup_case()
        (root / 'src.py').write_text('value = 3\n', encoding='utf-8')
        rec = self._failure_rec(args)
        _outcome, _code, calls = self._invoke_failing(args, rec)
        self.assertEqual(len(calls), 1)
        self._assert_no_recovery_artifacts(run_dir)

    def test_auto_retry_disabled_or_unknown_policy_blocks_retry(self) -> None:
        cases = (
            ('disabled', {'effective': {'audit_capability_policy': {
                'audit_auto_failover_enabled': False, 'audit_max_failover_attempts': 1}}}, False),
            ('exhausted', {'effective': {'audit_capability_policy': {
                'audit_auto_failover_enabled': True, 'audit_max_failover_attempts': 0}}}, False),
            ('missing_policy', {'effective': {}}, False),
            ('config_error', OSError('config unavailable'), True),
        )
        for name, payload, is_error in cases:
            with self.subTest(name=name):
                _root, args, run_dir, _anchor = self._setup_case()
                rec = self._failure_rec(args)
                if is_error:
                    patcher = mock.patch.object(retry_mod, 'load_effective_config', side_effect=payload)
                else:
                    patcher = mock.patch.object(retry_mod, 'load_effective_config', return_value=payload)
                with patcher:
                    _outcome, _code, calls = self._invoke_failing(args, rec)
                self.assertEqual(len(calls), 1)
                self._assert_no_recovery_artifacts(run_dir)

    def test_consecutive_same_seat_failure_stops_without_third_call(self) -> None:
        for max_rounds in (3, 5):
            with self.subTest(max_probe_rounds=max_rounds):
                _root, args, run_dir, _anchor = self._setup_case()
                calls = []

                def fake(_seat_args):
                    calls.append(len(calls) + 1)
                    rec = self._failure_rec(args)
                    rec['dispatch_id'] = f'dispatch-{len(calls)}'
                    rec['attempt_id'] = f'attempt-{len(calls)}'
                    return rec, 2

                outcome, code = retry_mod._invoke_seat_with_cold_start_retry(
                    args, fake, max_probe_rounds=max_rounds)
                self.assertEqual(len(calls), 2)
                self.assertEqual(code, 2)
                self.assertEqual(outcome['status'], 'dispatched')
                self.assertEqual(len(list(run_dir.glob('*exit-recovery.marker.json'))), 1)
                self.assertEqual(len(list(run_dir.glob('*-failed-dispatch-*.json'))), 1)

    def test_technical_failure_and_format_error_alternation_never_exceeds_two_calls(self) -> None:
        for order in ('technical_first', 'format_first_with_spawn', 'format_first_unknown_spawn'):
            with self.subTest(order=order):
                _root, args, run_dir, _anchor = self._setup_case()
                calls = []
                first_rec = self._failure_rec(args)

                def fake(_seat_args):
                    calls.append(len(calls) + 1)
                    if order == 'technical_first':
                        if len(calls) == 1:
                            return copy.deepcopy(first_rec), 2
                        err = ValueError('audit_verdict_invalid')
                        err._process_spawned = True
                        raise err
                    if len(calls) == 1:
                        err = ValueError('audit_verdict_invalid')
                        if order == 'format_first_with_spawn':
                            err._process_spawned = True
                        raise err
                    rec = self._failure_rec(args)
                    rec['dispatch_id'] = 'dispatch-second'
                    return rec, 2

                outcome, code = retry_mod._invoke_seat_with_cold_start_retry(args, fake)
                self.assertEqual(len(calls), 2)
                self.assertIn(code, (1, 2))
                self.assertIsInstance(outcome, dict)
                self.assertLessEqual(len(calls), 2)

    def test_archive_failure_and_existing_marker_stop_without_retry(self) -> None:
        _root, args, run_dir, _anchor = self._setup_case()
        rec = self._failure_rec(args)
        with mock.patch.object(retry_mod, '_atomic_write_file_bytes', side_effect=OSError('disk full')):
            outcome, code, calls = self._invoke_failing(args, rec)
        self.assertEqual(len(calls), 1)
        self.assertEqual(code, 2)
        self.assertEqual(outcome['status'], 'dispatched')
        self.assertEqual(Path(args.raw_output).read_text(encoding='utf-8'), 'old raw output')
        self.assertIn('old-dispatch-file', Path(args.receipt).read_text(encoding='utf-8'))
        self.assertEqual(len(list(run_dir.glob('*exit-recovery.marker.json'))), 1)

        _root2, args2, run_dir2, _anchor2 = self._setup_case()
        marker_path = run_dir2 / 'REVIEW-1-exit-recovery.marker.json'
        calls2 = []

        def fake_with_marker(_seat_args):
            calls2.append(1)
            marker_path.write_text('occupied', encoding='utf-8')
            return self._failure_rec(args2), 2

        outcome2, code2 = retry_mod._invoke_seat_with_cold_start_retry(args2, fake_with_marker)
        self.assertEqual(len(calls2), 1)
        self.assertEqual(code2, 2)
        self.assertEqual(outcome2['status'], 'dispatched')
        self.assertEqual(marker_path.read_text(encoding='utf-8'), 'occupied')

    def test_reentry_reads_original_without_extra_dispatch_or_overwrite(self) -> None:
        _root, args, run_dir, _anchor = self._setup_case()
        fail_rec = self._failure_rec(args)
        calls = []

        def fake(seat_args):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                return copy.deepcopy(fail_rec), 2
            seat_args.attempt_id = 'attempt-new'
            seat_args._audit_attempt_id = 'attempt-new'
            return self._success_rec(args), 0

        outcome, code = retry_mod._invoke_seat_with_cold_start_retry(args, fake)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        receipt_bytes = Path(args.receipt).read_bytes()

        def should_not_dispatch(_seat_args):
            raise AssertionError('reentry must not dispatch')

        reentered, reentry_code = retry_mod._invoke_seat_with_cold_start_retry(args, should_not_dispatch)
        self.assertEqual(reentry_code, 2)
        self.assertEqual(reentered['status'], 'dispatched')
        self.assertEqual(reentered['dispatch_id'], 'dispatch-old')
        self.assertEqual(Path(args.receipt).read_bytes(), receipt_bytes)

        args.wave_id = 'wave-changed'
        changed, changed_code = retry_mod._invoke_seat_with_cold_start_retry(args, should_not_dispatch)
        self.assertEqual(changed_code, 2)
        self.assertEqual(changed['code'], 'audit_seat_exit_recovery_binding_mismatch')
        self.assertEqual(Path(args.receipt).read_bytes(), receipt_bytes)
        self.assertEqual(len(list(run_dir.glob('*exit-recovery.marker.json'))), 1)

    def test_noncanonical_seats_do_not_enter_recovery(self) -> None:
        mutations = (
            ('not_working_tree', {'working_tree': False}),
            ('not_auto_preallocated', {'_auto_preallocated_pool': False}),
            ('not_review_only', {'_review_only': False}),
            ('missing_audit_model', {'audit_seat_model': None}),
            ('missing_wave', {'wave_id': None}),
            ('missing_logical_id', {'logical_audit_id': None}),
        )
        for name, attrs in mutations:
            with self.subTest(name=name):
                _root, args, run_dir, _anchor = self._setup_case()
                for key, value in attrs.items():
                    setattr(args, key, value)
                rec = self._failure_rec(args)
                _outcome, _code, calls = self._invoke_failing(args, rec)
                self.assertEqual(len(calls), 1)
                self._assert_no_recovery_artifacts(run_dir)


if __name__ == '__main__':
    unittest.main()
