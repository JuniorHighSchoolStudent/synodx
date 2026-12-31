"""Slice 3C-2 AC-1 & AC-3 tests: exclusive eligibility, shortage snapshot governance & wave stability."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli import audit_wave_dispatch_loop as awdl
from synodx.interfaces.cli import audit_wave_failover as awf
from synodx.interfaces.cli import audit_wave_seat_selection as awss
from synodx.interfaces.cli import audit_wave_shortage_dispatch as awsd
from synodx.interfaces.cli import audit_wave_shortage_rebind as awsr
from synodx.interfaces.cli import audit_wave_shortage_recovery as awsrc
from synodx.interfaces.cli import dispatch_audit_wave as daw
from synodx.interfaces.cli import dispatch_cmd_audit_preflight as preflight
from synodx.interfaces.governance import gate_shortage_records as gsr
from synodx.interfaces.governance import gate_shortage_snapshot as gss
from synodx.policy.allocator import allocator_advisory_select as aas
from synodx.policy.allocator import allocator_catalog as ac
from synodx.policy.allocator import allocator_pool_prep as app
from synodx.policy.allocator import allocator_shortage_policy as asp
from synodx.policy.allocator import capability_discovery_allocator as cda


def _cand(pool: str, model: str, family: str, *, mediation: str | None = None,
          tier: str = 'tier_s1', cost: float = 0.0, sri: str = 'enforced',
          tool_access: str = 'readonly_repo') -> dict:
    row = {
        'profile_id': f'{pool}:{model}', 'backend_pool_id': pool, 'runtime_id': pool,
        'model_id': model, 'exact_model_id': model, 'origin_family': family,
        'tier': tier, 'capability_tier': tier, 'tier_taxonomy_version': 2,
        'permission_set_id': 'readonly_zero_shell_zero_write',
        'evidence_tier': 'verified_readonly_invocation',
        'available': True, 'quota_exhausted': False, 'handshake_passed': True,
        'expires_at': 9999999999, 'credit_multiplier': cost,
        'tool_access': tool_access, 'sensitive_read_isolation': sri,
    }
    if mediation is not None:
        row['readonly_fs_mediation'] = mediation
    return row


class NativeExclusiveAndGovernanceParityTests(unittest.TestCase):
    def test_exclusive_eligibility_strict_bool_stratification_and_explicit_advisory_targeting(self) -> None:
        unmed = _cand('p1', 'm1', 'fam-a', mediation='unmediated_readonly', cost=0.0)
        excl = _cand('p2', 'm2', 'fam-a', mediation='readonly_fs_exclusive', cost=0.5)
        self.assertEqual(ac.is_audit_candidate_eligible(unmed, require_readonly_fs_exclusive=True), (False, 'tool_access_incompatible'))
        self.assertEqual(ac.is_audit_candidate_eligible(excl, require_readonly_fs_exclusive=True), (True, None))
        # Strict `is True` rejects truthy non-bools consistently in allocator & governance.
        req_str = ac._role_audit_requirement('REVIEW-1', {'REVIEW-1': {'require_readonly_fs_exclusive': 'yes'}}, 'any', 'any', False, None)
        self.assertIs(req_str['require_readonly_fs_exclusive'], False)
        self.assertTrue(gss._snapshot_row_qualified(unmed, 1000, set(), frozenset(), role_req={'require_readonly_fs_exclusive': 'yes'}))
        self.assertFalse(gss._snapshot_row_qualified(unmed, 1000, set(), frozenset(), role_req={'require_readonly_fs_exclusive': True}))
        self.assertTrue(gss._snapshot_row_qualified(excl, 1000, set(), frozenset(), role_req={'require_readonly_fs_exclusive': True}))
        # Family pruning stratifies by readonly_fs_mediation so exclusive sibling survives.
        kept = app._prune_pool_by_family_and_capability([unmed, excl], 1, 'free_first_weighted', None, None)
        self.assertEqual({c['profile_id'] for c in kept}, {'p1:m1', 'p2:m2'})
        # Explicit multi-role advisory targeting iterates ALL targets without [:count] truncation.
        adv_cands = [
            _cand('p-adv1', 'm-a1', 'fam-author', mediation='readonly_fs_exclusive'),
            _cand('p-adv2', 'm-a2', 'fam-author', mediation='readonly_fs_exclusive'),
        ]
        selected = aas.select_advisory_seats(
            adv_cands, count=1, tainted_families={'fam-author'},
            pool_allowed_roles={'p-adv1': ['ADVISORY-1'], 'p-adv2': ['ADVISORY-2']},
            audit_role_requirements={
                'ADVISORY-1': {'_explicit_advisory_target': True, 'require_readonly_fs_exclusive': True},
                'ADVISORY-2': {'_explicit_advisory_target': True, 'require_readonly_fs_exclusive': True},
            },
        )
        self.assertEqual([s['role'] for s in selected], ['ADVISORY-1', 'ADVISORY-2'])
        self.assertEqual(aas.select_advisory_seats(adv_cands, count=0, tainted_families={'fam-author'},
            audit_role_requirements={'ADVISORY-2': {'_explicit_advisory_target': True}}), [])

    def test_slice3c1_legacy_v2_snapshot_digest_compat_and_exclusive_tamper_rejection(self) -> None:
        base_reqs = {'REVIEW-1': {'required_tool_access': 'readonly_repo', 'require_sensitive_read_isolation': True}}
        c_none = _cand('p1', 'm1', 'fam-a', mediation=None)
        c_unmed = _cand('p1', 'm1', 'fam-a', mediation='unmediated_readonly')
        c_excl = _cand('p1', 'm1', 'fam-a', mediation='readonly_fs_exclusive')
        # Without require_readonly_fs_exclusive=True, all three produce byte-identical legacy v2 digest!
        d_none = cda._snapshot_digest([c_none], ['fam-author'], audit_role_requirements=base_reqs, audit_roles=('REVIEW-1',))
        d_unmed = cda._snapshot_digest([c_unmed], ['fam-author'], audit_role_requirements=base_reqs, audit_roles=('REVIEW-1',))
        d_excl = cda._snapshot_digest([c_excl], ['fam-author'], audit_role_requirements=base_reqs, audit_roles=('REVIEW-1',))
        self.assertEqual(d_none, d_unmed)
        self.assertEqual(d_unmed, d_excl)
        # With require_readonly_fs_exclusive=True, digest MUST bind mediation & reject tampering!
        excl_reqs = {'REVIEW-1': {**base_reqs['REVIEW-1'], 'require_readonly_fs_exclusive': True}}
        d_ex_unmed = cda._snapshot_digest([c_unmed], ['fam-author'], audit_role_requirements=excl_reqs, audit_roles=('REVIEW-1',))
        d_ex_excl = cda._snapshot_digest([c_excl], ['fam-author'], audit_role_requirements=excl_reqs, audit_roles=('REVIEW-1',))
        self.assertNotEqual(d_ex_unmed, d_ex_excl)
        self.assertNotEqual(d_ex_excl, d_excl)
        # Governance v2 row verification enforces require_readonly_fs_exclusive strictly.
        self.assertFalse(gsr._shortage_v2_row_ok(
            c_unmed, 'REVIEW-1', 'tier_s1', {'tier_s1'}, is_advisory=False, reqs=excl_reqs,
            tainted={'fam-author'}, formal_families=frozenset(), seat_family='fam-a',
            ref_ts=1000, disabled_pools=frozenset(), tainted_rows_exist=False, container_version=2,
        ))
        self.assertTrue(gsr._shortage_v2_row_ok(
            c_excl, 'REVIEW-1', 'tier_s1', {'tier_s1'}, is_advisory=False, reqs=excl_reqs,
            tainted={'fam-author'}, formal_families=frozenset(), seat_family='fam-a',
            ref_ts=1000, disabled_pools=frozenset(), tainted_rows_exist=False, container_version=2,
        ))


class AtomicShortageRecoveryAndWaveHooksTests(unittest.TestCase):
    def _shortage_state(self) -> dict:
        c_r1 = _cand('p-r1', 'm-r1', 'fam-a', mediation='unmediated_readonly')
        c_s1 = _cand('p-s1', 'm-s1', 'fam-b', mediation='unmediated_readonly')
        c_adv = _cand('p-adv', 'm-adv', 'fam-author', mediation='unmediated_readonly')
        old_snap = {
            'schema_version': 2, 'tier_taxonomy_version': 2,
            'candidates': [c_r1, c_s1, c_adv],
            'tainted_families': ['fam-author'],
            'capability_snapshot_digest': 'old-digest',
            'allocation_decision_id': 'old-dec',
            'audit_role_requirements': {'REVIEW-1': {'required_tool_access': 'any'}},
        }
        return {
            'wp_id': 'WP-SH', 'wave_id': 'wave-sh', 'sample_req': SimpleNamespace(),
            'expected_formal_roles': ['REVIEW-1', 'SUP-1'],
            'effective_formal_roles': ['REVIEW-1', 'SUP-1'],
            'remaining_roles': ['REVIEW-1'],
            'expected_advisory_roles': ['ADVISORY-1'],
            'remaining_advisory_roles': [],
            'advisory_role_sources': {'ADVISORY-1': 'shortage_required'},
            'author_families': {'fam-author'}, 'selected_families': {'fam-b'},
            'selection_policy': {}, 'effective_policy_digest': 'eff-1',
            'audit_capability_policy': {'allow_auto_overflow_to_readonly_repo': True, 'allow_unmediated_readonly_overflow': False},
            'role_requirements': {
                'REVIEW-1': {'requested_context_mode': 'auto', 'effective_context_mode': 'packaged_repo', 'required_tool_access': 'any'},
                'SUP-1': {'requested_context_mode': 'auto', 'effective_context_mode': 'inline', 'required_tool_access': 'any'},
                'ADVISORY-1': {'requested_context_mode': 'auto', 'effective_context_mode': 'inline', 'required_tool_access': 'any'},
            },
            'shortage_triggered': True, 'shortage_aborted': False,
            'shortage_acl_rejected': set(), 'used_profiles': {'p-r1:m-r1', 'p-s1:m-s1', 'p-adv:m-adv'},
            'locked_formal_profiles': {'REVIEW-1': 'p-r1:m-r1', 'SUP-1': 'p-s1:m-s1'},
            'locked_formal_seats': {
                'REVIEW-1': {'role': 'REVIEW-1', 'profile_id': 'p-r1:m-r1', 'pool': 'p-r1', 'model': 'm-r1', 'family': 'fam-a'},
                'SUP-1': {'role': 'SUP-1', 'profile_id': 'p-s1:m-s1', 'pool': 'p-s1', 'model': 'm-s1', 'family': 'fam-b'},
            },
            'locked_advisory_profiles': {'ADVISORY-1': 'p-adv:m-adv'},
            'locked_advisory_seats': {
                'ADVISORY-1': {'role': 'ADVISORY-1', 'profile_id': 'p-adv:m-adv', 'pool': 'p-adv', 'model': 'm-adv', 'family': 'fam-author'},
            },
            'shortage_resolution': {'triggered': True, 'strategy': 'advisory_plus_1r1s', 'effective_quorum': [1, 1], 'allocation_decision_id': 'old-dec', 'capability_snapshot_digest': 'old-digest'},
            'shortage_capability_snapshot': old_snap,
            'formal_expected_cost': 0.0, 'inherited_exec_cost': 0.0, 'spent_advisory_cost': 0.0,
            'locked_advisory_cost': 0.0, 'advisory_paid_cost_cap_ratio': 0.2,
            'overflow_budget': preflight._OverflowBudget(1), 'reasons': [],
        }

    def test_atomic_shortage_failover_preserves_locks_and_aborted_decision_is_not_published(self) -> None:
        state = self._shortage_state()
        orig_locks = copy.deepcopy((
            state['locked_formal_profiles'], state['locked_formal_seats'],
            state['locked_advisory_profiles'], state['locked_advisory_seats'],
        ))
        outcome = {
            'profile_id': 'p-r1:m-r1', 'pool': 'p-r1', 'model_id': 'm-r1', 'origin_family': 'fam-a',
            'status': 'failed', 'error_code': 'packaged_context_overflow_needs_reroute',
            'reason': 'packaged_context_overflow_needs_reroute', 'process_spawned': False,
        }
        with mock.patch.object(awf, 'evaluate_wave_overflow_promotion', return_value={
            'applicable': True, 'is_auto_escalation': True, 'allowed': True, 'reason': None,
        }):
            requeued = awf._try_wave_failure_recovery(
                'WP-SH', 'REVIEW-1', 'p-r1:m-r1', 'p-r1', outcome, state, {'p-r1:m-r1'}, {'p-r1': 1}, set(),
            )
        self.assertTrue(requeued)
        # Governance lock maps MUST remain intact before recovery validates!
        self.assertEqual((
            state['locked_formal_profiles'], state['locked_formal_seats'],
            state['locked_advisory_profiles'], state['locked_advisory_seats'],
        ), orig_locks)
        self.assertIs(state['role_requirements']['REVIEW-1']['require_readonly_fs_exclusive'], True)

        # Simulate joint snapshot lacking exclusive mediation for replacement -> must abort atomically!
        bad_snap = {
            'schema_version': 2, 'tier_taxonomy_version': 2,
            'candidates': [
                _cand('p-new', 'm-new', 'fam-a', mediation='unmediated_readonly'),
                _cand('p-s1', 'm-s1', 'fam-b', mediation='unmediated_readonly'),
                _cand('p-adv', 'm-adv', 'fam-author', mediation='unmediated_readonly'),
            ],
            'capability_snapshot_digest': 'bad-dig', 'allocation_decision_id': 'bad-dec',
        }
        calls = {'n': 0}

        def _fake_sel(_st, roles, *_a, **_kw):
            calls['n'] += 1
            if calls['n'] == 1:
                return {'ok': True, 'audit_seats': [{'role': 'REVIEW-1', 'profile_id': 'p-new:m-new', 'pool': 'p-new', 'model': 'm-new', 'family': 'fam-a'}]}
            return {'ok': True, 'shortage_capability_snapshot': bad_snap, 'quorum_shortage_resolution': {'triggered': True, 'strategy': 'advisory_plus_1r1s', 'effective_quorum': [1, 1], 'capability_snapshot_digest': 'bad-dig'}}

        hooks = SimpleNamespace(select_for_state=_fake_sel)
        self.assertFalse(awsrc._recover_shortage_roles_impl(state, state['recovered_roles'], {}, hooks=hooks))
        self.assertTrue(state['shortage_aborted'])
        self.assertEqual((
            state['locked_formal_profiles'], state['locked_formal_seats'],
            state['locked_advisory_profiles'], state['locked_advisory_seats'],
        ), orig_locks)
        out_decisions: dict = {}
        self.assertTrue(awsd._finalize_shortage_wp_impl('WP-SH', state, {'SUP-1': {'status': 'completed'}, 'ADVISORY-1': {'status': 'completed'}}, out_decisions))
        self.assertEqual(out_decisions['WP-SH']['status'], 'aborted')
        self.assertTrue(out_decisions['WP-SH']['aborted'])
        self.assertNotIn('allocation_decision_id', out_decisions['WP-SH'])
        self.assertNotIn('capability_snapshot', out_decisions['WP-SH'])

    def test_wave_hooks_call_reqs_immutability_acl_budget_degraded_and_per_role_swap_abort(self) -> None:
        observed_reqs: list[dict] = []
        observed_budgets: list[dict | None] = []

        def _capture_sel(_req, _roles, _excl, _busy, _limits):
            observed_reqs.append(copy.deepcopy(awss._ROLE_REQUIREMENTS_CTX.get()))
            observed_budgets.append(copy.deepcopy(awss._ADVISORY_BUDGET_CTX.get()))
            return {'ok': True, 'audit_seats': [], 'advisory_seats': []}

        state = self._shortage_state()
        state['expected_advisory_roles'] = ['ADVISORY-1', 'ADVISORY-2']
        state['remaining_advisory_roles'] = ['ADVISORY-1', 'ADVISORY-2']
        state['advisory_role_sources'] = {'ADVISORY-1': 'explicit_required', 'ADVISORY-2': 'explicit_required'}
        state['role_requirements']['ADVISORY-2'] = {'requested_context_mode': 'auto', 'effective_context_mode': 'inline', 'required_tool_access': 'any'}
        with mock.patch.object(daw, '_select_remaining', side_effect=_capture_sel):
            # Dual-role call via REAL _select_for_state (through _wave_hooks())
            daw._select_for_state(state, (), set(), set(), {}, advisory_role=('ADVISORY-1', 'ADVISORY-2'), apply_advisory_budget=True)
            # Subsequent single-role call MUST NOT inherit ADVISORY-2 explicit marker!
            daw._select_for_state(state, (), set(), set(), {}, advisory_role='ADVISORY-1', apply_advisory_budget=False)
        self.assertNotIn('_explicit_advisory_target', state['role_requirements']['ADVISORY-1'])
        self.assertNotIn('_explicit_advisory_target', state['role_requirements']['ADVISORY-2'])
        self.assertIs(observed_reqs[0]['ADVISORY-1']['_explicit_advisory_target'], True)
        self.assertIs(observed_reqs[0]['ADVISORY-2']['_explicit_advisory_target'], True)
        self.assertIsNotNone(observed_budgets[0])
        self.assertIs(observed_reqs[1]['ADVISORY-1']['_explicit_advisory_target'], True)
        self.assertNotIn('_explicit_advisory_target', observed_reqs[1]['ADVISORY-2'])
        self.assertIsNone(observed_budgets[1])

        # Degraded recovery rejects cross-role candidates (zero candidates[0] fallback).
        deg_state = self._shortage_state()
        deg_state['shortage_resolution']['strategy'] = 'advisory_plus_2r1s_degraded'
        deg_hooks = SimpleNamespace(select_for_state=lambda *a, **kw: {
            'ok': True, 'audit_seats': [{'role': 'REVIEW-1', 'profile_id': 'p-x:m-x', 'pool': 'p-x', 'model': 'm-x', 'family': 'fam-x'}],
        })
        self.assertIsNone(awsrc._select_degraded_recovery_seat_impl(deg_state, 'REVIEW-2', set(), set(), set(), set(), hooks=deg_hooks))

        # Post-recovery stability rejects BOTH formal swap (REVIEW-1 <-> REVIEW-2) AND advisory swap!
        swap_state = self._shortage_state()
        swap_state['shortage_recovered_once'] = True
        swap_state['remaining_roles'] = ['REVIEW-1', 'REVIEW-2']
        swap_state['locked_formal_profiles'] = {'REVIEW-1': 'p-1:m-1', 'REVIEW-2': 'p-2:m-2'}
        swap_hooks = SimpleNamespace(select_for_state=lambda *a, **kw: {
            'ok': True,
            'audit_seats': [
                {'role': 'REVIEW-1', 'profile_id': 'p-2:m-2'},
                {'role': 'REVIEW-2', 'profile_id': 'p-1:m-1'},
            ],
            'advisory_seats': [{'role': 'ADVISORY-1', 'profile_id': 'p-adv:m-adv', 'pool': 'p-adv'}],
        })
        self.assertFalse(awsrc._verify_shortage_lock_stability_impl(swap_state, hooks=swap_hooks))
        self.assertTrue(swap_state['shortage_aborted'])

        # ACL retry during shortage activation passes apply_advisory_budget=False.
        acl_budgets: list[bool] = []
        acl_state = self._shortage_state()
        acl_state['selection_policy'] = {'pool_allowed_roles': {'p-bad': ['REVIEW']}}

        def _acl_sel(_st, _r, _e, _b, _l, **kw):
            acl_budgets.append(kw.get('apply_advisory_budget'))
            return {'ok': True, 'quorum_shortage_resolution': {'triggered': True}, 'audit_seats': [],
                    'advisory_seats': [{'role': 'ADVISORY-1', 'profile_id': 'p-good:m-g', 'pool': 'p-good'}]}

        base_sel = {'ok': True, 'quorum_shortage_resolution': {'triggered': True}, 'audit_seats': [],
                    'advisory_seats': [{'role': 'ADVISORY-1', 'profile_id': 'p-bad:m-b', 'pool': 'p-bad'}]}
        resolved = awsr._resolve_shortage_advisory_acl_impl(acl_state, base_sel, ['REVIEW-1'], {'fam-author'}, hooks=SimpleNamespace(select_for_state=_acl_sel))
        self.assertIsNotNone(resolved)
        self.assertEqual(acl_budgets, [False])

    def test_uncommitted_overflow_reservation_settlement_frees_budget_for_sibling_wp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            budget = preflight._OverflowBudget(1)
            self.assertTrue(budget.try_reserve('WP-1:REVIEW-1'))
            self.assertFalse(budget.try_reserve('WP-2:REVIEW-1'))
            req_ns = SimpleNamespace(
                raw_output=str(root / 'raw.md'),
                receipt=str(root / 'final.json'),
                wp_audit_receipt=str(root / 'wp.json'),
            )
            seats_out: dict = {}
            state = {
                'wave_id': 'wave-settle', 'overflow_budget': budget,
                'shortage_aborted': False, 'advisory_cap_hold': None,
                'remaining_roles': ['REVIEW-1'], 'remaining_advisory_roles': [],
                'omitted_optional_advisory_roles': [], '_seats_out_ref': seats_out,
                'spec': {'requests': {'REVIEW-1': req_ns}},
                'role_requirements': {
                    'REVIEW-1': {
                        'require_readonly_fs_exclusive': True,
                        '_overflow_budget_reservation_key': 'WP-1:REVIEW-1',
                    },
                },
                'author_families': {'fam-author'}, 'selected_families': set(),
                'attempt_counts': {'REVIEW-1': 1}, 'failover_attempt_records': {}, 'reasons': [],
            }
            hooks = SimpleNamespace(
                select_for_state=lambda *a, **kw: {'ok': False, 'audit_seats': []},
                publish_terminal_seat_artifacts=lambda out, _rec: Path(out['_final_paths']['receipt']).write_text(json.dumps(out['payload']), encoding='utf-8'),
            )
            awsd._settle_uncommitted_overflow_reservations('WP-1', state, {}, hooks)
            self.assertNotIn('_overflow_budget_reservation_key', state['role_requirements']['REVIEW-1'])
            self.assertEqual(seats_out['REVIEW-1']['status'], 'hold')
            self.assertEqual(json.loads((root / 'final.json').read_text(encoding='utf-8'))['error_code'], 'overflow_unmediated_readonly_blocked')
            # Sibling WP can now immediately reserve the freed slot!
            self.assertTrue(budget.try_reserve('WP-2:REVIEW-1'))

    def test_p1_2_joint_select_hold_without_snapshot_aborts_and_p1_3_unknown_spawn_retained(self) -> None:
        # P1-2: Joint selection returning ok=False WITHOUT snapshot MUST abort recovery (zero fallback to old snapshot!).
        state = self._shortage_state()
        orig_locks = copy.deepcopy((state['locked_formal_profiles'], state['locked_formal_seats']))
        state['recovered_roles'] = {'REVIEW-1'}
        state['role_requirements']['REVIEW-1']['require_readonly_fs_exclusive'] = True
        calls = {'n': 0}

        def _hold_joint(_st, _r, *_a, **_kw):
            calls['n'] += 1
            if calls['n'] == 1:
                return {'ok': True, 'audit_seats': [{'role': 'REVIEW-1', 'profile_id': 'p-r1:m-r1', 'pool': 'p-r1', 'model': 'm-r1', 'family': 'fam-a'}]}
            return {'ok': False, 'hold': {'code': 'insufficient_cross_family_audit_pool'}}

        self.assertFalse(awsrc._recover_shortage_roles_impl(state, state['recovered_roles'], {}, hooks=SimpleNamespace(select_for_state=_hold_joint)))
        self.assertTrue(state['shortage_aborted'])
        self.assertEqual((state['locked_formal_profiles'], state['locked_formal_seats']), orig_locks)

        # P1-3: Unknown process_spawned=None completion retains reservation across subsequent dispatch rounds!
        budget = preflight._OverflowBudget(1)
        self.assertTrue(budget.try_reserve('WP-1:REVIEW-1'))
        st_unk = {
            'wave_id': 'w-unk', 'overflow_budget': budget, 'shortage_triggered': False,
            'shortage_aborted': False, 'advisory_cap_hold': None,
            'remaining_roles': [], 'remaining_advisory_roles': [],
            'omitted_optional_advisory_roles': [], 'attempt_counts': {}, 'failover_attempt_records': {},
            'reasons': [], 'locked_formal_profiles': {}, 'locked_advisory_profiles': {},
            'role_requirements': {'REVIEW-1': {'_overflow_budget_reservation_key': 'WP-1:REVIEW-1'}},
        }
        seats_out: dict = {'WP-1': {}}
        st_unk['_seats_out_ref'] = seats_out['WP-1']
        fut: Future = Future()
        fut.set_result({'profile_id': 'p1:m1', 'status': 'failed', 'receipt': 'r.json', 'reason': 'crash', 'process_spawned': None})
        noop = lambda *a, **kw: None
        hooks = SimpleNamespace(try_wave_failure_recovery=lambda *a, **kw: False, publish_terminal_seat_artifacts=noop, select_for_state=noop)
        awdl._handle_completed_futures_impl(
            [fut], {fut: ('WP-1', 'REVIEW-1', 'p1:m1', 'p1')},
            {'p1:m1'}, {'p1': 1}, set(), seats_out, {'WP-1': st_unk}, {}, hooks=hooks,
        )
        awsd._settle_uncommitted_overflow_reservations('WP-1', st_unk, {}, hooks)
        # Reservation MUST still be held (sibling WP-2 cannot steal it!).
        self.assertFalse(budget.try_reserve('WP-2:REVIEW-1'))
        self.assertIs(st_unk['role_requirements']['REVIEW-1'].get('_overflow_budget_unknown_spawn_retained'), True)


if __name__ == '__main__':
    unittest.main()
