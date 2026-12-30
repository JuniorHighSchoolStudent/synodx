"""Slice 2A-2a-2B-A tests: conflict-safe tristate spawn proof & advisory hold aggregation."""

from __future__ import annotations

import unittest
from typing import Any

from synodx.interfaces.cli import audit_wave_failover as awf
from synodx.interfaces.cli import audit_wave_shortage_dispatch as awsd


def _base_wp_state(
    *,
    advisory_role_sources: dict[str, str] | None = None,
    remaining_advisory_roles: list[str] | None = None,
    reasons: list[str] | None = None,
    shortage_triggered: bool = False,
    locked_advisory_profiles: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        'effective_formal_roles': ['REVIEW-1', 'SUP-1'],
        'remaining_roles': [],
        'remaining_advisory_roles': list(remaining_advisory_roles or []),
        'advisory_role_sources': dict(advisory_role_sources or {}),
        'reasons': list(reasons or []),
        'shortage_triggered': shortage_triggered,
        'shortage_aborted': False,
        'shortage_resolution': {
            'strategy': 'advisory_plus_1r1s',
            'effective_quorum': ['REVIEW-1', 'SUP-1'],
            'allocation_decision_id': 'dec-test-1',
            'capability_snapshot_digest': 'snap-1',
        } if shortage_triggered else None,
        'shortage_capability_snapshot': (
            {'capability_snapshot_digest': 'snap-1'} if shortage_triggered else None
        ),
        'effective_policy_digest': 'pol-digest-1',
        'locked_advisory_profiles': dict(locked_advisory_profiles or {}),
        'omitted_optional_advisory_roles': [],
        'spent_advisory_cost': 0.0,
        'locked_advisory_cost': 0.0,
        'advisory_cap_hold': None,
        'wave_id': 'wave-test-2ba',
    }


def _completed_formal_seats() -> dict[str, dict[str, Any]]:
    return {
        'REVIEW-1': {'status': 'completed', 'profile_id': 'p-a:m-a', 'receipt': 'r1.json'},
        'SUP-1': {'status': 'completed', 'profile_id': 'p-b:m-b', 'receipt': 's1.json'},
    }


