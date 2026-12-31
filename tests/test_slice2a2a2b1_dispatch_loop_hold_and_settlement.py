"""Slice 2A-2a-2B-1 tests: return-path atomic hold, persist-failed isolation & settlement."""

from __future__ import annotations

import json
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
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks


def _make_hooks(*, recovery_result: bool = False, publish_fn: Any = None) -> _AuditWaveHooks:
    noop = lambda *a, **kw: None
    return _AuditWaveHooks(
        select_remaining=noop,
        select_remaining_strict=noop,
        select_for_state=noop,
        add_auto_advisory_requests=noop,
        build_role_requirements=noop,
        collect_occupancy=noop,
        plan_package_subset=noop,
        execute_single_audit=noop,
        try_wave_failure_recovery=lambda *a, **kw: recovery_result,
        publish_terminal_seat_artifacts=publish_fn or awart._publish_terminal_seat_artifacts,
        confirm_optional_cap=noop,
        plan_advisory_picks=noop,
    )


def _wp_state(
    *,
    role_requirements: dict[str, dict[str, Any]] | None = None,
    policy: dict[str, Any] | None = None,
    advisory_role_sources: dict[str, str] | None = None,
    locked_advisory_costs: dict[str, float] | None = None,
    shortage_triggered: bool = False,
    locked_advisory_profiles: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        'wave_id': 'wave-2b1-test',
        'effective_formal_roles': ['REVIEW-1', 'SUP-1'],
        'remaining_roles': [],
        'remaining_advisory_roles': [],
        'advisory_role_sources': dict(advisory_role_sources or {}),
        'locked_advisory_costs': dict(locked_advisory_costs or {}),
        'locked_advisory_cost': sum((locked_advisory_costs or {}).values()),
        'spent_advisory_attempts': {},
        'spent_advisory_cost': 0.0,
        'formal_expected_cost': 10.0,
        'advisory_paid_cost_cap_ratio': 0.20,
        'audit_capability_policy': dict(policy or {'allow_auto_overflow_to_readonly_repo': False}),
        'role_requirements': dict(role_requirements or {}),
        'reasons': [],
        'shortage_triggered': shortage_triggered,
        'shortage_aborted': False,
        'shortage_resolution': {
            'strategy': 'advisory_plus_1r1s',
            'effective_quorum': ['REVIEW-1', 'SUP-1'],
            'allocation_decision_id': 'dec-1',
            'capability_snapshot_digest': 'snap-1',
        } if shortage_triggered else None,
        'shortage_capability_snapshot': (
            {'capability_snapshot_digest': 'snap-1'} if shortage_triggered else None
        ),
        'effective_policy_digest': 'pol-1',
        'locked_formal_profiles': {'REVIEW-1': 'p-a:m-a', 'SUP-1': 'p-b:m-b'},
        'locked_advisory_profiles': dict(locked_advisory_profiles or {}),
        'omitted_optional_advisory_roles': [],
        'advisory_cap_hold': None,
        'attempt_counts': {},
        'failover_attempt_records': {},
    }


def _done_future(value: dict[str, Any]) -> Future:
    fut: Future = Future()
    fut.set_result(value)
    return fut


def _staged_paths(root: Path, stem: str) -> tuple[dict[str, Path], dict[str, Path]]:
    stage_dir = root / f'coop-wave-attempt-1-{stem}'
    final_dir = root / f'final-{stem}'
    stage_dir.mkdir(parents=True, exist_ok=True)
    final_dir.mkdir(parents=True, exist_ok=True)
    staging = {
        'raw_output': stage_dir / 'raw.md',
        'receipt': stage_dir / 'receipt.json',
        'wp_audit_receipt': stage_dir / 'wp.json',
    }
    final = {
        'raw_output': final_dir / 'raw.md',
        'receipt': final_dir / 'receipt.json',
        'wp_audit_receipt': final_dir / 'wp.json',
    }
    return staging, final


