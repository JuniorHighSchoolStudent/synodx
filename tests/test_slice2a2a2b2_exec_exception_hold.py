"""Slice 2A-2a-2B-2 tests: exception-path hold emission, 4-ID trace & short-write-safe create."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from unittest import mock

from synodx.interfaces.cli import audit_wave_artifacts as awart
from synodx.interfaces.cli import audit_wave_dispatch_loop as awdl
from synodx.interfaces.cli import audit_wave_execution as awe
from synodx.interfaces.cli import audit_wave_shortage_dispatch as awsd
from synodx.interfaces.cli import dispatch_wave_validation as dwv
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks

_SEAT_F = {'profile_id': 'p1:m1', 'pool': 'p1', 'model': 'm1', 'family': 'openai-gpt'}
_SEAT_A = {'profile_id': 'p2:m2', 'pool': 'p2', 'model': 'm2', 'family': 'google-gemini'}


def _make_hooks() -> _AuditWaveHooks:
    noop = lambda *a, **kw: None
    return _AuditWaveHooks(
        select_remaining=noop, select_remaining_strict=noop, select_for_state=noop,
        add_auto_advisory_requests=noop, build_role_requirements=noop,
        collect_occupancy=noop, plan_package_subset=noop, execute_single_audit=noop,
        try_wave_failure_recovery=lambda *a, **kw: False,
        publish_terminal_seat_artifacts=awart._publish_terminal_seat_artifacts,
        confirm_optional_cap=noop, plan_advisory_picks=noop,
    )


def _wp_state(
    *,
    advisory_role_sources: dict[str, str] | None = None,
    locked_advisory_costs: dict[str, float] | None = None,
) -> dict[str, Any]:
    return {
        'wave_id': 'wave-2b2-test',
        'effective_formal_roles': ['REVIEW-1', 'SUP-1'],
        'remaining_roles': [], 'remaining_advisory_roles': [],
        'advisory_role_sources': dict(advisory_role_sources or {}),
        'locked_advisory_costs': dict(locked_advisory_costs or {}),
        'locked_advisory_cost': sum((locked_advisory_costs or {}).values()),
        'spent_advisory_attempts': {}, 'spent_advisory_cost': 0.0,
        'formal_expected_cost': 10.0, 'advisory_paid_cost_cap_ratio': 0.20,
        'audit_capability_policy': {'allow_auto_overflow_to_readonly_repo': False},
        'role_requirements': {}, 'reasons': [],
        'shortage_triggered': False, 'shortage_aborted': False,
        'shortage_resolution': None, 'shortage_capability_snapshot': None,
        'effective_policy_digest': 'pol-1',
        'locked_formal_profiles': {}, 'locked_advisory_profiles': {},
        'omitted_optional_advisory_roles': [], 'advisory_cap_hold': None,
        'attempt_counts': {}, 'failover_attempt_records': {},
    }


def _blocked_exc(*, spawned: Any = False, code: str = 'overflow_to_readonly_repo_blocked') -> ValueError:
    exc = ValueError(code)
    exc.code = code  # type: ignore[attr-defined]
    if spawned != 'MISSING':
        exc._process_spawned = spawned  # type: ignore[attr-defined]
    return exc


def _req(root: Path, stem: str) -> argparse.Namespace:
    return argparse.Namespace(
        raw_output=str(root / f'{stem}-raw.md'),
        receipt=str(root / f'{stem}-receipt.json'),
        wp_audit_receipt=str(root / f'{stem}-wp.json'),
        task_file=str(root / f'{stem}-task.md'),
    )


def _done_future(value: dict[str, Any]) -> Future:
    fut: Future = Future()
    fut.set_result(value)
    return fut


def _completed_formal() -> dict[str, dict[str, Any]]:
    return {
        'REVIEW-1': {'status': 'completed', 'profile_id': 'p1:m1', 'receipt': 'r.json'},
        'SUP-1': {'status': 'completed', 'profile_id': 'p3:m3', 'receipt': 's.json'},
    }


class Slice2A2a2B2ExecExceptionHoldTests(unittest.TestCase):
    """AC-1, AC-2, AC-3 for exception-path hold emission & short-write-safe persistence."""

    def test_ac1_purity_strict_gate_attempt_zero_normalization_and_physical_override(self) -> None:
        meta = {'profile_id': 'p1:m1', 'pool': 'p1', 'model_id': 'm1', 'origin_family': 'openai-gpt'}
        for label, spawned, code in (
            ('true', True, 'overflow_to_readonly_repo_blocked'),
            ('none', None, 'overflow_to_readonly_repo_blocked'),
            ('zero_int', 0, 'overflow_to_readonly_repo_blocked'),
            ('str_false', 'false', 'overflow_to_readonly_repo_blocked'),
            ('missing', 'MISSING', 'overflow_to_readonly_repo_blocked'),
            ('other_code', False, 'packaged_context_overflow_needs_reroute'),
        ):
            with self.subTest(case=label):
                out = awe._audit_exception_outcome(
                    meta, 1, 'final.json', 'disp-1',
                    _blocked_exc(spawned=spawned, code=code),
                    12, {}, {}, wave_id='w-1', logical_audit_id='w-1:WP-1:REVIEW-1',
                )
                self.assertEqual(out['status'], 'failed')
                self.assertNotIn('payload', out)
                self.assertEqual(out['wave_id'], 'w-1')
                self.assertEqual(out['logical_audit_id'], 'w-1:WP-1:REVIEW-1')

        out_zero = awe._audit_exception_outcome(
            meta, 0, 'final.json', 'disp-z', _blocked_exc(spawned=False),
            7, {}, {}, wave_id='w-z', logical_audit_id='w-z:WP-1:REVIEW-1',
        )
        self.assertEqual(out_zero['status'], 'hold')
        self.assertEqual(out_zero['reason'], 'overflow_to_readonly_repo_blocked')
        self.assertEqual(out_zero['attempt_index'], 1)
        self.assertEqual(out_zero['payload']['attempt_index'], 1)
        self.assertEqual(out_zero['payload']['wave_id'], 'w-z')
        self.assertEqual(out_zero['payload']['logical_audit_id'], 'w-z:WP-1:REVIEW-1')
        self.assertEqual(out_zero['_staging_paths'], {})

        exc_phys = _blocked_exc(spawned=False)
        exc_phys._audit_physical_identity = {  # type: ignore[attr-defined]
            'dispatch_id': 'phys-disp-3', 'attempt_index': 3,
            'attempt_started_ts_ms': 1000, 'attempt_finished_ts_ms': 1010,
        }
        out_phys = awe._audit_exception_outcome(
            meta, 1, 'final.json', 'fallback', exc_phys, 10, {}, {},
            wave_id='w-p', logical_audit_id='w-p:WP-1:REVIEW-1',
        )
        self.assertEqual(out_phys['attempt_index'], 3)
        self.assertEqual(out_phys['payload']['attempt_index'], 3)
        self.assertEqual(out_phys['payload']['dispatch_id'], 'phys-disp-3')
        self.assertEqual(out_phys['payload']['started_at_ms'], 1000)

    def test_ac2_formal_and_required_advisor_publish_readback_canonical_reasons_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req_f = _req(root, 'formal')
            with mock.patch.object(awe.dc, '_dispatch_audit', side_effect=_blocked_exc(spawned=False)):
                out_f = awe._execute_single_audit(
                    'WP-1', 'REVIEW-1', req_f, _SEAT_F, attempt_idx=1,
                    wave_id='wave-2b2-test', logical_audit_id='wave-2b2-test:WP-1:REVIEW-1',
                )
            self.assertNotEqual(out_f['_staging_paths']['receipt'], out_f['_final_paths']['receipt'])
            st_f = _wp_state()
            st_f['failover_attempt_records']['REVIEW-1'] = [{'attempt': 1, 'status': 'failed'}]
            fut_f = _done_future(out_f)
            active_p, active_pools = {'p1:m1'}, {'p1': 1}
            seats_f: dict[str, dict[str, dict[str, Any]]] = {'WP-1': {}}
            awdl._handle_completed_futures_impl(
                [fut_f], {fut_f: ('WP-1', 'REVIEW-1', 'p1:m1', 'p1')},
                active_p, active_pools, set(), seats_f, {'WP-1': st_f}, {}, hooks=_make_hooks(),
            )
            self.assertEqual(seats_f['WP-1']['REVIEW-1']['status'], 'hold')
            self.assertEqual(st_f['reasons'], ['REVIEW-1:overflow_to_readonly_repo_blocked'])
            self.assertNotIn('p1:m1', active_p)
            self.assertEqual(active_pools['p1'], 0)
            pub_f = json.loads(Path(req_f.receipt).read_text(encoding='utf-8'))
            self.assertEqual((pub_f['status'], pub_f['attempt_index']), ('hold', 1))
            self.assertEqual(pub_f['wave_id'], 'wave-2b2-test')
            self.assertEqual(pub_f['logical_audit_id'], 'wave-2b2-test:WP-1:REVIEW-1')
            self.assertTrue(pub_f['dispatch_id'] and len(pub_f['failover_attempts']) == 1)

            req_a = _req(root, 'adv')
            with mock.patch.object(awe.dc, '_dispatch_audit', side_effect=_blocked_exc(spawned=False)):
                out_a = awe._execute_single_audit(
                    'WP-1', 'ADVISORY-1', req_a, _SEAT_A, attempt_idx=1,
                    wave_id='wave-2b2-test', logical_audit_id='wave-2b2-test:WP-1:ADVISORY-1',
                )
            st_a = _wp_state(
                advisory_role_sources={'ADVISORY-1': 'explicit_required'},
                locked_advisory_costs={'ADVISORY-1': 1.25},
            )
            fut_a = _done_future(out_a)
            seats_a: dict[str, dict[str, dict[str, Any]]] = {'WP-1': _completed_formal()}
            warns_a: dict[str, list[dict[str, Any]]] = {}
            awdl._handle_completed_futures_impl(
                [fut_a], {fut_a: ('WP-1', 'ADVISORY-1', 'p2:m2', 'p2')},
                {'p2:m2'}, {'p2': 1}, set(), seats_a, {'WP-1': st_a}, warns_a, hooks=_make_hooks(),
            )
            self.assertEqual(st_a['spent_advisory_cost'], 0.0)
            self.assertEqual(st_a['reasons'], ['ADVISORY-1:overflow_to_readonly_repo_blocked'])
            res_a = awsd._finalize_wave_results_impl({'WP-1': st_a}, seats_a, warns_a, hooks=None)
            self.assertEqual(res_a['packages']['WP-1']['status'], 'deferred')
            self.assertEqual(
                res_a['packages']['WP-1']['defer_reason'],
                'ADVISORY-1:overflow_to_readonly_repo_blocked',
            )

    def test_ac3_partial_os_write_loops_and_produces_complete_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_write = os.write
            calls = {'n': 0}

            def _partial_write(fd: int, buf: Any) -> int:
                calls['n'] += 1
                return real_write(fd, bytes(buf)[:32])

            req_partial = _req(root, 'partial')
            with (
                mock.patch.object(awe.dc, '_dispatch_audit', side_effect=_blocked_exc(spawned=False)),
                mock.patch.object(dwv.os, 'write', side_effect=_partial_write),
            ):
                out_p = awe._execute_single_audit(
                    'WP-1', 'REVIEW-1', req_partial, _SEAT_A,
                    attempt_idx=1, wave_id='w-p', logical_audit_id='w-p:WP-1:REVIEW-1',
                )
            self.assertGreater(calls['n'], 1)
            self.assertEqual(out_p['status'], 'hold')
            parsed = json.loads(out_p['_staging_paths']['receipt'].read_text(encoding='utf-8'))
            self.assertEqual((parsed['status'], parsed['wave_id']), ('hold', 'w-p'))

    def test_ac3_zero_progress_short_write_isolates_required_advisor_and_preserves_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req_zero = _req(root, 'zero')
            with (
                mock.patch.object(awe.dc, '_dispatch_audit', side_effect=_blocked_exc(spawned=False)),
                mock.patch.object(dwv.os, 'write', return_value=0),
            ):
                out_z = awe._execute_single_audit(
                    'WP-1', 'ADVISORY-1', req_zero, _SEAT_A,
                    attempt_idx=1, wave_id='w-z', logical_audit_id='w-z:WP-1:ADVISORY-1',
                )
            self.assertTrue(out_z.get('_hold_persist_failed'))
            self.assertEqual((out_z['status'], out_z['receipt'], out_z['payload']), ('failed', '', None))
            self.assertFalse(out_z['_staging_paths']['receipt'].exists())

            sib_stage = root / 'coop-wave-attempt-1-sib'
            sib_stage.mkdir()
            sib_s = {k: sib_stage / f'{k}.dat' for k in ('raw_output', 'receipt', 'wp_audit_receipt')}
            sib_f = {k: root / f'sib-{k}.dat' for k in ('raw_output', 'receipt', 'wp_audit_receipt')}
            sib_s['raw_output'].write_text('VERDICT: PASS\n', encoding='utf-8')
            sib_s['receipt'].write_text(json.dumps({'status': 'dispatched', 'dispatch_id': 'd-sib'}), encoding='utf-8')
            sib_s['wp_audit_receipt'].write_text(json.dumps({'verdict': 'PASS'}), encoding='utf-8')

            st1 = _wp_state(advisory_role_sources={'ADVISORY-1': 'explicit_required'})
            st2 = _wp_state()
            fut_z = _done_future(out_z)
            fut_sib = _done_future({
                'profile_id': 'p9:m9', 'status': 'completed', 'dispatch_id': 'd-sib',
                'receipt': str(sib_f['receipt']),
                'payload': {'status': 'dispatched', 'dispatch_id': 'd-sib'},
                '_staging_paths': sib_s, '_final_paths': sib_f,
            })
            seats: dict[str, dict[str, dict[str, Any]]] = {
                'WP-1': _completed_formal(),
                'WP-2': {'SUP-1': {'status': 'completed', 'profile_id': 'p3:m3', 'receipt': 's2.json'}},
            }
            isolated, pools, warns = set(), {'p2': 1, 'p9': 1}, {}
            awdl._handle_completed_futures_impl(
                [fut_z, fut_sib],
                {fut_z: ('WP-1', 'ADVISORY-1', 'p2:m2', 'p2'), fut_sib: ('WP-2', 'REVIEW-1', 'p9:m9', 'p9')},
                {'p2:m2', 'p9:m9'}, pools, isolated,
                seats, {'WP-1': st1, 'WP-2': st2}, warns, hooks=_make_hooks(),
            )
            self.assertIn('p2:m2', isolated)
            self.assertEqual((pools['p2'], pools['p9']), (1, 0))
            self.assertFalse(Path(req_zero.receipt).exists())
            self.assertTrue(sib_f['receipt'].exists())
            finalized = awsd._finalize_wave_results_impl({'WP-1': st1, 'WP-2': st2}, seats, warns, hooks=None)
            self.assertEqual(finalized['packages']['WP-1']['status'], 'deferred')
            self.assertEqual(finalized['packages']['WP-2']['status'], 'completed')

    def test_ac3_permission_and_file_exists_errors_emit_persist_failed_sentinel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for err in (PermissionError('ro'), FileExistsError('exists')):
                with self.subTest(error=type(err).__name__):
                    req_e = _req(root, type(err).__name__)
                    with (
                        mock.patch.object(awe.dc, '_dispatch_audit', side_effect=_blocked_exc(spawned=False)),
                        mock.patch.object(awe, '_atomic_write_new_json', side_effect=err),
                    ):
                        out_e = awe._execute_single_audit('WP-1', 'REVIEW-1', req_e, _SEAT_A, attempt_idx=1)
                    self.assertTrue(out_e.get('_hold_persist_failed'))
                    self.assertEqual((out_e['status'], out_e['receipt'], out_e['payload']), ('failed', '', None))


if __name__ == '__main__':
    unittest.main()