class Slice2A2a2BATristateConflictTests(unittest.TestCase):
    """AC-1: Conflict-safe process_spawned tristate, precedence, and failover record."""

    def test_bidirectional_conflicts_and_non_bools_resolve_to_none(self) -> None:
        cases = [
            ('top_false_exec_true', {
                'process_spawned': False,
                'payload': {'execution': {'process_spawned': True}},
            }),
            ('top_true_exec_false', {
                'process_spawned': True,
                'payload': {'execution': {'process_spawned': False}},
            }),
            ('top_false_payload_true', {
                'process_spawned': False,
                'payload': {'process_spawned': True},
            }),
            ('payload_false_exec_true', {
                'payload': {'process_spawned': False, 'execution': {'process_spawned': True}},
            }),
            ('non_bool_int_zero', {'process_spawned': 0}),
            ('non_bool_str_false', {'process_spawned': 'false', 'payload': {'process_spawned': 0}}),
            ('all_none', {'process_spawned': None, 'payload': {'execution': {}}}),
        ]
        for label, outcome in cases:
            with self.subTest(case=label):
                self.assertIsNone(awf._outcome_process_spawned_tristate(outcome))
                self.assertFalse(awf._outcome_confirmed_not_spawned(outcome))
                self.assertFalse(awf._outcome_can_release_occupancy(outcome))

    def test_consistent_false_or_true_resolves_cleanly(self) -> None:
        consistent_false = {
            'process_spawned': False,
            'payload': {'process_spawned': False, 'execution': {}},
        }
        self.assertIs(awf._outcome_process_spawned_tristate(consistent_false), False)
        self.assertTrue(awf._outcome_confirmed_not_spawned(consistent_false))
        self.assertTrue(awf._outcome_can_release_occupancy(consistent_false))

        consistent_true = {'payload': {'execution': {'process_spawned': True}}}
        self.assertIs(awf._outcome_process_spawned_tristate(consistent_true), True)
        self.assertFalse(awf._outcome_confirmed_not_spawned(consistent_true))
        self.assertFalse(awf._outcome_can_release_occupancy(consistent_true))

    def test_conflict_with_qualified_stop_proven_releases_but_excludes_profile_and_veto_wins(self) -> None:
        outcome = {
            'status': 'failed',
            'error_code': 'packaged_context_overflow_needs_reroute',
            'process_spawned': False,
            'payload': {
                'execution': {
                    'process_spawned': True,
                    'qualified_stop_proven': True,
                },
            },
        }
        self.assertIsNone(awf._outcome_process_spawned_tristate(outcome))
        self.assertFalse(awf._outcome_confirmed_not_spawned(outcome))
        self.assertTrue(awf._outcome_can_release_occupancy(outcome))

        # Overflow recovery on readonly-floor seat releases via qualified_stop_proven,
        # but MUST still exclude the profile since unspawned is NOT proven.
        role_req = {
            'requested_context_mode': 'auto',
            'effective_context_mode': 'packaged_repo',
            'required_tool_access': 'readonly_repo',
        }
        state: dict[str, Any] = {
            'audit_capability_policy': {'allow_auto_overflow_to_readonly_repo': False},
            'role_requirements': {'REVIEW-1': role_req},
            'remaining_roles': [],
            'remaining_advisory_roles': [],
            'used_profiles': {'p-a:m-a'},
            'locked_formal_profiles': {'REVIEW-1': 'p-a:m-a'},
            'locked_formal_seats': {'REVIEW-1': {'origin_family': 'openai-gpt'}},
            'locked_advisory_profiles': {},
            'locked_advisory_seats': {},
            'selected_families': {'openai-gpt'},
            'reasons': [],
        }
        active_profiles = {'p-a:m-a'}
        active_pools = {'p-a': 1}
        requeued = awf._try_wave_overflow_recovery(
            'REVIEW-1', 'p-a:m-a', 'p-a', outcome, role_req,
            state, active_profiles, active_pools, is_advisory=False,
        )
        self.assertTrue(requeued)
        self.assertIn('p-a:m-a', state['role_excluded_profiles']['REVIEW-1'])
        self.assertNotIn('p-a:m-a', active_profiles)

        # Adding a governance veto flips release eligibility back to False.
        vetoed = {
            **outcome,
            'payload': {
                **outcome['payload'],
                'evidence_invalidation': {'reason': 'audit_workspace_mutated'},
            },
        }
        self.assertFalse(awf._outcome_can_release_occupancy(vetoed))

        # Failover attempt record persists process_spawned=None on conflicting layers.
        rec = awf._build_failover_attempt_record('REVIEW-1', outcome, state)
        self.assertIsNone(rec['process_spawned'])