class Slice2A2a2B1DispatchLoopHoldTests(unittest.TestCase):
    """AC-1, AC-2, AC-3 for return-path hold conversion, fault isolation, and settlement."""

    def test_ac1_return_path_atomic_hold_publish_readback_and_slot_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, payload_err in (
                ('upstream_blocked', 'overflow_to_readonly_repo_blocked'),
                ('unmediated_blocked', 'overflow_unmediated_readonly_blocked'),
                ('wave_policy_blocked', 'packaged_context_overflow_needs_reroute'),
            ):
                with self.subTest(case=label):
                    staging, final = _staged_paths(root, label)
                    initial_payload = {
                        'status': 'failed',
                        'error_code': payload_err,
                        'process_spawned': False,
                        'dispatch_id': f'disp-{label}',
                        'execution': {'error_code': payload_err, 'process_spawned': False},
                    }
                    staging['receipt'].write_text(json.dumps(initial_payload), encoding='utf-8')
                    state = _wp_state(role_requirements={
                        'REVIEW-1': {
                            'requested_context_mode': 'auto',
                            'effective_context_mode': 'packaged_repo',
                            'required_tool_access': 'any',
                        },
                    })
                    state['failover_attempt_records']['REVIEW-1'] = [{'attempt': 1, 'status': 'failed'}]
                    outcome = {
                        'profile_id': 'p-a:m-a',
                        'pool': 'p-a',
                        'model_id': 'm-a',
                        'origin_family': 'openai-gpt',
                        'status': 'failed',
                        'error_code': payload_err,
                        'reason': 'dispatch_failed:code=1',
                        'process_spawned': False,
                        'dispatch_id': f'disp-{label}',
                        'receipt': str(final['receipt']),
                        'payload': initial_payload,
                        '_staging_paths': staging,
                        '_final_paths': final,
                    }
                    fut = _done_future(outcome)
                    active_profiles = {'p-a:m-a'}
                    active_pools = {'p-a': 1}
                    isolated: set[str] = set()
                    seats_out: dict[str, dict[str, dict[str, Any]]] = {'WP-1': {}}
                    awdl._handle_completed_futures_impl(
                        [fut], {fut: ('WP-1', 'REVIEW-1', 'p-a:m-a', 'p-a')},
                        active_profiles, active_pools, isolated,
                        seats_out, {'WP-1': state}, {}, hooks=_make_hooks(),
                    )
                    self.assertEqual(seats_out['WP-1']['REVIEW-1']['status'], 'hold')
                    self.assertNotIn('p-a:m-a', active_profiles)
                    self.assertNotIn('p-a:m-a', isolated)
                    self.assertEqual(active_pools['p-a'], 0)
                    published = json.loads(final['receipt'].read_text(encoding='utf-8'))
                    self.assertEqual(published['status'], 'hold')
                    self.assertEqual(published['dispatch_id'], f'disp-{label}')
                    self.assertEqual(published['attempt_index'], 1)
                    self.assertEqual(published['wave_id'], 'wave-2b1-test')
                    self.assertEqual(published['logical_audit_id'], 'wave-2b1-test:WP-1:REVIEW-1')
                    self.assertEqual(len(published['failover_attempts']), 1)

    def test_ac1_payloadless_exception_outcome_not_intercepted_and_recovery_continue_preserved(self) -> None:
        payloadless_outcome = {
            'profile_id': 'p-a:m-a',
            'pool': 'p-a',
            'model_id': 'm-a',
            'origin_family': 'openai-gpt',
            'status': 'failed',
            'error_code': 'overflow_to_readonly_repo_blocked',
            'reason': 'dispatch_exception:ValueError:overflow_to_readonly_repo_blocked',
            'process_spawned': False,
            'receipt': 'final.json',
            'dispatch_id': 'disp-exc',
        }
        state = _wp_state()
        fut = _done_future(payloadless_outcome)
        active_profiles = {'p-a:m-a'}
        active_pools = {'p-a': 1}
        isolated: set[str] = set()
        seats_out: dict[str, dict[str, dict[str, Any]]] = {'WP-1': {}}
        awdl._handle_completed_futures_impl(
            [fut], {fut: ('WP-1', 'REVIEW-1', 'p-a:m-a', 'p-a')},
            active_profiles, active_pools, isolated,
            seats_out, {'WP-1': state}, {}, hooks=_make_hooks(publish_fn=lambda *a: None),
        )
        self.assertEqual(seats_out['WP-1']['REVIEW-1']['status'], 'failed')
        self.assertIn('p-a:m-a', isolated)
        self.assertEqual(active_pools['p-a'], 1)

        # Recovery-success continue short-circuit MUST NOT publish, register, warn, or append reason.
        publish_mock = mock.Mock()
        rec_state = _wp_state()
        rec_fut = _done_future({
            'profile_id': 'p-b:m-b', 'status': 'failed', 'reason': 'transient_err',
            'receipt': 'r.json', 'payload': {'status': 'failed'},
        })
        rec_seats: dict[str, dict[str, dict[str, Any]]] = {'WP-1': {}}
        rec_warns: dict[str, list[dict[str, Any]]] = {}
        awdl._handle_completed_futures_impl(
            [rec_fut], {rec_fut: ('WP-1', 'ADVISORY-1', 'p-b:m-b', 'p-b')},
            {'p-b:m-b'}, {'p-b': 1}, set(),
            rec_seats, {'WP-1': rec_state}, rec_warns,
            hooks=_make_hooks(recovery_result=True, publish_fn=publish_mock),
        )
        publish_mock.assert_not_called()
        self.assertEqual(rec_seats['WP-1'], {})
        self.assertEqual(rec_warns, {})
        self.assertEqual(rec_state['reasons'], [])
        self.assertEqual(len(rec_state['failover_attempt_records']['ADVISORY-1']), 1)

    def test_ac2_veto_conflict_and_preflagged_persist_failed_always_isolate(self) -> None:
        cases = [
            ('governance_veto', {
                'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked',
                'process_spawned': False, 'receipt': 'r.json',
                'payload': {
                    'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked',
                    'process_spawned': False,
                    'evidence_invalidation': {'reason': 'audit_workspace_mutated'},
                },
            }),
            ('conflict_top_false_exec_true', {
                'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked',
                'process_spawned': False, 'receipt': 'r.json',
                'payload': {
                    'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked',
                    'execution': {'process_spawned': True},
                },
            }),
            ('conflict_top_true_exec_false', {
                'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked',
                'process_spawned': True, 'receipt': 'r.json',
                'payload': {
                    'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked',
                    'execution': {'process_spawned': False},
                },
            }),
        ]
        for label, outcome in cases:
            with self.subTest(case=label):
                state = _wp_state()
                fut = _done_future(outcome)
                active_profiles = {'p-a:m-a'}
                active_pools = {'p-a': 1}
                isolated: set[str] = set()
                seats_out: dict[str, dict[str, dict[str, Any]]] = {'WP-1': {}}
                awdl._handle_completed_futures_impl(
                    [fut], {fut: ('WP-1', 'REVIEW-1', 'p-a:m-a', 'p-a')},
                    active_profiles, active_pools, isolated,
                    seats_out, {'WP-1': state}, {}, hooks=_make_hooks(publish_fn=lambda *a: None),
                )
                self.assertEqual(seats_out['WP-1']['REVIEW-1']['status'], 'failed')
                self.assertIn('p-a:m-a', isolated)
                self.assertEqual(active_pools['p-a'], 1)
                if label == 'conflict_top_false_exec_true':
                    self.assertIs(outcome['payload']['execution']['process_spawned'], True)

        # Pre-flagged _hold_persist_failed=True with status='hold' & non-empty receipt MUST isolate & clear receipt.
        publish_mock = mock.Mock()
        preflag_fut = _done_future({
            'profile_id': 'p-a:m-a', 'status': 'hold', 'process_spawned': False,
            'receipt': 'stale.json', 'reason': 'hold_receipt_persist_failed:PermissionError',
            '_hold_persist_failed': True,
        })
        isolated_pf: set[str] = set()
        pools_pf = {'p-a': 1}
        seats_pf: dict[str, dict[str, dict[str, Any]]] = {'WP-1': {}}
        awdl._handle_completed_futures_impl(
            [preflag_fut], {preflag_fut: ('WP-1', 'REVIEW-1', 'p-a:m-a', 'p-a')},
            {'p-a:m-a'}, pools_pf, isolated_pf,
            seats_pf, {'WP-1': _wp_state()}, {},
            hooks=_make_hooks(publish_fn=publish_mock),
        )
        publish_mock.assert_not_called()
        self.assertIn('p-a:m-a', isolated_pf)
        self.assertEqual(pools_pf['p-a'], 1)
        self.assertEqual(seats_pf['WP-1']['REVIEW-1']['receipt'], '')
        self.assertEqual(seats_pf['WP-1']['REVIEW-1']['status'], 'failed')

    def test_ac2_permission_error_isolates_required_advisor_and_preserves_sibling_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s_adv, f_adv = _staged_paths(root, 'adv')
            s_sib, f_sib = _staged_paths(root, 'sib')
            adv_payload = {
                'status': 'failed',
                'error_code': 'overflow_to_readonly_repo_blocked',
                'process_spawned': False,
                'dispatch_id': 'disp-adv',
            }
            s_adv['receipt'].write_text(json.dumps(adv_payload), encoding='utf-8')
            s_sib['raw_output'].write_text('VERDICT: PASS\n', encoding='utf-8')
            s_sib['receipt'].write_text(json.dumps({'status': 'dispatched', 'dispatch_id': 'disp-sib'}), encoding='utf-8')
            s_sib['wp_audit_receipt'].write_text(json.dumps({'verdict': 'PASS'}), encoding='utf-8')

            st_wp1 = _wp_state(advisory_role_sources={'ADVISORY-1': 'explicit_required'})
            st_wp2 = _wp_state()
            fut_adv = _done_future({
                'profile_id': 'p-adv:m-1', 'status': 'failed',
                'error_code': 'overflow_to_readonly_repo_blocked', 'process_spawned': False,
                'receipt': str(f_adv['receipt']), 'payload': adv_payload,
                '_staging_paths': s_adv, '_final_paths': f_adv,
            })
            fut_sib = _done_future({
                'profile_id': 'p-sib:m-2', 'status': 'completed',
                'dispatch_id': 'disp-sib', 'receipt': str(f_sib['receipt']),
                'payload': {'status': 'dispatched', 'dispatch_id': 'disp-sib'},
                '_staging_paths': s_sib, '_final_paths': f_sib,
            })
            active_profiles = {'p-adv:m-1', 'p-sib:m-2'}
            active_pools = {'p-adv': 1, 'p-sib': 1}
            isolated: set[str] = set()
            seats_out: dict[str, dict[str, dict[str, Any]]] = {
                'WP-1': {
                    'REVIEW-1': {'status': 'completed', 'profile_id': 'p-a:m-a', 'receipt': 'r1.json'},
                    'SUP-1': {'status': 'completed', 'profile_id': 'p-b:m-b', 'receipt': 's1.json'},
                },
                'WP-2': {
                    'SUP-1': {'status': 'completed', 'profile_id': 'p-b:m-b', 'receipt': 's2.json'},
                },
            }
            warns: dict[str, list[dict[str, Any]]] = {}
            with mock.patch.object(awdl, 'atomic_write_json', side_effect=PermissionError('ro')):
                awdl._handle_completed_futures_impl(
                    [fut_adv, fut_sib],
                    {
                        fut_adv: ('WP-1', 'ADVISORY-1', 'p-adv:m-1', 'p-adv'),
                        fut_sib: ('WP-2', 'REVIEW-1', 'p-sib:m-2', 'p-sib'),
                    },
                    active_profiles, active_pools, isolated,
                    seats_out, {'WP-1': st_wp1, 'WP-2': st_wp2}, warns,
                    hooks=_make_hooks(),
                )
            # Failing required advisor isolated, receipt cleared, final not published, WP-1 DEFERRED!
            self.assertIn('p-adv:m-1', isolated)
            self.assertEqual(active_pools['p-adv'], 1)
            self.assertEqual(seats_out['WP-1']['ADVISORY-1']['receipt'], '')
            self.assertFalse(f_adv['receipt'].exists())
            # Sibling WP-2 REVIEW-1 settled, released, and published cleanly!
            self.assertEqual(seats_out['WP-2']['REVIEW-1']['status'], 'completed')
            self.assertNotIn('p-sib:m-2', active_profiles)
            self.assertEqual(active_pools['p-sib'], 0)
            self.assertTrue(f_sib['receipt'].exists())

            finalized = awsd._finalize_wave_results_impl(
                {'WP-1': st_wp1, 'WP-2': st_wp2}, seats_out, warns, hooks=None,
            )
            self.assertEqual(finalized['packages']['WP-1']['status'], 'deferred')
            self.assertEqual(
                finalized['packages']['WP-1']['defer_reason'],
                'ADVISORY-1:hold_receipt_persist_failed:PermissionError',
            )
            self.assertEqual(finalized['packages']['WP-2']['status'], 'completed')

    def test_ac2_optional_persist_failed_normal_and_shortage_plus_ordinary_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Optional persist_failed under shortage_triggered=True keeps visible warning & no pollution.
            s_opt, f_opt = _staged_paths(root, 'opt-short')
            opt_payload = {
                'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked',
                'process_spawned': False,
            }
            s_opt['receipt'].write_text(json.dumps(opt_payload), encoding='utf-8')
            from synodx.policy.allocator import capability_discovery_allocator as cda
            st_sh = _wp_state(
                advisory_role_sources={'ADVISORY-1': 'shortage_required', 'ADVISORY-2': 'optional'},
                shortage_triggered=True,
                locked_advisory_profiles={'ADVISORY-1': 'p-adv1:m-1'},
            )
            st_sh['shortage_resolution']['allocation_decision_id'] = cda._decision_id(
                'snap-1', 'advisory_plus_1r1s', ['REVIEW-1', 'SUP-1'],
                sorted(['p-a:m-a', 'p-b:m-b', 'p-adv1:m-1']),
            )
            fut_opt = _done_future({
                'profile_id': 'p-opt:m-2', 'status': 'failed',
                'error_code': 'overflow_to_readonly_repo_blocked', 'process_spawned': False,
                'receipt': str(f_opt['receipt']), 'payload': opt_payload,
                '_staging_paths': s_opt, '_final_paths': f_opt,
            })
            seats = {
                'WP-1': {
                    'REVIEW-1': {'status': 'completed', 'profile_id': 'p-a:m-a', 'receipt': 'r.json'},
                    'SUP-1': {'status': 'completed', 'profile_id': 'p-b:m-b', 'receipt': 's.json'},
                    'ADVISORY-1': {'status': 'completed', 'profile_id': 'p-adv1:m-1', 'receipt': 'a1.json'},
                },
            }
            warns: dict[str, list[dict[str, Any]]] = {}
            with mock.patch.object(awdl, 'atomic_write_json', side_effect=PermissionError('ro')):
                awdl._handle_completed_futures_impl(
                    [fut_opt], {fut_opt: ('WP-1', 'ADVISORY-2', 'p-opt:m-2', 'p-opt')},
                    {'p-opt:m-2'}, {'p-opt': 1}, set(),
                    seats, {'WP-1': st_sh}, warns, hooks=_make_hooks(),
                )
            self.assertNotIn('shortage_advisory_required_failed', st_sh['reasons'])
            self.assertEqual(warns['WP-1'][0]['reason'], 'hold_receipt_persist_failed:PermissionError')
            res = awsd._finalize_wave_results_impl({'WP-1': st_sh}, seats, warns, hooks=None)
            self.assertEqual(res['packages']['WP-1']['status'], 'completed')

    def test_ac3_conflict_aware_paid_advisory_settlement_and_idempotency(self) -> None:
        # 1. Confirmed unspawned hold -> 0 spent cost, locked cost released.
        st_zero = _wp_state(
            advisory_role_sources={'ADVISORY-1': 'optional'},
            locked_advisory_costs={'ADVISORY-1': 1.5},
        )
        fut_hold = _done_future({
            'profile_id': 'p-adv:m-1', 'status': 'failed',
            'error_code': 'overflow_to_readonly_repo_blocked', 'process_spawned': False,
            'attempt_id': 'att-zero', 'receipt': 'r.json',
            'payload': {'status': 'failed', 'error_code': 'overflow_to_readonly_repo_blocked', 'process_spawned': False},
        })
        awdl._handle_completed_futures_impl(
            [fut_hold], {fut_hold: ('WP-1', 'ADVISORY-1', 'p-adv:m-1', 'p-adv')},
            {'p-adv:m-1'}, {'p-adv': 1}, set(),
            {'WP-1': {}}, {'WP-1': st_zero}, {}, hooks=_make_hooks(publish_fn=lambda *a: None),
        )
        self.assertEqual(st_zero['spent_advisory_cost'], 0.0)
        self.assertEqual(st_zero['locked_advisory_cost'], 0.0)

        # 2. Conflicting top=False / exec=True -> fail-closed charges paid cost; repeat attempt_id is idempotent.
        st_conf = _wp_state(
            advisory_role_sources={'ADVISORY-1': 'optional'},
            locked_advisory_costs={'ADVISORY-1': 1.5},
        )
        conflict_outcome = {
            'profile_id': 'p-adv:m-1', 'status': 'failed', 'process_spawned': False,
            'attempt_id': 'att-conflict', 'receipt': 'r.json',
            'payload': {'status': 'failed', 'execution': {'process_spawned': True}},
        }
        for _ in range(2):
            st_conf['locked_advisory_costs']['ADVISORY-1'] = 1.5
            fut_c = _done_future(dict(conflict_outcome))
            awdl._handle_completed_futures_impl(
                [fut_c], {fut_c: ('WP-1', 'ADVISORY-1', 'p-adv:m-1', 'p-adv')},
                {'p-adv:m-1'}, {'p-adv': 1}, set(),
                {'WP-1': {}}, {'WP-1': st_conf}, {}, hooks=_make_hooks(publish_fn=lambda *a: None),
            )
        self.assertAlmostEqual(st_conf['spent_advisory_cost'], 1.5)
        self.assertEqual(st_conf['locked_advisory_cost'], 0.0)


if __name__ == '__main__':
    unittest.main()
