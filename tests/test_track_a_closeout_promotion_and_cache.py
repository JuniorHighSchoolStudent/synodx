"""Slice 3C-2 AC-2 tests: keyed _OverflowBudget, tri-state witness, working_tree_diff & pre-spawn hold."""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli import audit_wave_dispatch_loop as awdl
from synodx.interfaces.cli import audit_wave_execution as awe
from synodx.interfaces.cli import dispatch_cmd_advisory_bridge as bridge
from synodx.interfaces.cli import dispatch_cmd_audit_preflight as preflight
from synodx.interfaces.cli import dispatch_cmd_audit_runner as runner
from synodx.interfaces.cli import dispatch_cmd_audit_seats as audit_seats
from synodx.interfaces.cli import dispatch_cmd_entrypoint as entry
from synodx.interfaces.cli import dispatch_working_tree_promotion as promo_mod
from synodx.interfaces.cli import dispatch_working_tree_runner as wt_runner
from synodx.interfaces.cli.audit_wave_seat_selection import _AuditWaveHooks
from synodx.orchestration.dispatch import dispatch_executor_profile as dep
from synodx.orchestration.dispatch import working_tree_diff as wt_diff


class UnifiedOverflowBudgetAndWitnessTests(unittest.TestCase):
    def _init_git_repo(self, repo: Path) -> Path:
        subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True)
        subprocess.run(['git', 'config', 'user.email', 't@example.com'], cwd=repo, check=True, capture_output=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True, capture_output=True)
        (repo / 'README.md').write_text('init\n', encoding='utf-8')
        subprocess.run(['git', 'add', 'README.md'], cwd=repo, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, capture_output=True)
        return repo

    def test_unified_overflow_budget_cap_reserve_commit_release(self) -> None:
        b = preflight._OverflowBudget(2)
        self.assertTrue(b.try_reserve('WP-1:REVIEW-1'))
        self.assertTrue(b.try_reserve('WP-1:REVIEW-1'))  # idempotent
        self.assertTrue(b.try_consume())
        self.assertFalse(b.try_reserve('WP-2:REVIEW-1'))  # 1 committed + 1 reserved == 2
        self.assertFalse(b.try_consume())
        self.assertTrue(b.release('WP-1:REVIEW-1'))
        self.assertFalse(b.release('WP-1:REVIEW-1'))  # idempotent
        self.assertTrue(b.try_reserve('WP-2:REVIEW-1'))
        self.assertTrue(b.commit('WP-2:REVIEW-1'))
        self.assertTrue(b.commit('WP-2:REVIEW-1'))  # idempotent
        self.assertFalse(b.release('WP-2:REVIEW-1'))  # committed cannot be released
        self.assertEqual(b.used, 2)

    def test_runner_and_entrypoint_lossless_tristate_child_hook_and_post_run_exceptions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = {'pool': 'p1', 'model': 'm1', 'modes': ['ask'], 'declared_readonly': True, 'argv_template': ['echo']}
            eff = {'audit_capability_policy': {}, 'model_credit_multipliers': {}}
            cfg = {'effective': eff, 'selection_policy': {}}

            def _run_case(fake_exec, *, after_run_side_effect=None):
                budget = preflight._OverflowBudget(1)
                self.assertTrue(budget.try_reserve('single:REVIEW-1:1'))
                args = argparse.Namespace(
                    now_ts=1000, no_record_usage=True, raw_output=str(root / 'raw.md'),
                    wp_audit_receipt=str(root / 'wp.json'), _audit_execution_state={},
                )
                fields = {
                    'role': 'REVIEW-1', 'pool': 'p1', 'model': 'm1', 'wp_id': 'WP-1',
                    'slice_id': 'S-1', 'code_anchor': 'a' * 40,
                    '_overflow_budget': budget, '_overflow_budget_key': 'single:REVIEW-1:1',
                }
                patches = [
                    mock.patch.object(runner, 'run_declarative_executor', side_effect=fake_exec),
                    mock.patch.object(runner, '_audit_telemetry_setup', return_value=({}, None, {})),
                    mock.patch.object(runner, '_audit_emit_telemetry'),
                ]
                if after_run_side_effect is not None:
                    patches.append(mock.patch.object(runner, '_audit_after_run', side_effect=after_run_side_effect))
                with patches[0], patches[1], patches[2]:
                    if len(patches) == 4:
                        with patches[3]:
                            return runner._run_audit_single_attempt(args, root, cfg, eff, 'dig', fields, 'openai-gpt', profile, 'prompt', [], 'task', 1000), budget
                    return runner._run_audit_single_attempt(args, root, cfg, eff, 'dig', fields, 'openai-gpt', profile, 'prompt', [], 'task', 1000), budget

            # (a) Post-child_process_hook launch exception -> process_spawned=True -> commit!
            def _exec_spawn_then_raise(_r, _p, _root, *, child_process_hook=None, **_kw):
                if child_process_hook:
                    child_process_hook()
                raise RuntimeError('mid_stream_crash')

            (_, _, omap_a, err_a, _), b_a = _run_case(_exec_spawn_then_raise)
            self.assertIs(omap_a['process_spawned'], True)
            self.assertIs(getattr(err_a, '_process_spawned', None), True)
            self.assertEqual(b_a.used, 1)

            # (b) Unknown executor exception without hook or False -> process_spawned=None -> conservative retain!
            def _exec_unknown_raise(_r, _p, _root, *, child_process_hook=None, **_kw):
                raise RuntimeError('unknown_boom')

            (_, _, omap_b, err_b, _), b_b = _run_case(_exec_unknown_raise)
            self.assertIsNone(omap_b['process_spawned'])
            self.assertIsNone(getattr(err_b, '_process_spawned', None))
            self.assertEqual(b_b.used, 0)
            self.assertFalse(b_b.try_reserve('other'))  # still conservatively reserved

            # (c) Explicit pre-spawn False -> release!
            def _exec_prespawn_false(_r, _p, _root, *, child_process_hook=None, **_kw):
                exc = RuntimeError('not_started')
                exc._process_spawned = False
                raise exc

            (_, _, omap_c, err_c, _), b_c = _run_case(_exec_prespawn_false)
            self.assertIs(omap_c['process_spawned'], False)
            self.assertIs(getattr(err_c, '_process_spawned', None), False)
            self.assertTrue(b_c.try_reserve('other'))

            # (d) Normal executor return followed by audit_verdict_invalid / OSError -> _process_spawned=True & commit!
            def _exec_ok(_r, _p, _root, *, child_process_hook=None, **_kw):
                if child_process_hook:
                    child_process_hook()
                return {'exit_code': 0, 'reply_text': 'bad', 'process_spawned': True}

            for post_exc in (ValueError('audit_verdict_invalid'), OSError('disk_full')):
                with self.assertRaises(type(post_exc)) as ctx:
                    _run_case(_exec_ok, after_run_side_effect=post_exc)
                self.assertIs(getattr(ctx.exception, '_process_spawned', None), True)

    def test_wave_staging_write_oserror_preserves_spawn_witness_and_physical_attempt_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            req = argparse.Namespace(
                raw_output=str(root / 'raw.md'),
                receipt=str(root / 'final.json'),
                wp_audit_receipt=str(root / 'wp.json'),
                task_file=str(root / 'task.md'),
            )
            seat = {'profile_id': 'p-adv:m-adv', 'pool': 'p-adv', 'model_id': 'm-adv', 'origin_family': 'fam-a'}
            fake_payload = {
                'status': 'dispatched', 'process_spawned': True, 'attempt_id': 'attempt-1',
                'execution': {'duration_ms': 12},
            }
            with (
                mock.patch.object(awe.dc, '_dispatch_audit', return_value=(fake_payload, 0)),
                mock.patch.object(awe, '_atomic_write_new_json', side_effect=OSError('staging_disk_full')),
            ):
                outcome = awe._execute_single_audit('WP-1', 'ADVISORY-1', req, seat, attempt_idx=1)
            self.assertEqual(outcome['status'], 'failed')
            self.assertEqual(outcome['receipt'], '')
            self.assertIs(outcome['process_spawned'], True)
            self.assertEqual(outcome['attempt_id'], 'attempt-1')
            self.assertIs(outcome['_hold_persist_failed'], True)

            budget = preflight._OverflowBudget(1)
            self.assertTrue(budget.try_reserve('WP-1:ADVISORY-1'))
            state = {
                'wave_id': 'w1', 'overflow_budget': budget, 'shortage_triggered': False,
                'advisory_role_sources': {'ADVISORY-1': 'explicit_required'},
                'locked_advisory_costs': {'ADVISORY-1': 3.0}, 'locked_advisory_cost': 3.0,
                'spent_advisory_cost': 0.0, 'spent_advisory_attempts': {},
                'role_requirements': {'ADVISORY-1': {'_overflow_budget_reservation_key': 'WP-1:ADVISORY-1'}},
                'attempt_counts': {}, 'failover_attempt_records': {}, 'reasons': [],
                'locked_formal_profiles': {}, 'locked_advisory_profiles': {},
            }
            fut: Future = Future()
            fut.set_result(outcome)
            seats_out: dict = {'WP-1': {}}
            noop = lambda *a, **kw: None
            hooks = _AuditWaveHooks(noop, noop, noop, noop, noop, noop, noop, noop, lambda *a, **kw: False, mock.Mock(), noop, noop)
            awdl._handle_completed_futures_impl(
                [fut], {fut: ('WP-1', 'ADVISORY-1', 'p-adv:m-adv', 'p-adv')},
                {'p-adv:m-adv'}, {'p-adv': 1}, set(), seats_out, {'WP-1': state}, {}, hooks=hooks,
            )
            self.assertEqual(budget.used, 1)
            self.assertEqual(state['spent_advisory_cost'], 3.0)
            self.assertEqual(state['locked_advisory_cost'], 0.0)
            self.assertEqual(state['spent_advisory_attempts'], {'attempt-1': 3.0})
            self.assertEqual(seats_out['WP-1']['ADVISORY-1']['receipt'], '')
            hooks.publish_terminal_seat_artifacts.assert_not_called()

    def test_working_tree_retry_latches_spawn_and_diff_budget_and_advisory_no_fallback(self) -> None:
        # Working-tree retry latches True permanently when attempt 1 spawned then hit audit_verdict_invalid.
        calls = {'n': 0}

        def _fake_disp(_args):
            calls['n'] += 1
            if calls['n'] == 1:
                e = ValueError('audit_verdict_invalid')
                e._process_spawned = True
                raise e
            e2 = dep.DispatchProfileError('overflow_unmediated_readonly_blocked')
            e2._process_spawned = False
            raise e2

        rec, code = wt_runner._invoke_seat_with_cold_start_retry(SimpleNamespace(receipt=None), _fake_disp)
        self.assertEqual(code, 1)
        self.assertIs(rec['process_spawned'], True)

        # All-False pre-spawn error returns process_spawned=False so budget releases!
        def _prespawn_disp(_args):
            e = dep.DispatchProfileError('overflow_unmediated_readonly_blocked')
            e._process_spawned = False
            raise e

        rec2, code2 = wt_runner._invoke_seat_with_cold_start_retry(SimpleNamespace(receipt=None), _prespawn_disp)
        self.assertEqual(code2, 1)
        self.assertIs(rec2['process_spawned'], False)

        # working_tree_diff.summarize_diff_attachment_budget fails closed on binary/overflow without truncation.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(['git', '-C', str(repo), 'init'], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@e.com'], check=True)
            subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'T'], check=True)
            (repo / 'a.txt').write_text('x' * 500, encoding='utf-8')
            subprocess.run(['git', '-C', str(repo), 'add', 'a.txt'], check=True)
            subprocess.run(['git', '-C', str(repo), 'commit', '-m', 'init'], check=True, capture_output=True)
            (repo / 'a.txt').write_text('y' * 500, encoding='utf-8')
            over = wt_diff.summarize_diff_attachment_budget(repo, ['a.txt'], max_bytes=64)
            self.assertFalse(over['ok'])
            self.assertTrue(over['overflow'])
            (repo / 'bin.dat').write_bytes(b'\x00\x01\x02')
            unsup = wt_diff.summarize_diff_attachment_budget(repo, ['bin.dat'], max_bytes=4096)
            self.assertFalse(unsup['ok'])
            self.assertTrue(unsup['unsupported_object'])

        # Single-seat ADVISORY-2 auto selection NEVER falls back to adv_seats[0] (ADVISORY-1).
        with (
            mock.patch.object(bridge, '_scan_project', return_value={'models': []}),
            mock.patch.object(bridge, '_load_executors', return_value=[]),
            mock.patch.object(bridge, '_prior_pool_usage', return_value=({}, {}, 'none')),
            mock.patch.object(bridge, '_resolve_quota', return_value=({}, None)),
            mock.patch.object(bridge, '_load_active_cooldowns', return_value={}),
            mock.patch.object(bridge, '_load_public_prior', return_value=None),
            mock.patch.object(bridge, 'select_seats', return_value={
                'ok': True, 'advisory_seats': [{'role': 'ADVISORY-1', 'pool': 'p1', 'model': 'm1'}],
            }),
            self.assertRaisesRegex(ValueError, 'advisory_seat_unavailable'),
        ):
            bridge._select_audit_seat_auto(
                Path('.'), SimpleNamespace(refresh_stale=False, now_ts=1000),
                {'effective': {}, 'selection_policy': {}},
                {'role': 'ADVISORY-2', 'pool': None},
                {'required_tool_access': 'any', 'require_sensitive_read_isolation': False},
                {'same_origin_families': {'fam-a'}, 'effective_tainted': {'fam-a'}, 'formal_seat_families': set()},
                1000,
            )

    def test_exclusive_prespawn_early_exits_and_entrypoint_oserror_release(self) -> None:
        # Pre-spawn exclusive failures in audit_seats route to overflow_unmediated_readonly_blocked (_process_spawned=False).
        fields = {'role': 'REVIEW-1', 'pool': 'p1', 'model': 'm1'}
        with self.assertRaises(dep.DispatchProfileError) as ctx1:
            audit_seats._load_and_validate_audit_profile(Path('.'), SimpleNamespace(), fields, {}, 1000, True)
        self.assertEqual(ctx1.exception.code, 'overflow_unmediated_readonly_blocked')
        self.assertIs(getattr(ctx1.exception, '_process_spawned', None), False)

        # Expired evidence at expires_at == now_ts fails closed under exclusive requirement.
        expired_valid = {('p1', 'm1', 'verified_readonly_invocation'): {'expires_at': 1000}}
        with self.assertRaises(dep.DispatchProfileError) as ctx2:
            audit_seats._load_and_validate_audit_profile(Path('.'), SimpleNamespace(), fields, expired_valid, 1000, True)
        self.assertEqual(ctx2.exception.code, 'overflow_unmediated_readonly_blocked')
        self.assertIs(getattr(ctx2.exception, '_process_spawned', None), False)

        # Entrypoint releases reserved single-seat budget on _resolve_safe_local_target OSError!
        budget = preflight._OverflowBudget(1)
        self.assertTrue(budget.try_reserve('single:REVIEW-1:99'))
        fake_fields = {
            'role': 'REVIEW-1', 'pool': 'p1', 'model': 'm1',
            '_overflow_budget': budget, '_overflow_budget_key': 'single:REVIEW-1:99',
        }
        with (
            mock.patch.object(entry, '_audit_request_fields', return_value=dict(fake_fields)),
            mock.patch.object(entry, '_audit_config_view', return_value={'effective': {}, 'selection_policy': {}}),
            mock.patch.object(entry, 'compute_effective_governance_policy_digest', return_value='dig'),
            mock.patch.object(entry, '_audit_author_context', return_value={}),
            mock.patch.object(entry, '_audit_seat_requirement', return_value={}),
            mock.patch.object(entry, '_audit_overflow_budget', return_value=budget),
            mock.patch.object(entry, '_audit_pricing_bundle', return_value={}),
            mock.patch.object(entry, '_resolve_audit_attempt_context', return_value=(fake_fields, {}, 'fam', {}, 'p', [], None, True)),
            mock.patch.object(entry, '_resolve_safe_local_target', side_effect=OSError('bad_path')),
            mock.patch.object(entry, '_audit_telemetry_setup', return_value=({}, None, {})),
            mock.patch.object(entry, '_emit_audit_raw_output_write_failed'),
            self.assertRaises(OSError) as octx,
        ):
            entry._dispatch_audit(SimpleNamespace(project_root='.', task_file=None, raw_output='x', inline_file=[], now_ts=1000))
        self.assertIs(getattr(octx.exception, '_process_spawned', None), False)
        self.assertTrue(budget.try_reserve('single:REVIEW-2:100'))

    def test_p0_1_partial_wt_promotion_no_sibling_leak_and_p1_4_cli_prespawn_hold(self) -> None:
        # P0-1: Partial promotion (REVIEW-1/REVIEW-2 allowed, SUP-1 blocked) MUST NOT mutate shared args.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            budget = preflight._OverflowBudget(2)
            base_args = SimpleNamespace(
                context_mode=None, require_readonly_repo=False,
                require_sensitive_read_isolation=False, audit_purpose='diff_review',
            )
            cfg_view = {'effective': {'audit_capability_policy': {'allow_unmediated_readonly_overflow': False}}}

            def _fake_eval(_root, _pol, *, role=None, **_kw):
                if role in ('REVIEW-1', 'REVIEW-2'):
                    return {'applicable': True, 'is_auto_escalation': True, 'allowed': True, 'reason': None}
                return {'applicable': True, 'is_auto_escalation': True, 'allowed': False, 'reason': 'overflow_unmediated_readonly_blocked'}

            with (
                mock.patch.object(promo_mod, 'build_working_tree_packaged_context', return_value={'ok': False, 'overflow': True, 'reason': 'packaged_context_exceeds_byte_limit'}),
                mock.patch.object(promo_mod, 'evaluate_overflow_promotion_with_mediation', side_effect=_fake_eval),
            ):
                promoted, flag, detail = promo_mod.maybe_promote_overflow_to_readonly(
                    base_args, root, cfg_view, ['a.py'], 'a' * 40, budget,
                    roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'),
                )
            self.assertTrue(flag)
            self.assertEqual(detail['blocked_roles'], {'SUP-1': 'overflow_unmediated_readonly_blocked'})
            self.assertFalse(getattr(promoted, 'require_readonly_repo', False))
            self.assertIsNone(getattr(promoted, 'context_mode', None))
            self.assertNotIn('SUP-1', promoted._role_overflow_promotions)
            self.assertIs(promoted._role_overflow_promotions['REVIEW-1']['require_readonly_fs_exclusive'], True)

        # P1-4: CLI execute_dispatch_subcommand preserves _process_spawned=False & routes to status='hold', code=1.
        captured: list[dict] = []

        def _raise_blocked(_args):
            preflight._raise_unmediated_overflow_blocked('test_cause')

        with (
            mock.patch.object(entry, '_validate_execution_claim_args'),
            mock.patch.object(entry, '_dispatch_audit', side_effect=_raise_blocked),
            mock.patch.object(entry, '_emit', side_effect=lambda rec, *_a, **_kw: captured.append(rec)),
        ):
            rc = entry.execute_dispatch_subcommand(SimpleNamespace(
                audit_exec_seat='REVIEW-1', working_tree_audit=False, working_tree=False,
                ephemeral_worktree=False, plan_draft=False, write_set=None,
                task_file=None, receipt=None, project_root='.',
            ))
        self.assertEqual(rc, 1)
        self.assertEqual(captured[0]['status'], 'hold')
        self.assertEqual(captured[0]['code'], 'overflow_unmediated_readonly_blocked')
        self.assertIs(captured[0]['process_spawned'], False)

    def test_r2_p0_1_serial_fallback_blocked_advisory_does_not_inherit_readonly_repo(self) -> None:
        # Formal seats hit readonly floor while explicit ADVISORY-1 is blocked from overflow promotion.
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr
        from synodx.interfaces.cli.dispatch_cmd_audit_seats import _audit_seat_requirement

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_git_repo(Path(tmp))
            ws = []
            for idx in range(3):
                rel = f'f_{idx}.py'
                (repo / rel).write_text(f'x = {idx}\n', encoding='utf-8')
                ws.append(rel)
            brief = repo / 'brief.md'
            brief.write_text('# Brief\n', encoding='utf-8')
            cfg_path = repo / 'policy.json'
            cfg_path.write_text(json.dumps({
                'schema': 'project-coop-config/1', 'project_id': 'r2-p0-1',
                'audit_capability_policy': {
                    'formal_seat_tool_access': 'readonly_repo',
                    'advisory_seat_tool_access': 'any',
                    'allow_auto_overflow_to_readonly_repo': False,
                    'packaged_context_max_files': 1,
                },
            }), encoding='utf-8')
            seen: dict[str, dict] = {}
            effective = json.loads(cfg_path.read_text('utf-8'))

            def _serial_dispatch(seat_args):
                role = seat_args.audit_exec_seat
                req = _audit_seat_requirement(seat_args, effective, {'role': role})
                seen[role] = {
                    'context_mode': getattr(seat_args, 'context_mode', None),
                    'require_readonly_repo': bool(getattr(seat_args, 'require_readonly_repo', False)),
                    'req': req,
                }
                return {'status': 'hold', 'code': 'overflow_to_readonly_repo_blocked', 'process_spawned': False}, 1

            args = SimpleNamespace(
                project_root=repo, policy=cfg_path, task_file=brief,
                plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
                ephemeral_worktree=False, author_family=['gemini'],
                write_set=ws, audit_roles='REVIEW-1,REVIEW-2,SUP-1,ADVISORY-1',
                wp_id='WP-R2-P0-1', slice_id='SLICE-R2',
                formal_seat_family=[], probe_budget='0', probe_all_pools=False,
                context_mode=None, require_readonly_repo=False, require_sensitive_read_isolation=False,
            )
            rec, _code = wtr.run_working_tree_audit_quorum(args, _serial_dispatch)
            self.assertEqual(rec['overflow_promotion_detail']['blocked_roles'], {'ADVISORY-1': 'overflow_to_readonly_repo_blocked'})
            self.assertEqual(seen['REVIEW-1']['req']['required_tool_access'], 'readonly_repo')
            self.assertEqual(seen['ADVISORY-1']['context_mode'], None)
            self.assertFalse(seen['ADVISORY-1']['require_readonly_repo'])
            self.assertEqual(seen['ADVISORY-1']['req']['required_tool_access'], 'any')
            self.assertEqual(seen['ADVISORY-1']['req']['effective_context_mode'], 'packaged_repo')

    def test_r2_p1_2_advisory_diff_attachment_failure_holds_required_and_skips_optional(self) -> None:
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_git_repo(Path(tmp))
            (repo / 'bin.dat').write_bytes(b'\x00\x01\x02binary')
            brief = repo / 'brief.md'
            brief.write_text('# Brief\n', encoding='utf-8')
            cfg_path = repo / 'policy.json'
            cfg_path.write_text(json.dumps({
                'schema': 'project-coop-config/1', 'project_id': 'r2-p1-2',
                'audit_capability_policy': {'advisory_seat_tool_access': 'any'},
            }), encoding='utf-8')
            dispatched: list[str] = []

            def _dispatch_audit(seat_args):
                dispatched.append(seat_args.audit_exec_seat)
                return {'status': 'hold', 'code': 'stub', 'process_spawned': False}, 1

            fake_plan = {
                'REVIEW-1': {'pool': 'p1', 'model': 'm1', 'family': 'openai', 'is_advisory': False},
                'SUP-1': {'pool': 'p2', 'model': 'm2', 'family': 'xai', 'is_advisory': False},
                'ADVISORY-1': {'pool': 'p-adv', 'model': 'm-adv', 'family': 'gemini', 'is_advisory': True, 'required_tool_access': 'any'},
            }
            shortage_meta = {'triggered': True, 'strategy': 'advisory_plus_1r1s', 'resolution': {'triggered': True, 'strategy': 'advisory_plus_1r1s'}}
            args_req = SimpleNamespace(
                project_root=repo, policy=cfg_path, task_file=brief,
                plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
                ephemeral_worktree=False, author_family=['gemini'],
                write_set=['bin.dat'], audit_roles='REVIEW-1,REVIEW-2,SUP-1',
                wp_id='WP-R2-P1-2-REQ', slice_id='SLICE-R2',
                formal_seat_family=[], probe_budget='0', probe_all_pools=False,
                require_readonly_repo=True, context_mode=None, require_sensitive_read_isolation=False,
            )
            with mock.patch.object(wtr, '_preallocate_parallel_audit_plan', return_value=(fake_plan, 0, shortage_meta)):
                rec_req, code_req = wtr.run_working_tree_audit_quorum(args_req, _dispatch_audit)
            self.assertNotEqual(code_req, 0)
            self.assertNotIn('ADVISORY-1', dispatched)
            adv_row = next(r for r in rec_req['seats'] if r['role'] == 'ADVISORY-1')
            self.assertEqual(adv_row['status'], 'hold')
            self.assertEqual(adv_row['error_code'], 'packaged_context_unsupported_object')
            self.assertIs(adv_row['process_spawned'], False)

            # Optional advisory (not explicitly in roles, not shortage_requires_advisory) is skipped with warning.
            dispatched.clear()
            fake_plan_opt = {
                **fake_plan,
                'REVIEW-2': {'pool': 'p3', 'model': 'm3', 'family': 'deepseek', 'is_advisory': False},
            }
            args_opt = SimpleNamespace(
                project_root=repo, policy=cfg_path, task_file=brief,
                plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
                ephemeral_worktree=False, author_family=['gemini'],
                write_set=['bin.dat'], audit_roles='REVIEW-1,REVIEW-2,SUP-1',
                wp_id='WP-R2-P1-2-OPT', slice_id='SLICE-R2',
                formal_seat_family=[], probe_budget='0', probe_all_pools=False,
                require_readonly_repo=True, context_mode=None, require_sensitive_read_isolation=False,
            )
            with mock.patch.object(wtr, '_preallocate_parallel_audit_plan', return_value=(fake_plan_opt, 0, {})):
                rec_opt, _ = wtr.run_working_tree_audit_quorum(args_opt, _dispatch_audit)
            self.assertNotIn('ADVISORY-1', dispatched)
            self.assertFalse(any(r['role'] == 'ADVISORY-1' for r in rec_opt['seats']))
            self.assertEqual(
                rec_opt.get('advisory_warnings'),
                [{'role': 'ADVISORY-1', 'status': 'skipped', 'reason': 'packaged_context_unsupported_object'}],
            )

    def test_r2_p1_3_explicit_context_mode_readonly_repo_preserved_for_advisory(self) -> None:
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr

        effective = {'audit_capability_policy': {'advisory_seat_tool_access': 'any'}}
        args = SimpleNamespace(
            context_mode='readonly_repo', require_readonly_repo=False,
            require_sensitive_read_isolation=False, audit_purpose='diff_review',
        )
        self.assertFalse(promo_mod.should_decouple_working_tree_advisory(args, effective, 'ADVISORY-1', plan_req_tool_access='any'))
        args_ro_flag = SimpleNamespace(
            context_mode=None, require_readonly_repo=True,
            require_sensitive_read_isolation=False, audit_purpose='diff_review',
        )
        self.assertTrue(promo_mod.should_decouple_working_tree_advisory(args_ro_flag, effective, 'ADVISORY-1', plan_req_tool_access='any'))

        captured_kw: dict = {}

        def _fake_select_seats(*_a, **kw):
            captured_kw.update(kw)
            return {'ok': False}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_view = {'effective': effective, 'selection_policy': {}}
            with (
                mock.patch.object(wtr, '_scan_project', return_value={'models': {}}),
                mock.patch.object(wtr, '_load_executors', return_value={}),
                mock.patch.object(wtr, '_prior_pool_usage', return_value=({}, {}, {})),
                mock.patch.object(wtr, '_resolve_quota', return_value=({}, {})),
                mock.patch.object(wtr, '_load_active_cooldowns', return_value={}),
                mock.patch.object(wtr, '_load_public_prior', return_value={}),
                mock.patch.object(wtr, 'select_seats', side_effect=_fake_select_seats),
            ):
                wtr._preallocate_parallel_audit_plan(root, args, cfg_view, ('REVIEW-1', 'SUP-1'), ['gemini'], 0)
            self.assertEqual(captured_kw.get('advisory_required_tool_access'), 'readonly_repo')

    def test_r3_p1_1_implicit_advisory_no_sri_leak_and_p1_2_serial_diff_attachment(self) -> None:
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr
        from synodx.policy.allocator.capability_discovery_allocator import allocate_diverse_topology

        # P1-1: 3 formal seats auto-promoted to exclusive mediated SRI + implicit ADVISORY-1 (any)
        # MUST pass ADVISORY-1's own non-SRI requirement into allocator so advisory_plus_1r1s succeeds.
        effective = {'audit_capability_policy': {'advisory_seat_tool_access': 'any'}}
        promo_req = {
            'required_tool_access': 'readonly_repo',
            'effective_context_mode': 'readonly_repo',
            'require_sensitive_read_isolation': True,
            'require_readonly_fs_exclusive': True,
        }
        args = SimpleNamespace(
            context_mode=None, require_readonly_repo=False, require_sensitive_read_isolation=False,
            audit_purpose='diff_review', _auto_overflow_promoted_ro=True,
            _role_overflow_promotions={'REVIEW-1': dict(promo_req), 'REVIEW-2': dict(promo_req), 'SUP-1': dict(promo_req)},
        )
        captured_kw: dict = {}

        def _fake_select_seats(*_a, **kw):
            captured_kw.update(kw)
            return {'ok': False}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch.object(wtr, '_scan_project', return_value={'models': {}}),
                mock.patch.object(wtr, '_load_executors', return_value={}),
                mock.patch.object(wtr, '_prior_pool_usage', return_value=({}, {}, {})),
                mock.patch.object(wtr, '_resolve_quota', return_value=({}, {})),
                mock.patch.object(wtr, '_load_active_cooldowns', return_value={}),
                mock.patch.object(wtr, '_load_public_prior', return_value={}),
                mock.patch.object(wtr, 'select_seats', side_effect=_fake_select_seats),
            ):
                wtr._preallocate_parallel_audit_plan(root, args, {'effective': effective, 'selection_policy': {}}, ('REVIEW-1', 'REVIEW-2', 'SUP-1'), ['google-gemini'], 0)
        reqs = captured_kw['audit_role_requirements']
        self.assertIn('ADVISORY-1', reqs)
        self.assertFalse(reqs['ADVISORY-1']['require_sensitive_read_isolation'])
        self.assertFalse(captured_kw['require_sensitive_read_isolation'])

        def _cand(pool: str, model: str, fam: str, *, sri: str, ta: str, med: str, cost: float) -> dict:
            return {
                'profile_id': f'{pool}:{model}', 'backend_pool_id': pool, 'runtime_id': pool,
                'model_id': model, 'exact_model_id': model, 'origin_family': fam,
                'tier': 'tier_s1', 'capability_tier': 'tier_s1', 'tier_taxonomy_version': 2,
                'permission_set_id': 'readonly_zero_shell_zero_write',
                'evidence_tier': 'verified_readonly_invocation',
                'available': True, 'quota_exhausted': False, 'handshake_passed': True,
                'expires_at': 9999999999, 'credit_multiplier': cost,
                'tool_access': ta, 'sensitive_read_isolation': sri, 'readonly_fs_mediation': med,
            }

        cands = [
            _cand('p-oai', 'm-oai', 'openai-gpt', sri='enforced', ta='readonly_repo', med='readonly_fs_exclusive', cost=0.5),
            _cand('p-xai', 'm-xai', 'xai-grok', sri='enforced', ta='readonly_repo', med='readonly_fs_exclusive', cost=0.5),
            _cand('p-gem', 'm-gem', 'google-gemini', sri='unverified', ta='any', med='unmediated_readonly', cost=0.0),
        ]
        alloc = allocate_diverse_topology(
            cands, exec_roles=(), audit_roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'),
            prior_tainted_families=frozenset({'google-gemini'}), audit_role_requirements=reqs,
            required_tool_access=captured_kw['required_tool_access'],
            advisory_required_tool_access=captured_kw['advisory_required_tool_access'],
            require_sensitive_read_isolation=captured_kw['require_sensitive_read_isolation'],
            advisory_seats_enabled=True, advisory_seat_count=1,
            audit_quorum_shortage_strategy='advisory_plus_1r1s',
        )
        self.assertEqual(alloc['quorum_shortage_resolution']['strategy'], 'advisory_plus_1r1s')
        self.assertEqual(alloc['quorum_shortage_resolution']['effective_quorum'], [1, 1])
        self.assertEqual([s['role'] for s in alloc['advisory_assignments']], ['ADVISORY-1'])

    def test_r3_p1_2_serial_fallback_enforces_advisory_diff_attachment_hold(self) -> None:
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_git_repo(Path(tmp))
            brief = repo / 'brief.md'
            brief.write_text('# Brief\n', encoding='utf-8')
            cfg_path = repo / 'policy.json'
            cfg_path.write_text(json.dumps({
                'schema': 'project-coop-config/1', 'project_id': 'r3-p1-2',
                'audit_capability_policy': {'advisory_seat_tool_access': 'any'},
            }), encoding='utf-8')
            dispatched: list[str] = []

            def _serial_fn(seat_args):
                dispatched.append(seat_args.audit_exec_seat)
                return {'status': 'hold', 'code': 'stub', 'process_spawned': False}, 1

            args_ser = SimpleNamespace(
                project_root=repo, policy=cfg_path, task_file=brief,
                plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
                ephemeral_worktree=False, author_family=['google-gemini'],
                write_set=['README.md'], audit_roles='REVIEW-1,REVIEW-2,SUP-1,ADVISORY-1',
                wp_id='WP-R3-SER', slice_id='SLICE-R3',
                formal_seat_family=[], probe_budget='0', probe_all_pools=False,
                require_readonly_repo=True, context_mode=None, require_sensitive_read_isolation=False,
            )
            rec_ser, code_ser = wtr.run_working_tree_audit_quorum(args_ser, _serial_fn)
            self.assertNotEqual(code_ser, 0)
            self.assertNotIn('ADVISORY-1', dispatched)
            adv_row = next(r for r in rec_ser['seats'] if r['role'] == 'ADVISORY-1')
            self.assertEqual(adv_row['status'], 'hold')
            self.assertEqual(adv_row['error_code'], 'working_tree_diff_empty')
            self.assertIs(adv_row['process_spawned'], False)

    def test_r4_p1_1_decoupled_advisory_pins_inline_over_project_default_ro(self) -> None:
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_git_repo(Path(tmp))
            (repo / 'README.md').write_text('changed\n', encoding='utf-8')
            brief = repo / 'brief.md'
            brief.write_text('# Brief\n', encoding='utf-8')
            cfg_path = repo / 'policy.json'
            cfg_dict = {
                'schema': 'project-coop-config/1', 'project_id': 'r4-p1-1',
                'audit_capability_policy': {
                    'default_context_mode': 'readonly_repo',
                    'advisory_seat_tool_access': 'any',
                },
            }
            cfg_path.write_text(json.dumps(cfg_dict), encoding='utf-8')
            seen_modes: list[tuple[str, str | None, str]] = []

            def _capture_serial(seat_args):
                if seat_args.audit_exec_seat == 'ADVISORY-1':
                    req = audit_seats._audit_seat_requirement(seat_args, cfg_dict, {'role': 'ADVISORY-1'})
                    seen_modes.append(('serial', seat_args.context_mode, req['effective_context_mode']))
                return {'status': 'hold', 'code': 'stub', 'process_spawned': False}, 1

            def _dispatch_audit(seat_args):
                if seat_args.audit_exec_seat == 'ADVISORY-1':
                    req = audit_seats._audit_seat_requirement(seat_args, cfg_dict, {'role': 'ADVISORY-1'})
                    seen_modes.append(('parallel', seat_args.context_mode, req['effective_context_mode']))
                return {'status': 'hold', 'code': 'stub', 'process_spawned': False}, 1

            fake_plan = {
                'REVIEW-1': {'pool': 'p1', 'model': 'm1', 'family': 'openai-gpt', 'is_advisory': False},
                'REVIEW-2': {'pool': 'p3', 'model': 'm3', 'family': 'deepseek', 'is_advisory': False},
                'SUP-1': {'pool': 'p2', 'model': 'm2', 'family': 'xai-grok', 'is_advisory': False},
                'ADVISORY-1': {'pool': 'p-adv', 'model': 'm-adv', 'family': 'google-gemini', 'is_advisory': True, 'required_tool_access': 'any'},
            }
            for mode_idx, fn in enumerate((_capture_serial, _dispatch_audit)):
                args_run = SimpleNamespace(
                    project_root=repo, policy=cfg_path, task_file=brief,
                    plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
                    ephemeral_worktree=False, author_family=['google-gemini'],
                    write_set=['README.md'], audit_roles='REVIEW-1,REVIEW-2,SUP-1,ADVISORY-1',
                    wp_id=f'WP-R4-{mode_idx}', slice_id='SLICE-R4',
                    formal_seat_family=[], probe_budget='0', probe_all_pools=False,
                    require_readonly_repo=True, context_mode='auto', require_sensitive_read_isolation=False,
                )
                with mock.patch.object(wtr, '_preallocate_parallel_audit_plan', return_value=(fake_plan, 0, {})):
                    wtr.run_working_tree_audit_quorum(args_run, fn)
            self.assertEqual(seen_modes, [('serial', 'inline', 'inline'), ('parallel', 'inline', 'inline')])

    def test_r4_p1_2_failover_spawn_latch_commits_budget(self) -> None:
        for second_err_kind in ('no_candidate', 'prespawn_blocked'):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                budget = preflight._OverflowBudget(1)
                self.assertTrue(budget.try_reserve('wt:REVIEW-1'))
                call_n = {'n': 0}

                def _fake_resolve(*_a, **_kw):
                    call_n['n'] += 1
                    if call_n['n'] == 1:
                        return (
                            {'role': 'REVIEW-1', 'pool': 'p1', 'model': 'm1', 'logical_audit_id': 'la-1', 'wave_id': 'w-1'},
                            {'required_tool_access': 'readonly_repo'}, 'openai-gpt', {'profile_id': 'p1:m1'},
                            'prompt', [], None, False,
                        )
                    if second_err_kind == 'prespawn_blocked':
                        preflight._raise_unmediated_overflow_blocked('reselect_blocked')
                    raise ValueError('audit_seat_unavailable')

                def _fake_run(*_a, **_kw):
                    return {'status': 'failed', 'process_spawned': True}, 2, {'process_spawned': True, 'timed_out': True}, None, 'd-1'

                args_fo = SimpleNamespace(
                    project_root=root, policy=None, task_file=None, audit_exec_seat='REVIEW-1',
                    raw_output=root / 'raw.md', wp_audit_receipt=root / 'wp.json', receipt=root / 'rec.json',
                    author_family=['google-gemini'], _overflow_budget=budget,
                    _audit_execution_state={'attempt_id': 'att-1', 'process_spawned': None},
                )
                with (
                    mock.patch.object(entry, '_audit_request_fields', return_value={'role': 'REVIEW-1'}),
                    mock.patch.object(entry, '_audit_config_view', return_value={'effective': {}}),
                    mock.patch.object(entry, 'compute_effective_governance_policy_digest', return_value='0' * 64),
                    mock.patch.object(entry, '_audit_author_context', return_value={'effective_tainted': {'google-gemini'}}),
                    mock.patch.object(entry, '_audit_seat_requirement', return_value={'required_tool_access': 'readonly_repo'}),
                    mock.patch.object(entry, '_audit_seat_tier', return_value='auto'),
                    mock.patch.object(entry, '_audit_capability_policy', return_value={'audit_max_failover_attempts': 1, 'audit_auto_failover_enabled': True}),
                    mock.patch.object(entry, '_audit_overflow_budget', return_value=budget),
                    mock.patch.object(entry, '_audit_pricing_bundle', return_value=None),
                    mock.patch.object(entry, '_resolve_audit_attempt_context', side_effect=_fake_resolve),
                    mock.patch.object(entry, '_prepare_attempt_staging', return_value=(args_fo, root / 's.md', root / 's.json')),
                    mock.patch.object(entry, '_run_audit_single_attempt', side_effect=_fake_run),
                    mock.patch.object(entry, '_audit_can_failover', return_value=True),
                    mock.patch.object(entry, '_record_audit_failover'),
                ):
                    with self.assertRaises(ValueError) as ctx:
                        entry._dispatch_audit(args_fo)
                self.assertIs(getattr(ctx.exception, '_process_spawned', None), True)
                self.assertIs(args_fo._audit_execution_state['process_spawned'], True)
                settled = promo_mod.settle_overflow_budget_for_outcome(
                    budget, 'wt:REVIEW-1', process_spawned=getattr(ctx.exception, '_process_spawned', None),
                )
                self.assertEqual(settled, 'committed')
                self.assertEqual(budget.used, 1)
                self.assertFalse(budget.try_reserve('wt:REVIEW-2'))


if __name__ == '__main__':
    unittest.main()