class Slice2A2a2BAAdvisoryHoldWarningAndFinalizationTests(unittest.TestCase):
    """AC-2 & AC-3: Role-source split on warnings and unified advisory finalization."""

    def test_ac2_record_advisory_warning_hold_role_source_split(self) -> None:
        outcome = {'reason': 'overflow_to_readonly_repo_blocked'}

        # Non-shortage hold emits visible warning.
        state_ns = _base_wp_state(advisory_role_sources={'ADVISORY-1': 'optional'})
        warns_ns: dict[str, list[dict[str, Any]]] = {}
        awf._record_advisory_warning(
            'WP-1', 'ADVISORY-1', outcome, 'hold', 'p-adv:m-adv', 'r.json', state_ns, warns_ns,
        )
        self.assertEqual(len(warns_ns['WP-1']), 1)
        self.assertEqual(warns_ns['WP-1'][0]['status'], 'hold')
        self.assertEqual(warns_ns['WP-1'][0]['reason'], 'overflow_to_readonly_repo_blocked')
        self.assertEqual(state_ns['reasons'], [])

        # Shortage + shortage_required hold records canonical reason uniquely.
        state_sr = _base_wp_state(
            advisory_role_sources={'ADVISORY-1': 'shortage_required'},
            shortage_triggered=True,
            locked_advisory_profiles={'ADVISORY-1': 'p-adv:m-adv'},
        )
        warns_sr: dict[str, list[dict[str, Any]]] = {}
        awf._record_advisory_warning(
            'WP-1', 'ADVISORY-1', outcome, 'hold', 'p-adv:m-adv', 'r.json', state_sr, warns_sr,
        )
        awf._record_advisory_warning(
            'WP-1', 'ADVISORY-1', outcome, 'hold', 'p-adv:m-adv', 'r.json', state_sr, warns_sr,
        )
        self.assertEqual(state_sr['reasons'], ['shortage_advisory_required_failed'])
        self.assertEqual(warns_sr, {})

        # Shortage + optional hold emits visible warning & MUST NOT pollute reasons.
        state_so = _base_wp_state(
            advisory_role_sources={
                'ADVISORY-1': 'shortage_required',
                'ADVISORY-2': 'optional',
            },
            shortage_triggered=True,
            locked_advisory_profiles={'ADVISORY-1': 'p-adv1:m-1'},
        )
        warns_so: dict[str, list[dict[str, Any]]] = {}
        awf._record_advisory_warning(
            'WP-1', 'ADVISORY-2', outcome, 'hold', 'p-adv2:m-2', 'r2.json', state_so, warns_so,
        )
        self.assertNotIn('shortage_advisory_required_failed', state_so['reasons'])
        self.assertEqual(warns_so['WP-1'][0]['status'], 'hold')
        self.assertEqual(warns_so['WP-1'][0]['role'], 'ADVISORY-2')

    def test_ac3_explicit_required_hold_defers_and_preserves_canonical_collapse(self) -> None:
        state = _base_wp_state(
            advisory_role_sources={
                'ADVISORY-1': 'explicit_required',
                'ADVISORY-2': 'optional',
            },
            reasons=[
                'ADVISORY-2:advisory_failed',
                'ADVISORY-1:overflow_to_readonly_repo_blocked',
            ],
        )
        seats = {
            **_completed_formal_seats(),
            'ADVISORY-1': {'status': 'hold', 'profile_id': 'p-adv:m-1', 'receipt': 'a1.json'},
            'ADVISORY-2': {'status': 'failed', 'profile_id': 'p-adv:m-2', 'receipt': 'a2.json'},
        }
        res = awsd._finalize_wave_results_impl(
            {'WP-1': state}, {'WP-1': seats}, {}, hooks=None,
        )
        self.assertEqual(res['packages']['WP-1']['status'], 'deferred')
        self.assertEqual(res['deferred']['WP-1'], 'ADVISORY-1:overflow_to_readonly_repo_blocked')
        self.assertEqual(
            res['packages']['WP-1']['defer_reason'],
            'ADVISORY-1:overflow_to_readonly_repo_blocked',
        )

        # Canonical receipt_seat_mismatch collapse stays intact.
        state_mm = _base_wp_state(
            advisory_role_sources={'ADVISORY-1': 'explicit_required'},
            reasons=['ADVISORY-1:executed_seat_mismatch:pool'],
        )
        seats_mm = {
            **_completed_formal_seats(),
            'ADVISORY-1': {'status': 'hold', 'profile_id': 'p-adv:m-1', 'receipt': 'a1.json'},
        }
        res_mm = awsd._finalize_wave_results_impl(
            {'WP-1': state_mm}, {'WP-1': seats_mm}, {}, hooks=None,
        )
        self.assertEqual(res_mm['packages']['WP-1']['defer_reason'], 'receipt_seat_mismatch')

    def test_ac3_explicit_required_terminal_failed_stays_non_blocking_regression(self) -> None:
        state = _base_wp_state(
            advisory_role_sources={'ADVISORY-1': 'explicit_required'},
            reasons=['ADVISORY-1:dispatch_failed:code=1'],
        )
        seats = {
            **_completed_formal_seats(),
            'ADVISORY-1': {'status': 'failed', 'profile_id': 'p-adv:m-1', 'receipt': 'a1.json'},
        }
        warns = {'WP-1': [{'role': 'ADVISORY-1', 'status': 'failed', 'reason': 'dispatch_failed:code=1'}]}
        res = awsd._finalize_wave_results_impl(
            {'WP-1': state}, {'WP-1': seats}, warns, hooks=None,
        )
        self.assertEqual(res['status'], 'completed')
        self.assertEqual(res['packages']['WP-1']['status'], 'completed')
        self.assertIsNone(res['packages']['WP-1']['defer_reason'])
        self.assertEqual(res['advisory_warnings']['WP-1'][0]['status'], 'failed')

    def test_ac3_mixed_required_hold_queued_required_and_queued_optional(self) -> None:
        state = _base_wp_state(
            advisory_role_sources={
                'ADVISORY-1': 'explicit_required',
                'ADVISORY-2': 'explicit_required',
                'ADVISORY-3': 'optional',
            },
            remaining_advisory_roles=['ADVISORY-2', 'ADVISORY-3'],
            reasons=['ADVISORY-1:overflow_to_readonly_repo_blocked'],
        )
        seats = {
            **_completed_formal_seats(),
            'ADVISORY-1': {'status': 'hold', 'profile_id': 'p-adv:m-1', 'receipt': 'a1.json'},
        }
        warns: dict[str, list[dict[str, Any]]] = {}
        res = awsd._finalize_wave_results_impl(
            {'WP-1': state}, {'WP-1': seats}, warns, hooks=None,
        )
        self.assertEqual(res['packages']['WP-1']['status'], 'deferred')
        self.assertEqual(res['deferred']['WP-1'], 'ADVISORY-1:overflow_to_readonly_repo_blocked')
        self.assertEqual(
            res['packages']['WP-1']['defer_reason'],
            'ADVISORY-1:overflow_to_readonly_repo_blocked',
        )
        skipped = [w for w in res['advisory_warnings']['WP-1'] if w.get('status') == 'skipped']
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]['role'], 'ADVISORY-3')

    def test_ac3_undispatched_required_with_earlier_optional_failure_uses_missing_required(self) -> None:
        state = _base_wp_state(
            advisory_role_sources={
                'ADVISORY-1': 'explicit_required',
                'ADVISORY-2': 'optional',
            },
            remaining_advisory_roles=['ADVISORY-1'],
            reasons=['ADVISORY-2:advisory_failed'],
        )
        seats = {
            **_completed_formal_seats(),
            'ADVISORY-2': {'status': 'failed', 'profile_id': 'p-adv:m-2', 'receipt': 'a2.json'},
        }
        res = awsd._finalize_wave_results_impl(
            {'WP-1': state}, {'WP-1': seats}, {}, hooks=None,
        )
        self.assertEqual(res['packages']['WP-1']['status'], 'deferred')
        self.assertEqual(res['deferred']['WP-1'], 'missing_required_advisory')
        self.assertEqual(res['packages']['WP-1']['defer_reason'], 'missing_required_advisory')

    def test_ac3_shortage_required_hold_and_shortage_optional_hold(self) -> None:
        # Shortage required advisor ends in hold -> deferred preserving canonical reason & decision.
        state_req = _base_wp_state(
            advisory_role_sources={'ADVISORY-1': 'shortage_required'},
            reasons=[
                'shortage_advisory_required_failed',
                'ADVISORY-1:overflow_to_readonly_repo_blocked',
            ],
            shortage_triggered=True,
            locked_advisory_profiles={'ADVISORY-1': 'p-adv:m-1'},
        )
        seats_req = {
            **_completed_formal_seats(),
            'ADVISORY-1': {'status': 'hold', 'profile_id': 'p-adv:m-1', 'receipt': 'a1.json'},
        }
        res_req = awsd._finalize_wave_results_impl(
            {'WP-1': state_req}, {'WP-1': seats_req}, {}, hooks=None,
        )
        self.assertEqual(res_req['packages']['WP-1']['status'], 'deferred')
        self.assertEqual(
            res_req['packages']['WP-1']['defer_reason'],
            'shortage_advisory_required_failed',
        )
        self.assertIn('ADVISORY-1:overflow_to_readonly_repo_blocked', res_req['deferred']['WP-1'])
        self.assertIn('WP-1', res_req['shortage_decisions'])

        # Shortage wave where locked required advisor completed and extra optional advisor held.
        from synodx.policy.allocator import capability_discovery_allocator as cda
        decision_id = cda._decision_id(
            'snap-1', 'advisory_plus_1r1s', ['REVIEW-1', 'SUP-1'],
            sorted(['p-a:m-a', 'p-b:m-b', 'p-adv1:m-1']),
        )
        state_opt = _base_wp_state(
            advisory_role_sources={
                'ADVISORY-1': 'shortage_required',
                'ADVISORY-2': 'optional',
            },
            shortage_triggered=True,
            locked_advisory_profiles={'ADVISORY-1': 'p-adv1:m-1'},
        )
        state_opt['shortage_resolution']['allocation_decision_id'] = decision_id
        warns_opt: dict[str, list[dict[str, Any]]] = {}
        awf._record_advisory_warning(
            'WP-1', 'ADVISORY-2', {'reason': 'overflow_to_readonly_repo_blocked'},
            'hold', 'p-adv2:m-2', 'a2.json', state_opt, warns_opt,
        )
        seats_opt = {
            **_completed_formal_seats(),
            'ADVISORY-1': {'status': 'completed', 'profile_id': 'p-adv1:m-1', 'receipt': 'a1.json'},
            'ADVISORY-2': {'status': 'hold', 'profile_id': 'p-adv2:m-2', 'receipt': 'a2.json'},
        }
        res_opt = awsd._finalize_wave_results_impl(
            {'WP-1': state_opt}, {'WP-1': seats_opt}, warns_opt, hooks=None,
        )
        self.assertEqual(res_opt['packages']['WP-1']['status'], 'completed')
        self.assertIsNone(res_opt['packages']['WP-1']['defer_reason'])
        self.assertEqual(res_opt['advisory_warnings']['WP-1'][0]['status'], 'hold')

    def test_ac3_optional_hold_with_completed_explicit_required_stays_completed(self) -> None:
        state = _base_wp_state(
            advisory_role_sources={
                'ADVISORY-1': 'explicit_required',
                'ADVISORY-2': 'optional',
            },
            reasons=['ADVISORY-2:overflow_to_readonly_repo_blocked'],
        )
        seats = {
            **_completed_formal_seats(),
            'ADVISORY-1': {'status': 'completed', 'profile_id': 'p-adv1:m-1', 'receipt': 'a1.json'},
            'ADVISORY-2': {'status': 'hold', 'profile_id': 'p-adv2:m-2', 'receipt': 'a2.json'},
        }
        warns = {'WP-1': [{'role': 'ADVISORY-2', 'status': 'hold', 'reason': 'overflow_to_readonly_repo_blocked'}]}
        res = awsd._finalize_wave_results_impl(
            {'WP-1': state}, {'WP-1': seats}, warns, hooks=None,
        )
        self.assertEqual(res['status'], 'completed')
        self.assertEqual(res['packages']['WP-1']['status'], 'completed')
        self.assertIsNone(res['packages']['WP-1']['defer_reason'])
        self.assertEqual(res['advisory_warnings']['WP-1'][0]['status'], 'hold')


if __name__ == '__main__':
    unittest.main()
