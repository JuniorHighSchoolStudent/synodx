"""Regression tests for SynodX self-hosting dogfooding loop."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.interfaces.cli.cli_self_host_status import (
    SELF_HOST_STATUS_SCHEMA,
    build_live_self_host_status,
    render_self_host_status_markdown,
)
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import (
    _enforce_audit_readonly_preflight,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    compute_executor_fingerprint,
)
from synodx.interfaces.cli.dispatch_working_tree_runner import (
    WORKING_TREE_AUDIT_SCHEMA,
    run_working_tree_audit_quorum,
)
from synodx.interfaces.remote.mcp_stdio_server import handle_mcp_request
from synodx.orchestration.dispatch.ephemeral_worktree import open_ephemeral_worktree
from synodx.orchestration.dispatch.working_tree_audit import (
    build_working_tree_packaged_context,
    compute_working_tree_anchor,
)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ['git', '-C', str(cwd), *args],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f'git {args} failed: {proc.stderr}')


def _init_git_repo(root: Path) -> None:
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 'test@example.com')
    _git(root, 'config', 'user.name', 'Test')
    (root / 'tracked.py').write_text('x = 1\n', encoding='utf-8')
    (root / 'other_dirty.py').write_text('keep = "base"\n', encoding='utf-8')
    _git(root, 'add', '.')
    _git(root, 'commit', '-q', '-m', 'init')


class SelfHostingDogfoodLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, self.root)
        _init_git_repo(self.root)
        write_active_test_config(self.root, {"project_id": self.root.name})

    def test_working_tree_anchor_and_packaged_context_cover_modified_untracked_and_staged_delete(self) -> None:
        (self.root / 'tracked.py').write_text('x = 2\n', encoding='utf-8')
        (self.root / 'new_mod.py').write_text('y = 3\n', encoding='utf-8')
        (self.root / 'other_dirty.py').write_text('keep = "unrelated"\n', encoding='utf-8')

        anchor1 = compute_working_tree_anchor(self.root, ['tracked.py', 'new_mod.py'])
        self.assertEqual(len(anchor1['code_anchor']), 40)
        # Mismatched code_anchor must fail closed (B4).
        bad_pkg = build_working_tree_packaged_context(
            self.root, write_set=['tracked.py'], code_anchor='0' * 40,
        )
        self.assertFalse(bad_pkg['ok'])
        self.assertEqual(bad_pkg['reason'], 'audit_code_anchor_mismatch')

        # Staged deletion must still produce a real deletion diff against HEAD (B4).
        _git(self.root, 'rm', '-f', 'tracked.py')
        del_pkg = build_working_tree_packaged_context(
            self.root, write_set=['tracked.py', 'new_mod.py'], max_bytes=32768, max_files=10,
        )
        self.assertTrue(del_pkg['ok'], del_pkg)
        self.assertEqual(del_pkg['summary']['deleted_paths'], ['tracked.py'])
        self.assertIn('-x = 1', del_pkg['blocks'][0][1])
        self.assertIn('+y = 3', del_pkg['blocks'][0][1])

    def test_ephemeral_worktree_isolates_dirty_host_and_enforces_writeset_and_cas(self) -> None:
        (self.root / 'other_dirty.py').write_text('keep = "in_flight"\n', encoding='utf-8')
        (self.root / 'tracked.py').write_text('x = 10\n', encoding='utf-8')

        # 1) Happy path: sandbox sees dirty overlay, modifies write_set only, harvests cleanly.
        with open_ephemeral_worktree(self.root, ['tracked.py', 'added.py']) as session:
            sb = session['sandbox_root']
            self.assertEqual((sb / 'other_dirty.py').read_text(encoding='utf-8'), 'keep = "in_flight"\n')
            self.assertEqual((sb / 'tracked.py').read_text(encoding='utf-8'), 'x = 10\n')
            (sb / 'tracked.py').write_text('x = 99\n', encoding='utf-8')
            (sb / 'added.py').write_text('z = 42\n', encoding='utf-8')
            harvest = session['harvest']()
        self.assertTrue(harvest['ok'], harvest)
        self.assertEqual(sorted(harvest['applied_paths']), ['added.py', 'tracked.py'])
        self.assertEqual((self.root / 'tracked.py').read_text(encoding='utf-8'), 'x = 99\n')
        self.assertEqual((self.root / 'added.py').read_text(encoding='utf-8'), 'z = 42\n')
        self.assertEqual((self.root / 'other_dirty.py').read_text(encoding='utf-8'), 'keep = "in_flight"\n')

        # 2) Write-set violation: sandbox mutates outside write_set -> fail-closed, host untouched!
        with open_ephemeral_worktree(self.root, ['tracked.py']) as session:
            sb = session['sandbox_root']
            (sb / 'tracked.py').write_text('x = 500\n', encoding='utf-8')
            (sb / 'other_dirty.py').write_text('CORRUPTED\n', encoding='utf-8')
            bad_harvest = session['harvest']()
        self.assertFalse(bad_harvest['ok'])
        self.assertEqual(bad_harvest['code'], 'ephemeral_worktree_writeset_violation')
        self.assertEqual((self.root / 'tracked.py').read_text(encoding='utf-8'), 'x = 99\n')
        self.assertEqual((self.root / 'other_dirty.py').read_text(encoding='utf-8'), 'keep = "in_flight"\n')

        # 3) Concurrent host edit conflict -> CAS blocks overwrite!
        with open_ephemeral_worktree(self.root, ['tracked.py']) as session:
            sb = session['sandbox_root']
            (sb / 'tracked.py').write_text('x = 777\n', encoding='utf-8')
            (self.root / 'tracked.py').write_text('x = 888\n', encoding='utf-8')
            cas_harvest = session['harvest']()
        self.assertFalse(cas_harvest['ok'])
        self.assertEqual(cas_harvest['code'], 'ephemeral_worktree_host_conflict')
        self.assertEqual((self.root / 'tracked.py').read_text(encoding='utf-8'), 'x = 888\n')

        # 4) Non-regular object replacement (e.g. file -> directory or symlink) must NOT delete host file!
        with open_ephemeral_worktree(self.root, ['tracked.py']) as session:
            sb = session['sandbox_root']
            (sb / 'tracked.py').unlink()
            (sb / 'tracked.py').mkdir()
            unsup_harvest = session['harvest']()
        self.assertFalse(unsup_harvest['ok'])
        self.assertFalse(unsup_harvest['applied'])
        self.assertEqual(unsup_harvest['code'], 'ephemeral_worktree_unsupported_object')
        self.assertTrue((self.root / 'tracked.py').is_file())
        self.assertEqual((self.root / 'tracked.py').read_text(encoding='utf-8'), 'x = 888\n')

        # 5) Overlay unlinks pre-existing sandbox symlink before writing dirty host file (R3-B4).
        from synodx.orchestration.dispatch.ephemeral_worktree import _overlay_dirty_files
        outside_file = self.root.parent / f'outside-canary-{self.root.name}.txt'
        outside_file.write_text('OUTSIDE_UNTOUCHED', encoding='utf-8')
        self.addCleanup(lambda: outside_file.unlink(missing_ok=True))
        fake_sb = self.root / 'fake_sb'
        fake_sb.mkdir()
        link_dst = fake_sb / 'tracked.py'
        try:
            link_dst.symlink_to(outside_file)
        except OSError:
            pass
        else:
            _overlay_dirty_files(self.root, fake_sb, ['tracked.py'])
            self.assertFalse(link_dst.is_symlink())
            self.assertEqual(outside_file.read_text(encoding='utf-8'), 'OUTSIDE_UNTOUCHED')
            self.assertEqual(link_dst.read_text(encoding='utf-8'), 'x = 888\n')

    def _make_fake_audit_fn(self, seat_families: dict, *, tamper_state: dict | None = None):
        seen = {'exclude_families': [], 'prompts': {}, 'budgets': [], 'modes': []}

        def fake_dispatch_audit(seat_args):
            seen['exclude_families'].append(list(seat_args.exclude_family))
            seen['budgets'].append(getattr(seat_args, 'probe_budget', None))
            seen['modes'].append((
                getattr(seat_args, 'context_mode', None),
                bool(getattr(seat_args, 'require_readonly_repo', False)),
            ))
            role = seat_args.audit_exec_seat
            seen['prompts'][role] = Path(seat_args.task_file).read_text(encoding='utf-8')
            pool, model, fam = seat_families[role]
            verdict = 'PASS' if role.startswith('REVIEW') else 'SUPPORT'
            raw_bytes = f'VERDICT: {verdict}\nok\n'.encode('utf-8')
            Path(seat_args.raw_output).write_bytes(raw_bytes)
            disp_id = f'dsp-{role.lower()}'
            forged = bool((tamper_state or {}).get('tamper'))
            Path(seat_args.wp_audit_receipt).write_text(json.dumps({
                'schema': 'wp-audit-receipt/1', 'tier_taxonomy_version': 2,
                'wp_id': seat_args.wp_id, 'slice_id': seat_args.slice_id,
                'wave_id': getattr(seat_args, 'wave_id', None),
                'logical_audit_id': getattr(seat_args, 'logical_audit_id', None),
                'code_anchor_commit': seat_args.code_anchor,
                'dispatch_id': 'forged-id' if forged else disp_id,
                'seat': {'role': role, 'pool': pool, 'model_id': model,
                         'family': fam, 'profile_id': f'{pool}:{model}', 'tier': 'tier_s1'},
                'verdict': verdict,
                'raw_receipt_sha256': hashlib.sha256(raw_bytes).hexdigest(),
            }), encoding='utf-8')
            return {
                'status': 'dispatched', 'dispatch_id': disp_id,
                'execution': {'duration_ms': 120, 'executed_seat': {
                    'role': role, 'pool': pool, 'model_id': model,
                    'family': fam, 'profile_id': f'{pool}:{model}', 'tier': 'tier_s1',
                }},
            }, 0

        return fake_dispatch_audit, seen

    def test_working_tree_audit_quorum_forwards_distinct_formal_families(self) -> None:
        task_path = self.root / 'brief.md'
        task_path.write_text('# Review Brief\nCheck tracked.py.\n', encoding='utf-8')
        seat_families = {'REVIEW-1': ('pool-codex', 'm-codex', 'openai'),
                         'REVIEW-2': ('pool-xai', 'm-grok', 'xai'),
                         'SUP-1': ('pool-deepseek', 'm-ds', 'deepseek')}
        tamper_state = {'tamper': False}
        fake_fn, seen = self._make_fake_audit_fn(seat_families, tamper_state=tamper_state)
        args = SimpleNamespace(
            project_root=self.root, policy=None, task_file=task_path,
            plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
            ephemeral_worktree=False, author_family=['gemini'],
            write_set=['tracked.py'], audit_roles='REVIEW-1,REVIEW-2,SUP-1',
            wp_id='WP-SELF-HOST', slice_id='SLICE-DOGFOOD',
            formal_seat_family=[], probe_budget='0', probe_all_pools=False,
        )
        receipt, code = run_working_tree_audit_quorum(args, fake_fn)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt['schema'], WORKING_TREE_AUDIT_SCHEMA)
        self.assertTrue(receipt['all_passed'])
        self.assertEqual(seen['exclude_families'], [[], ['openai'], ['openai', 'xai']])
        self.assertEqual(seen['budgets'], [0, 0, 0])
        wp_doc = json.loads(Path(receipt['seats'][0]['wp_audit_receipt_path']).read_text(encoding='utf-8'))
        per_seat_disp = Path(receipt['seats'][0]['wp_audit_receipt_path']).parent / 'REVIEW-1-dispatch-receipt.json'
        self.assertTrue(per_seat_disp.is_file())
        self.assertEqual(json.loads(per_seat_disp.read_text(encoding='utf-8'))['dispatch_id'], wp_doc['dispatch_id'])
        self.assertIn('VERDICT: PASS', seen['prompts']['REVIEW-1'])
        self.assertIn('VERDICT: SUPPORT', seen['prompts']['SUP-1'])
        self.assertEqual(receipt['distinct_formal_families'], ['deepseek', 'openai', 'xai'])

        adv_only_args = SimpleNamespace(**{**vars(args), 'audit_roles': 'ADVISORY-1'})
        with self.assertRaisesRegex(ValueError, 'formal_audit_roles_required'):
            run_working_tree_audit_quorum(adv_only_args, fake_fn)

        tamper_state['tamper'] = True
        forged_rec, forged_code = run_working_tree_audit_quorum(args, fake_fn)
        self.assertEqual(forged_code, 2)
        self.assertEqual(forged_rec['seats'][0]['error_code'], 'wp_receipt_binding_mismatch')
        tamper_state['tamper'] = False

        seat_families['SUP-1'] = ('pool-codex-2', 'm-codex-2', 'openai')
        bad_receipt, bad_code = run_working_tree_audit_quorum(args, fake_fn)
        self.assertEqual(bad_code, 2)
        self.assertEqual(bad_receipt['status'], 'quorum_family_collision')

    def test_working_tree_audit_overflow_promotion_and_mcp_global_config_forwarding(self) -> None:
        task_path = self.root / 'brief.md'
        task_path.write_text('# Review Brief\n', encoding='utf-8')
        seat_families = {'REVIEW-1': ('pool-codex', 'm-codex', 'openai'),
                         'REVIEW-2': ('pool-xai', 'm-grok', 'xai'),
                         'SUP-1': ('pool-deepseek', 'm-ds', 'deepseek')}
        fake_fn, seen = self._make_fake_audit_fn(seat_families)
        large_ws = []
        for idx in range(22):
            rel = f'mod_{idx}.py'
            (self.root / rel).write_text(f'v = {idx}\n', encoding='utf-8')
            large_ws.append(rel)
        cfg_path = self.root / 'allow-unmediated-overflow.json'
        cfg_path.write_text(json.dumps({
            'schema': 'project-coop-config/1', 'project_id': 'wt-overflow',
            'audit_capability_policy': {'allow_unmediated_readonly_overflow': True},
        }), encoding='utf-8')
        large_args = SimpleNamespace(
            project_root=self.root, policy=cfg_path, task_file=task_path,
            plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
            ephemeral_worktree=False, author_family=['gemini'],
            write_set=[','.join(large_ws)], audit_roles='REVIEW-1,REVIEW-2,SUP-1',
            wp_id='WP-LARGE', slice_id='SLICE-LARGE',
            formal_seat_family=[], probe_budget='0', probe_all_pools=False,
        )
        promoted_rec, promoted_code = run_working_tree_audit_quorum(large_args, fake_fn)
        self.assertEqual(promoted_code, 0, promoted_rec)
        self.assertTrue(promoted_rec['overflow_rerouted_to_readonly_repo'])
        self.assertEqual(seen['modes'], [('readonly_repo', True), ('readonly_repo', True), ('readonly_repo', True)])

        from synodx.interfaces.remote.mcp_orchestration_tools import _build_review_namespace
        glob_cfg = self.root / 'custom-global.json'
        proj_cfg = self.root / 'custom-project.json'
        ns = _build_review_namespace(
            self.root, glob_cfg, proj_cfg, task_path,
            {'write_set': ['tracked.py'], 'author_family': 'gemini'},
        )
        self.assertEqual(ns.global_config_path, glob_cfg)
        self.assertEqual(ns.policy, proj_cfg)

    def test_scan_error_blocks_harvest_and_overflow_and_probe_budgets_stay_bounded(self) -> None:
        from synodx.interfaces.cli.dispatch_cmd_package_select import _should_eager_background_probe

        # R1: Directory scan failure during harvest must fail closed (0 host deletions).
        with open_ephemeral_worktree(self.root, ['tracked.py']) as session:
            with mock.patch('os.walk', side_effect= lambda _b, **kw: (kw['onerror'](OSError('perm')), ())[-1]):
                scan_res = session['harvest']()
        self.assertFalse(scan_res['ok'])
        self.assertFalse(scan_res['applied'])
        self.assertEqual(scan_res['code'], 'ephemeral_worktree_scan_failed')
        self.assertTrue((self.root / 'tracked.py').is_file())

        # R6-B2 + R7-B2: Same-file write during temp fsync before os.replace aborts without overwriting external edit.
        (self.root / 'f1.py').write_text('a = 1\n', encoding='utf-8')
        (self.root / 'f2.py').write_text('b = 1\n', encoding='utf-8')
        with open_ephemeral_worktree(self.root, ['f1.py', 'f2.py']) as session:
            sb = session['sandbox_root']
            (sb / 'f1.py').write_text('a = 2\n', encoding='utf-8')
            (sb / 'f2.py').write_text('b = 2\n', encoding='utf-8')
            orig_fsync = os.fsync
            fsync_calls = []

            def race_during_f2_fsync(fd):
                orig_fsync(fd)
                fsync_calls.append(fd)
                if len(fsync_calls) == 2:
                    (self.root / 'f2.py').write_text('b = "EXTERNAL"\n', encoding='utf-8')

            with mock.patch('os.fsync', side_effect=race_during_f2_fsync):
                race_res = session['harvest']()
        self.assertFalse(race_res['ok'])
        self.assertEqual(race_res['code'], 'ephemeral_worktree_host_conflict')
        self.assertEqual((self.root / 'f2.py').read_text(encoding='utf-8'), 'b = "EXTERNAL"\n')
        self.assertEqual((self.root / 'f1.py').read_text(encoding='utf-8'), 'a = 1\n')

        # R8-B1: Partial/zero os.write loops cleanly or aborts without truncating host file.
        (self.root / 'f1.py').write_text('original_8b', encoding='utf-8')
        with open_ephemeral_worktree(self.root, ['f1.py']) as session:
            (session['sandbox_root'] / 'f1.py').write_text('new_data_8b', encoding='utf-8')
            with mock.patch('os.write', return_value=0):
                with self.assertRaises(OSError):
                    session['harvest']()
        self.assertEqual((self.root / 'f1.py').read_text(encoding='utf-8'), 'original_8b')

    def test_mcp_verify_stdout_isolation_and_overflow_probe_budgets(self) -> None:
        from synodx.interfaces.cli.dispatch_cmd_package_select import _should_eager_background_probe
        import contextlib
        import io

        # R8-B2 + B3: MCP coop_verify_changed keeps stdout silent and passes include_changed=True.
        buf = io.StringIO()
        with mock.patch('synodx.interfaces.governance.verification.run_changed_verification',
                        side_effect=lambda *a, **kw: (print('NOISE_STDOUT'), (True, {'mode': 'changed', 'kw': kw}))[-1]) as m_ver:
            with contextlib.redirect_stdout(buf):
                mcp_ver = handle_mcp_request(
                    {
                        'jsonrpc': '2.0', 'id': 12, 'method': 'tools/call',
                        'params': {'name': 'coop_verify_changed',
                                   'arguments': {'test_modules': ['tests.test_mcp_stdio_server']}},
                    },
                    project_root=self.root,
                )
        self.assertEqual(buf.getvalue(), '')
        self.assertFalse(mcp_ver['result']['isError'], mcp_ver)
        self.assertIs(m_ver.call_args.kwargs.get('include_changed'), True)

        # R3 + R4: max_wave_overflow_reroutes=0 blocks auto-promotion; probed_count deducts budget without eager flip.
        cfg_dir = self.root / '.git' / 'synodx'
        cfg_dir.mkdir(parents=True, exist_ok=True)
        proj_cfg = cfg_dir / 'project-config.json'
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root, {
            'schema': 'project-coop-config/1',
            'project_id': 'budget-check',
            'audit_capability_policy': {'max_wave_overflow_reroutes': 0},
        }, config_path=proj_cfg, project_id='budget-check')
        task_path = self.root / 'brief.md'
        task_path.write_text('# Brief\n', encoding='utf-8')
        large_ws = []
        for idx in range(22):
            rel = f'm_{idx}.py'
            (self.root / rel).write_text('x = 1\n', encoding='utf-8')
            large_ws.append(rel)
        seat_families = {'REVIEW-1': ('pool-codex', 'm-codex', 'openai'),
                         'REVIEW-2': ('pool-xai', 'm-grok', 'xai'),
                         'SUP-1': ('pool-deepseek', 'm-ds', 'deepseek')}
        base_fn, _ = self._make_fake_audit_fn(seat_families)
        seen_seat_args: list[object] = []

        def budgeted_fn(s_args):
            seen_seat_args.append(s_args)
            rec, code = base_fn(s_args)
            rec['scheduling_decision'] = {'probe_budget': {'probed_count': 1, 'remaining': 3}}
            return rec, code

        args = SimpleNamespace(
            project_root=self.root, policy=proj_cfg, task_file=task_path,
            plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
            ephemeral_worktree=False, author_family=['gemini'],
            write_set=[','.join(large_ws)], audit_roles='REVIEW-1,REVIEW-2,SUP-1',
            wp_id='WP-CAP0', slice_id='SLICE-CAP0',
            formal_seat_family=[], probe_budget=None, probe_all_pools=False,
        )
        rec, code = run_working_tree_audit_quorum(args, budgeted_fn)
        self.assertEqual(code, 0, rec)
        self.assertFalse(rec['overflow_rerouted_to_readonly_repo'])
        self.assertEqual([s.probe_budget for s in seen_seat_args], [4, 3, 2])
        self.assertFalse(_should_eager_background_probe(seen_seat_args[0], {}))
        self.assertFalse(_should_eager_background_probe(seen_seat_args[1], {}))

    def test_zero_arg_self_host_status_and_mcp_tool(self) -> None:
        cfg_dir = self.root / '.git' / 'synodx'
        cfg_dir.mkdir(parents=True, exist_ok=True)
        proj_cfg = cfg_dir / 'project-config.json'
        glob_cfg = self.root / 'isolated-global-config.json'
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root, {
            'schema': 'project-coop-config/1',
            'project_id': 'dogfood-demo',
            'quorum_min_reviewers': 2,
            'quorum_min_supervisors': 1,
        }, config_path=proj_cfg, project_id='dogfood-demo')
        status = build_live_self_host_status(
            self.root, sync=True, now_ts=2000,
            global_config_path=glob_cfg, project_config_path=proj_cfg,
            use_global_fallbacks=False,
        )
        self.assertEqual(status['schema'], SELF_HOST_STATUS_SCHEMA)
        self.assertTrue(status['matrix_synced'])
        self.assertEqual(status['quorum']['min_reviewers'], 2)
        self.assertEqual(status['quorum']['min_supervisors'], 1)
        self.assertFalse(status['self_host_readiness']['cross_family_audit_ready'])
        md = render_self_host_status_markdown(status)
        self.assertIn('SynodX Self-Host Status: dogfood-demo', md)

        resp = handle_mcp_request(
            {
                'jsonrpc': '2.0', 'id': 11, 'method': 'tools/call',
                'params': {'name': 'coop_self_host_status', 'arguments': {'sync': False}},
            },
            project_root=self.root,
            global_config_path=glob_cfg,
            project_config_path=proj_cfg,
        )
        self.assertFalse(resp['result']['isError'], resp)
        self.assertEqual(
            resp['result']['structuredContent']['schema'], SELF_HOST_STATUS_SCHEMA,
        )

        # Unverified pools across 3 distinct families must NOT claim cross_family_audit_ready=True (B5)!
        fake_models = [
            {'pool': 'p1', 'model_id': 'm1', 'origin_family': 'fam-1', 'capability_tier': 'tier_s1', 'tier_taxonomy_version': 2},
            {'pool': 'p2', 'model_id': 'm2', 'origin_family': 'fam-2', 'capability_tier': 'tier_s1', 'tier_taxonomy_version': 2},
            {'pool': 'p3', 'model_id': 'm3', 'origin_family': 'fam-3', 'capability_tier': 'tier_s1', 'tier_taxonomy_version': 2},
        ]
        fake_execs = [
            {'pool': f'p{i}', 'model_id': f'm{i}', 'modes': ['ask'], 'declared_readonly': True,
             'argv_template': ['python', '-c', 'pass'], 'stdin_mode': 'none',
             'capability_boundary': {'tool_access': 'none'}}
            for i in (1, 2, 3)
        ]
        with mock.patch('synodx.interfaces.cli.cli_self_host_status.run_control_center_scan',
                        return_value={'models': fake_models}), \
             mock.patch('synodx.interfaces.cli.cli_self_host_status.load_turn_executors',
                        return_value=fake_execs):
            unverified = build_live_self_host_status(
                self.root, sync=False, now_ts=2000,
                global_config_path=glob_cfg, project_config_path=proj_cfg,
                use_global_fallbacks=False,
            )
        self.assertFalse(unverified['self_host_readiness']['cross_family_audit_ready'])
        self.assertEqual(unverified['self_host_readiness']['ready_readonly_audit_pools'], [])
        self.assertEqual(unverified['self_host_readiness']['probeable_readonly_audit_pools'], ['p1', 'p2', 'p3'])

        # R7-B4: pool_model_controls.denied_models must also mark pool NOT probeable/ready.
        proj_cfg.write_text(json.dumps({
            'schema': 'project-coop-config/1',
            'project_id': 'dogfood-demo',
            'quorum_min_reviewers': 2,
            'quorum_min_supervisors': 1,
            'pool_model_controls': {'p1': {'denied_models': ['m1']}},
        }), encoding='utf-8')
        with mock.patch('synodx.interfaces.cli.cli_self_host_status.run_control_center_scan',
                        return_value={'models': fake_models}), \
             mock.patch('synodx.interfaces.cli.cli_self_host_status.load_turn_executors',
                        return_value=fake_execs):
            denied_status = build_live_self_host_status(
                self.root, sync=False, now_ts=2000,
                global_config_path=glob_cfg, project_config_path=proj_cfg,
                use_global_fallbacks=False,
            )
        self.assertEqual(denied_status['self_host_readiness']['probeable_readonly_audit_pools'], ['p2', 'p3'])

    def test_readonly_preflight_allows_anchored_dirty_working_tree_and_detects_drift(self) -> None:
        (self.root / 'tracked.py').write_text('x = 123\n', encoding='utf-8')
        anchor = compute_working_tree_anchor(self.root, ['tracked.py'])
        profile = {
            'pool': 'pool-ro', 'model_id': 'm-ro', 'modes': ['ask'],
            'declared_readonly': True, 'argv_template': ['echo'],
            'stdin_mode': 'prompt',
            'capability_boundary': {'tool_access': 'readonly_repo'},
        }
        fp = compute_executor_fingerprint(profile, mode='ask')
        valid = {
            ('pool-ro', 'm-ro', 'verified_readonly_invocation'): {
                'executor_fingerprint': fp,
                'verified_tool_access': 'readonly_repo',
            },
        }
        fields = {
            'pool': 'pool-ro', 'model': 'm-ro',
            'code_anchor': anchor['code_anchor'],
            'working_tree': True, 'working_tree_anchor': anchor,
        }
        _enforce_audit_readonly_preflight(
            self.root, SimpleNamespace(), fields, profile, valid,
            req_ro=True, req_sri=False,
        )
        self.assertIn('_before_snap', fields)
        # Mutating tracked.py invalidates the working-tree anchor fail-closed!
        (self.root / 'tracked.py').write_text('x = 456\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'audit_code_anchor_mismatch'):
            _enforce_audit_readonly_preflight(
                self.root, SimpleNamespace(), dict(fields), profile, valid,
                req_ro=True, req_sri=False,
            )

    def test_parallel_working_tree_audit_preserves_explicit_advisory_readonly_repo(self) -> None:
        import synodx.interfaces.cli.dispatch_working_tree_runner as wtr

        (self.root / 'tracked.py').write_text('x = 99\n', encoding='utf-8')
        task_path = self.root / 'brief-ro.md'
        task_path.write_text('# Review Brief\nCheck tracked.py.\n', encoding='utf-8')
        seen_ro: dict[str, bool] = {}

        def _dispatch_audit(seat_args):
            role = seat_args.audit_exec_seat
            seen_ro[role] = bool(getattr(seat_args, 'require_readonly_repo', False))
            if role == 'ADVISORY-1' and seen_ro[role]:
                raise ValueError('audit_seat_unavailable')
            return {'status': 'dispatched', 'dispatch_id': f'd-{role}'}, 0

        fake_plan = {
            'REVIEW-1': {'pool': 'p1', 'model': 'm1', 'family': 'fam-1', 'is_advisory': False},
            'REVIEW-2': {'pool': 'p3', 'model': 'm3', 'family': 'fam-3', 'is_advisory': False},
            'SUP-1': {'pool': 'p2', 'model': 'm2', 'family': 'fam-2', 'is_advisory': False},
            'ADVISORY-1': {'pool': 'p-adv', 'model': 'm-adv', 'family': 'fam-author',
                           'is_advisory': True, 'required_tool_access': 'any'},
        }
        explicit_args = SimpleNamespace(
            project_root=self.root, policy=None, task_file=task_path,
            plan_draft=False, audit_exec_seat=None, advisory_bridge_raw=None,
            ephemeral_worktree=False, author_family=['fam-author'],
            write_set=['tracked.py'], audit_roles='REVIEW-1,REVIEW-2,SUP-1,ADVISORY-1',
            wp_id='WP-EXPLICIT-RO', slice_id='SLICE-DOGFOOD',
            formal_seat_family=[], probe_budget='0', probe_all_pools=False,
            require_readonly_repo=True,
        )
        with mock.patch.object(wtr, '_preallocate_parallel_audit_plan', return_value=(fake_plan, 0)):
            rec, code = run_working_tree_audit_quorum(explicit_args, _dispatch_audit)
        self.assertEqual(code, 2)
        self.assertTrue(seen_ro.get('ADVISORY-1'))
        adv_row = next(r for r in rec['seats'] if r['role'] == 'ADVISORY-1')
        self.assertEqual(adv_row['status'], 'hold')
        self.assertEqual(adv_row['error_code'], 'audit_seat_unavailable')
        self.assertNotEqual(rec['status'], 'quorum_family_collision')

    def test_fd1_subprocess_stdout_isolation_quota_readiness_and_mode_cas(self) -> None:
        import os
        import subprocess
        import sys
        from synodx.interfaces.remote.mcp_orchestration_tools import tool_verify_changed
        from synodx.runtime.evidence.capability_evidence_ledger import record_evidence

        # 1) R10-R1-B1: Child subprocess inheriting fd 1 inside tool_verify_changed must NOT write to fd 1 pipe!
        sys.stdout.flush()
        r_fd, w_fd = os.pipe()
        saved_1 = os.dup(1)
        try:
            os.dup2(w_fd, 1)
            os.close(w_fd)
            w_fd = -1

            def _noisy_verify(*_a, **_k):
                subprocess.run([sys.executable, '-c', 'import sys; sys.stdout.write("LEAKED_CHILD_STDOUT")'], check=True)
                return True, {'mode': 'unit'}

            with mock.patch('synodx.interfaces.governance.verification.run_changed_verification', side_effect=_noisy_verify):
                res = tool_verify_changed(self.root, None, None, {})
            self.assertTrue(res['ok'])
        finally:
            os.dup2(saved_1, 1)
            os.close(saved_1)
            if w_fd >= 0:
                os.close(w_fd)
        leaked = os.read(r_fd, 4096)
        os.close(r_fd)
        self.assertEqual(leaked, b'')

        # 2) R10-R2-B1: Valid write evidence WITHOUT quota declaration must report ready_for_work=False.
        record_evidence(self.root, pool='pq', model='mq', evidence_tier='verified_isolated_write',
                        now_ts=1900, ttl_seconds=7200, sync_global=False)
        fake_m = [{'pool': 'pq', 'model_id': 'mq', 'origin_family': 'fam-q', 'capability_tier': 'tier_e2', 'tier_taxonomy_version': 2}]
        fake_e = [{'pool': 'pq', 'model_id': 'mq', 'modes': ['work'], 'declared_readonly': False,
                   'argv_template': [sys.executable, '-c', 'pass'], 'stdin_mode': 'none', 'approval_mode': 'auto_approve'}]
        with mock.patch('synodx.interfaces.cli.cli_self_host_status.run_control_center_scan', return_value={'models': fake_m}), \
             mock.patch('synodx.interfaces.cli.cli_self_host_status.load_turn_executors', return_value=fake_e):
            st_no_q = build_live_self_host_status(self.root, sync=False, now_ts=2000, use_global_fallbacks=False)
        pq_row = next(r for r in st_no_q['pools'] if r['pool'] == 'pq')
        self.assertFalse(pq_row['ready_for_work'])

        # 3) R10-R2-B2: Ephemeral worktree detects mode-only change & mode-only host CAS conflict.
        (self.root / 'tracked.py').write_text('x = 1\n', encoding='utf-8')
        os.chmod(self.root / 'tracked.py', 0o666)
        try:
            with open_ephemeral_worktree(self.root, ['tracked.py']) as session:
                os.chmod(session['sandbox_root'] / 'tracked.py', 0o444)
                hv = session['harvest']()
            self.assertTrue(hv['ok'], hv)
            self.assertEqual(hv['applied_paths'], ['tracked.py'])
            os.chmod(self.root / 'tracked.py', 0o666)
            with open_ephemeral_worktree(self.root, ['tracked.py']) as session:
                (session['sandbox_root'] / 'tracked.py').write_text('x = 2\n', encoding='utf-8')
                os.chmod(self.root / 'tracked.py', 0o444)
                cas_hv = session['harvest']()
            self.assertFalse(cas_hv['ok'])
            self.assertEqual(cas_hv['code'], 'ephemeral_worktree_host_conflict')
        finally:
            os.chmod(self.root / 'tracked.py', 0o666)

    def test_default_working_tree_audit_uses_diff_review_context(self) -> None:
        import argparse
        from synodx.interfaces.cli.cli_dispatch_parser import register_dispatch_subcommand
        from synodx.interfaces.cli.dispatch_cmd_audit_seats import _audit_seat_requirement

        (self.root / 'tracked.py').write_text('x = 77\n', encoding='utf-8')
        task_p = self.root / 'wt-default-brief.md'
        task_p.write_text('# Brief\nReview tracked.py.\n', encoding='utf-8')
        parser = argparse.ArgumentParser()
        register_dispatch_subcommand(parser.add_subparsers(dest='command'))
        parsed = parser.parse_args([
            'dispatch', '--working-tree-audit', '--task-file', str(task_p),
            '--project-root', str(self.root), '--author-family', 'gemini',
            '--write-set', 'tracked.py', '--audit-roles', 'REVIEW-1,REVIEW-2,SUP-1',
            '--probe-budget', '0',
        ])
        self.assertFalse(getattr(parsed, '_audit_purpose_explicit', False))
        seen_purposes: list[str] = []

        def _capture_fn(seat_args):
            seen_purposes.append(seat_args.audit_purpose)
            req = _audit_seat_requirement(seat_args, {}, {'role': seat_args.audit_exec_seat})
            self.assertEqual(req['effective_context_mode'], 'packaged_repo')
            return {'status': 'hold', 'code': 'audit_seat_unavailable'}, 1

        run_working_tree_audit_quorum(parsed, _capture_fn)
        self.assertEqual(seen_purposes, ['diff_review', 'diff_review', 'diff_review'])

    def test_unicode_deleted_diff_matrix_derived_readiness_and_single_seat_wt_drift(self) -> None:
        import sys
        from synodx.interfaces.cli.dispatch_cmd_audit_post_gate import _audit_working_tree_post_drift_gate
        from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
        from synodx.storage.ledgers.store_project_capability_matrix import save_synced_project_matrix

        # 1) R12-B2: Non-ASCII tracked filename staged deletion produces real deletion diff.
        (self.root / '中.py').write_text('val = 42\n', encoding='utf-8')
        _git(self.root, 'add', '中.py')
        _git(self.root, 'commit', '-m', 'add unicode')
        _git(self.root, 'rm', '-f', '中.py')
        uni_pkg = build_working_tree_packaged_context(self.root, write_set=['中.py'])
        self.assertTrue(uni_pkg['ok'], uni_pkg)
        self.assertIn('-val = 42', uni_pkg['blocks'][0][1])

        # 2) R12-B1: matrix_derived cost entries resolve config multipliers in self-host readiness select_seats.
        cfg_dir = self.root / '.git' / 'synodx'
        cfg_dir.mkdir(parents=True, exist_ok=True)
        proj_cfg = cfg_dir / 'project-config.json'
        glob_cfg = self.root / 'glob-r12.json'
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root, {
            'schema': 'project-coop-config/1', 'project_id': 'r12',
            'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1,
            'model_credit_multipliers': {'m1': 0.5, 'm2': 0.5, 'm3': 0.5},
        }, config_path=proj_cfg, project_id='r12')
        fake_e = [
            {'pool': f'p{i}', 'model_id': f'm{i}', 'modes': ['ask'], 'declared_readonly': True,
             'argv_template': [sys.executable, '-c', 'pass'], 'stdin_mode': 'none',
             'capability_boundary': {'tool_access': 'readonly_repo'}}
            for i in (1, 2, 3)
        ]
        save_synced_project_matrix(
            self.root, project_id='r12', config_digest='d' * 64,
            pools={f'p{i}': {'pool': f'p{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f'p{i}:m{i}': {'pool': f'p{i}', 'model_id': f'm{i}', 'quota_exhausted': False,
                                   'credit_multiplier': 2.5, 'cost_source': 'config_model'} for i in (1, 2, 3)},
            now_ts=1900,
        )
        for i, e in ((1, fake_e[0]), (2, fake_e[1]), (3, fake_e[2])):
            fp = compute_executor_fingerprint(e, mode='ask')
            record_evidence(self.root, pool=f'p{i}', model=f'm{i}', evidence_tier='verified_readonly_invocation',
                            now_ts=1900, ttl_seconds=7200, executor_fingerprint=fp,
                            verified_tool_access='readonly_repo', sync_global=False)
        fake_m = [{'pool': f'p{i}', 'model_id': f'm{i}', 'origin_family': f'fam-{i}', 'capability_tier': 'tier_s1', 'tier_taxonomy_version': 2} for i in (1, 2, 3)]
        with mock.patch('synodx.interfaces.cli.cli_self_host_status.run_control_center_scan', return_value={'models': fake_m}), \
             mock.patch('synodx.interfaces.cli.cli_self_host_status.load_turn_executors', return_value=fake_e):
            st_ok = build_live_self_host_status(self.root, sync=False, now_ts=2000, global_config_path=glob_cfg, project_config_path=proj_cfg, use_global_fallbacks=False)
        self.assertTrue(st_ok['self_host_readiness']['cross_family_audit_ready'])

        # 3) R12-B3: Single-seat --working-tree post-drift gate rejects mutated write_set even in packaged_repo mode.
        (self.root / 'tracked.py').write_text('a = 1\n', encoding='utf-8')
        wt_a = compute_working_tree_anchor(self.root, ['tracked.py'])
        (self.root / 'tracked.py').write_text('a = 2\n', encoding='utf-8')
        drift_res = _audit_working_tree_post_drift_gate(
            SimpleNamespace(task_file=Path('t.md'), now_ts=2000, no_record_usage=True),
            self.root,
            {'role': 'REVIEW-1', 'pool': 'p1', 'model': 'm1', 'working_tree': True, 'working_tree_anchor': wt_a},
            {'family': 'fam-1', 'token_usage': {}, 'cost_estimate': {}, 'digest': 'e' * 64,
             'now_ts': 2000, 'credit_multiplier': 0.5},
            'f' * 64, {'ok': True, 'exit_code': 0}, profile=fake_e[0], exit_code=0, duration_ms=10,
            timed_out=False, credit_source='config', prompt_info=None, materials=None, invoked_at=1999,
            evidence_policy={}, dispatch_policy={}, policy_meta={}, ttl_seconds=3600, ttl_source='default',
        )
        self.assertIsNotNone(drift_res)
        self.assertEqual(drift_res[0]['status'], 'working_tree_drifted')
        self.assertEqual(drift_res[1], 2)

    def test_drift_blocks_failover_rollback_mode_cas_and_working_tree_requires_seat(self) -> None:
        import contextlib
        import io
        import os
        import synodx.interfaces.cli.dispatch_cmd_entrypoint as dce
        from synodx.interfaces.cli import audit_wave_failover as awf
        from synodx.interfaces.cli import dispatch_cmd_advisory_bridge as dab
        from synodx.orchestration.dispatch.ephemeral_worktree import _restore_host_backups

        out_402 = {'ok': False, 'exit_code': 1, 'error_code': 'exit_1', 'stderr': 'HTTP 402 Payment Required', 'qualified_stop_proven': True}
        self.assertFalse(dab._audit_can_failover({'status': 'working_tree_drifted'}, 2, out_402, 'auto', {'audit_auto_failover_enabled': True}))
        self.assertFalse(awf._is_transient_failover_outcome({'status': 'working_tree_drifted', 'payload': {'status': 'working_tree_drifted', 'execution': out_402}}))

        rb_file = self.root / 'rb.py'
        rb_file.write_bytes(b'new = 1\n')
        os.chmod(rb_file, 0o444)
        try:
            _restore_host_backups(self.root, {'rb.py': ((b'old = 0\n', 0o666), (b'new = 1\n', 0o666))})
            self.assertEqual(rb_file.read_bytes(), b'new = 1\n')
        finally:
            os.chmod(rb_file, 0o666)

        task_wt = self.root / 'wt-no-seat.md'
        task_wt.write_text('# Brief\n', encoding='utf-8')
        rec_wt = self.root / 'wt-no-seat-receipt.json'
        bad_wt_args = SimpleNamespace(
            project_root=self.root, task_file=task_wt, receipt=rec_wt,
            working_tree=True, working_tree_audit=False, plan_draft=False,
            audit_exec_seat=None, advisory_bridge_raw=None,
            expected_exec_profile=None, expected_exec_role=None,
            require_readonly_repo=True,
        )
        work_calls: list[int] = []
        with contextlib.redirect_stdout(io.StringIO()), \
             mock.patch.object(dce, '_dispatch', side_effect=lambda _a: work_calls.append(1) or ({}, 0)):
            rc = dce.execute_dispatch_subcommand(bad_wt_args)
        self.assertEqual(rc, 2)
        self.assertEqual(work_calls, [])
        self.assertEqual(json.loads(rec_wt.read_text(encoding='utf-8'))['code'], 'invalid_audit_seat_role')

        # R15-B1: --working-tree + --plan-draft without seat must ALSO reject fail-closed before _run_plan_draft_command!
        plan_wt_args = SimpleNamespace(
            project_root=self.root, task_file=task_wt, receipt=rec_wt,
            working_tree=True, working_tree_audit=False, plan_draft=True,
            ephemeral_worktree=False, audit_exec_seat=None, advisory_bridge_raw=None,
            expected_exec_profile=None, expected_exec_role=None,
        )
        draft_calls: list[int] = []
        with contextlib.redirect_stdout(io.StringIO()), \
             mock.patch.object(dce, '_run_plan_draft_command', side_effect=lambda _a: draft_calls.append(1) or ({}, 0)):
            rc2 = dce.execute_dispatch_subcommand(plan_wt_args)
        self.assertEqual(rc2, 2)
        self.assertEqual(draft_calls, [])
        self.assertEqual(json.loads(rec_wt.read_text(encoding='utf-8'))['code'], 'conflicting_working_tree_audit_flags')

        # R16-P1.3: Windows failed os.replace restores read-only 0o444 host mode!
        from synodx.orchestration.dispatch.ephemeral_worktree import _atomic_cas_replace_bytes, _live_host_digest

        ro_target = self.root / 'ro_replace.py'
        ro_target.write_bytes(b'orig = 1\n')
        os.chmod(ro_target, 0o444)
        try:
            exp_tok = _live_host_digest(self.root, 'ro_replace.py')[2]
            with mock.patch('synodx.orchestration.dispatch.ephemeral_worktree.os.replace', side_effect=PermissionError('locked')):
                with self.assertRaises(PermissionError):
                    _atomic_cas_replace_bytes(self.root, 'ro_replace.py', exp_tok, b'new = 2\n', 0o666)
            self.assertEqual(_live_host_digest(self.root, 'ro_replace.py')[2], exp_tok)
        finally:
            os.chmod(ro_target, 0o666)

        # R17-R2.3: Read-only newly added file rolls back cleanly on Windows & surfaces rollback failure code when locked!
        from synodx.orchestration.dispatch.ephemeral_worktree import _commit_locked_write_set

        (self.root / 'second.py').write_bytes(b's = 1\n')
        os.chmod(self.root / 'second.py', 0o666)
        pre_dig = {'new_ro.py': None, 'second.py': _live_host_digest(self.root, 'second.py')[2]}
        staged = {'new_ro.py': (b'ro = 1\n', 0o444), 'second.py': (b's = 2\n', 0o666)}
        orig_cas = _atomic_cas_replace_bytes

        def _cas_fail_second(hr, rel, exp, data, mode=None):
            if rel == 'second.py':
                return False
            return orig_cas(hr, rel, exp, data, mode)

        with mock.patch('synodx.orchestration.dispatch.ephemeral_worktree._atomic_cas_replace_bytes', side_effect=_cas_fail_second):
            res_rb = _commit_locked_write_set(self.root, ('new_ro.py', 'second.py'), ['new_ro.py', 'second.py'], [], staged, pre_dig)
        self.assertEqual(res_rb['code'], 'ephemeral_worktree_host_conflict')
        self.assertFalse((self.root / 'new_ro.py').exists())

        with mock.patch('synodx.orchestration.dispatch.ephemeral_worktree._atomic_cas_replace_bytes', side_effect=_cas_fail_second), \
             mock.patch('synodx.orchestration.dispatch.ephemeral_worktree._unlink_host_file_preserving_mode_on_error', side_effect=PermissionError('locked')):
            res_rbf = _commit_locked_write_set(self.root, ('new_ro.py', 'second.py'), ['new_ro.py', 'second.py'], [], staged, pre_dig)
        self.assertEqual(res_rbf['code'], 'ephemeral_worktree_rollback_failed')
        os.chmod(self.root / 'new_ro.py', 0o666)
        (self.root / 'new_ro.py').unlink()

    def test_chmod_failure_aborts_cas_replace_without_dropping_permissions(self) -> None:
        from synodx.orchestration.dispatch.ephemeral_worktree import _atomic_cas_replace_bytes, _live_host_digest

        target = self.root / 'exec_script.sh'
        target.write_bytes(b'#!/bin/sh\necho 1\n')
        exp = _live_host_digest(self.root, 'exec_script.sh')[2]
        with mock.patch('synodx.orchestration.dispatch.ephemeral_worktree.os.chmod', side_effect=PermissionError('chmod_denied')):
            with self.assertRaises(PermissionError):
                _atomic_cas_replace_bytes(self.root, 'exec_script.sh', exp, b'#!/bin/sh\necho 2\n', 0o755)
        self.assertEqual(target.read_bytes(), b'#!/bin/sh\necho 1\n')

        # R19-R1: Single-seat --working-tree rejects stale explicit --code-anchor fail-closed!
        from synodx.interfaces.cli.dispatch_cmd_dispatch_loop_ext import _audit_request_fields

        (self.root / 'tracked.py').write_text('x = 321\n', encoding='utf-8')
        stale_args = SimpleNamespace(
            project_root=self.root, audit_exec_seat='REVIEW-1', audit_seat_pool=None,
            audit_seat_model=None, working_tree=True, write_set=['tracked.py'],
            task_file=None, wp_id='WP-STALE', slice_id='SLICE-S',
            raw_output=None, wp_audit_receipt=None, code_anchor='0' * 40,
        )
        with self.assertRaisesRegex(ValueError, 'audit_code_anchor_mismatch'):
            _audit_request_fields(stale_args)

        # R19-R2.3: OSError on second file write + rollback failure returns ephemeral_worktree_rollback_failed with details!
        from synodx.orchestration.dispatch.ephemeral_worktree import _commit_locked_write_set

        pre = {'ok_a.py': None, 'err_b.py': None}
        stg = {'ok_a.py': (b'a = 1\n', 0o666), 'err_b.py': (b'b = 2\n', 0o666)}
        orig_cas = _atomic_cas_replace_bytes

        def _fail_b_oserr(hr, rel, ex, d, m=None):
            if rel == 'err_b.py':
                raise OSError('disk_full')
            return orig_cas(hr, rel, ex, d, m)

        with mock.patch('synodx.orchestration.dispatch.ephemeral_worktree._atomic_cas_replace_bytes', side_effect=_fail_b_oserr), \
             mock.patch('synodx.orchestration.dispatch.ephemeral_worktree._unlink_host_file_preserving_mode_on_error', side_effect=PermissionError('locked')):
            rb_exc_res = _commit_locked_write_set(self.root, ('ok_a.py', 'err_b.py'), ['ok_a.py', 'err_b.py'], [], stg, pre)
        self.assertEqual(rb_exc_res['code'], 'ephemeral_worktree_rollback_failed')
        self.assertEqual(rb_exc_res['rollback_failed_paths'], ['ok_a.py'])
        self.assertIn('disk_full', rb_exc_res['write_error'])
        (self.root / 'ok_a.py').unlink()

    def test_ephemeral_worktree_supports_declared_writeset_under_venv_dir_name(self) -> None:
        lib_venv = self.root / 'Lib' / 'venv'
        lib_venv.mkdir(parents=True, exist_ok=True)
        target = lib_venv / '__init__.py'
        target.write_text('v = 1\n', encoding='utf-8')

        with open_ephemeral_worktree(self.root, ('Lib/venv/__init__.py',)) as sb:
            sb_file = sb['sandbox_root'] / 'Lib' / 'venv' / '__init__.py'
            self.assertEqual(sb_file.read_text(encoding='utf-8'), 'v = 1\n')
            sb_file.write_text('v = 2\n', encoding='utf-8')
            res = sb['harvest']()
        self.assertTrue(res['ok'])
        self.assertEqual(res['applied_paths'], ['Lib/venv/__init__.py'])
        self.assertEqual(target.read_text(encoding='utf-8'), 'v = 2\n')

        with open_ephemeral_worktree(self.root, ('Lib/venv/__init__.py',)) as sb2:
            (sb2['sandbox_root'] / 'Lib' / 'venv' / 'sneaky.py').write_text('bad = 1\n', encoding='utf-8')
            res2 = sb2['harvest']()
        self.assertFalse(res2['ok'])
        self.assertEqual(res2['code'], 'ephemeral_worktree_writeset_violation')
        self.assertEqual(res2['outside_paths'], ['Lib/venv/sneaky.py'])
        self.assertFalse((lib_venv / 'sneaky.py').exists())

        # R22-B3: summarize_working_tree_seat_result rejects forged WP verdict when raw text says CHANGES_REQUESTED!
        from synodx.orchestration.dispatch.working_tree_audit import summarize_working_tree_seat_result

        raw_p = self.root / 'r22-raw.md'
        wp_p = self.root / 'r22-wp.json'
        raw_bytes = b'VERDICT: CHANGES_REQUESTED\nblocker\n'
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        raw_p.write_bytes(raw_bytes)
        wp_p.write_text(json.dumps({
            'schema': 'wp-audit-receipt/1', 'wp_id': 'WP-R22', 'code_anchor_commit': 'a' * 40,
            'dispatch_id': 'dsp-r22', 'verdict': 'PASS', 'raw_receipt_sha256': raw_sha,
            'seat': {'role': 'REVIEW-1', 'pool': 'p1', 'model_id': 'm1', 'family': 'openai'},
        }), encoding='utf-8')
        disp_rec = {
            'status': 'dispatched', 'dispatch_id': 'dsp-r22',
            'output': {'sha256': raw_sha, 'bytes': len(raw_bytes)},
            'execution': {'duration_ms': 10, 'executed_seat': {
                'role': 'REVIEW-1', 'pool': 'p1', 'model_id': 'm1', 'family': 'openai', 'profile_id': 'p1:m1'}},
        }
        sum_forged = summarize_working_tree_seat_result('REVIEW-1', 0, disp_rec, raw_p, wp_p, wp_id='WP-R22', code_anchor='a' * 40)
        self.assertFalse(sum_forged['ok'])
        self.assertEqual(sum_forged['error_code'], 'wp_receipt_binding_mismatch')

    def test_writeset_output_collision_and_unnumbered_roles(self) -> None:
        from synodx.orchestration.dispatch.working_tree_audit import summarize_working_tree_seat_result
        from synodx.interfaces.cli.cli import main as cli_main
        import io
        from contextlib import redirect_stdout

        readme_p = self.root / 'README.md'
        readme_p.write_text('# Precious Uncommitted Content\n', encoding='utf-8')
        brief_p = self.root / 'b1-brief.md'
        brief_p.write_text('Audit README.md\n', encoding='utf-8')
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_col = cli_main([
                'dispatch', '--project-root', str(self.root), '--working-tree-audit',
                '--task-file', str(brief_p), '--author-family', 'gemini',
                '--write-set', 'README.md', '--receipt', str(readme_p),
            ])
        self.assertEqual(rc_col, 2)
        self.assertIn('working_tree_output_collides_with_writeset', buf.getvalue())
        self.assertEqual(readme_p.read_text(encoding='utf-8'), '# Precious Uncommitted Content\n')

        # R25-3: --working-tree (missing --audit-exec-seat) + --write-set README.md --receipt README.md ALSO refuses receipt overwrite!
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc_col2 = cli_main([
                'dispatch', '--project-root', str(self.root), '--working-tree',
                '--task-file', str(brief_p), '--write-set', 'README.md', '--receipt', str(readme_p),
            ])
        self.assertEqual(rc_col2, 2)
        self.assertEqual(readme_p.read_text(encoding='utf-8'), '# Precious Uncommitted Content\n')

        # R26-3: --ephemeral-worktree --write-set README.md --output README.md rejects collision before dispatch without overwriting!
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc_col3 = cli_main([
                'dispatch', '--project-root', str(self.root), '--ephemeral-worktree',
                '--task-file', str(brief_p), '--write-set', 'README.md', '--output', str(readme_p),
            ])
        self.assertEqual(rc_col3, 2)
        self.assertIn('working_tree_output_collides_with_writeset', buf3.getvalue())
        self.assertEqual(readme_p.read_text(encoding='utf-8'), '# Precious Uncommitted Content\n')

        # R27-2 & R27-3: malformed --write-set "README.md, AGENTS.md" --receipt README.md never overwrites; unnumbered REVIEW/SUP pass verification!
        buf4 = io.StringIO()
        with redirect_stdout(buf4):
            rc_col4 = cli_main([
                'dispatch', '--project-root', str(self.root), '--working-tree-audit',
                '--task-file', str(brief_p), '--author-family', 'gemini',
                '--write-set', 'README.md, AGENTS.md', '--receipt', str(readme_p),
            ])
        self.assertEqual(rc_col4, 2)
        self.assertEqual(readme_p.read_text(encoding='utf-8'), '# Precious Uncommitted Content\n')

        for u_role, u_verd in (('REVIEW', 'PASS'), ('SUP', 'SUPPORT')):
            ur_p = self.root / f'{u_role}-raw.md'
            uw_p = self.root / f'{u_role}-wp.json'
            ub = f'VERDICT: {u_verd}\nok\n'.encode('utf-8')
            us = hashlib.sha256(ub).hexdigest()
            ur_p.write_bytes(ub)
            uw_p.write_text(json.dumps({
                'schema': 'wp-audit-receipt/1', 'tier_taxonomy_version': 2,
                'wp_id': 'WP-R27', 'code_anchor_commit': 'b' * 40,
                'dispatch_id': f'd-{u_role}', 'verdict': u_verd, 'raw_receipt_sha256': us,
                'seat': {'role': u_role, 'pool': 'p1', 'model_id': 'm1', 'family': 'openai', 'tier': 'tier_s1'},
            }), encoding='utf-8')
            ud = {'status': 'dispatched', 'dispatch_id': f'd-{u_role}', 'output': {'sha256': us, 'bytes': len(ub)},
                  'execution': {'duration_ms': 10, 'executed_seat': {'role': u_role, 'pool': 'p1', 'model_id': 'm1', 'family': 'openai', 'profile_id': 'p1:m1'}}}
            self.assertTrue(summarize_working_tree_seat_result(u_role, 0, ud, ur_p, uw_p, wp_id='WP-R27', code_anchor='b' * 40)['ok'])

    def test_mcp_comma_writeset_pool_readiness_and_tracked_lib_venv(self) -> None:
        from synodx.interfaces.remote.mcp_orchestration_tools import _build_review_namespace
        from synodx.interfaces.cli.cli_dispatch_parser import _parse_cli_write_set

        brief_p = self.root / 'b2-brief.md'
        brief_p.write_text('Audit\n', encoding='utf-8')

        comma_dir = self.root / 'docs'
        comma_dir.mkdir(exist_ok=True)
        comma_f = comma_dir / 'notes,2026.md'
        comma_f.write_text('# Notes\n', encoding='utf-8')
        mcp_ns = _build_review_namespace(self.root, None, None, brief_p, {
            'write_set': ['docs/notes,2026.md'], 'author_family': 'gemini',
        })
        self.assertEqual(_parse_cli_write_set(mcp_ns), ['docs/notes,2026.md'])
        self.assertEqual(compute_working_tree_anchor(self.root, _parse_cli_write_set(mcp_ns))['files'][0]['status'], 'present')

        # R29-3: _verified_pool_candidates rejects available=False, origin_family='unknown', or missing tier for ready_for_work!
        from synodx.interfaces.cli.cli_self_host_status import _verified_pool_candidates

        w_exec = [{'pool': 'p1', 'modes': ['work'], 'declared_readonly': False,
                   'approval_mode': 'auto', 'argv_template': ['python', '-c', 'pass']}]
        ev = {('p1', 'm1', 'verified_isolated_write'): {'status': 'valid'}}
        q_ok = {('p1', 'm1'): {'quota_exhausted': False, 'credit_multiplier': 0.0}}
        base_m = {'pool': 'p1', 'model_id': 'm1', 'available': True, 'origin_family': 'openai', 'capability_tier': 'tier_e2'}
        self.assertEqual(_verified_pool_candidates('p1', [base_m], w_exec, ev, set(), {}, (), q_ok, None, None)[0], ['m1'])
        for bad_patch in ({'available': False}, {'origin_family': 'unknown'}, {'capability_tier': None}):
            bad_m = {**base_m, **bad_patch}
            self.assertEqual(_verified_pool_candidates('p1', [bad_m], w_exec, ev, set(), {}, (), q_ok, None, None)[0], [])

        # R30-3: tracked Lib/venv/__init__.py outside write_set=("Lib/other.py",) is overlaid when dirty and caught if mutated!
        from synodx.orchestration.dispatch.ephemeral_worktree import _is_ignored_rel

        self.assertFalse(_is_ignored_rel('Lib/venv/__init__.py', ('Lib/other.py',)))
        lib_v = self.root / 'Lib' / 'venv'
        lib_v.mkdir(parents=True, exist_ok=True)
        (lib_v / '__init__.py').write_text('tracked_v = 1\n', encoding='utf-8')
        (self.root / 'Lib' / 'other.py').write_text('o = 1\n', encoding='utf-8')
        _git(self.root, 'add', 'Lib/venv/__init__.py', 'Lib/other.py')
        _git(self.root, 'commit', '-q', '-m', 'add lib venv')
        (lib_v / '__init__.py').write_text('tracked_v = 2\n', encoding='utf-8')
        with open_ephemeral_worktree(self.root, ('Lib/other.py',)) as sb_tv:
            sb_tv_file = sb_tv['sandbox_root'] / 'Lib' / 'venv' / '__init__.py'
            self.assertEqual(sb_tv_file.read_text(encoding='utf-8'), 'tracked_v = 2\n')
            sb_tv_file.write_text('sneaky_mutation = 3\n', encoding='utf-8')
            res_tv = sb_tv['harvest']()
        self.assertFalse(res_tv['ok'])
        self.assertEqual(res_tv['code'], 'ephemeral_worktree_writeset_violation')

    def test_working_tree_audit_quorum_rejects_mismatched_explicit_code_anchor(self) -> None:
        import io
        from contextlib import redirect_stdout
        from synodx.interfaces.cli.cli import main as cli_main
        from synodx.interfaces.cli.dispatch_working_tree_runner import run_working_tree_audit_quorum
        from synodx.orchestration.dispatch.working_tree_audit import build_working_tree_seat_args

        (self.root / 'tracked.py').write_text('x = 777\n', encoding='utf-8')
        brief_p = self.root / 'r31-anchor-brief.md'
        brief_p.write_text('Audit tracked.py\n', encoding='utf-8')
        actual_anchor = compute_working_tree_anchor(self.root, ['tracked.py'])
        wrong_anchor = ('1' * 40) if actual_anchor['code_anchor'] != ('1' * 40) else ('2' * 40)

        called = []
        bad_args = SimpleNamespace(
            project_root=self.root, task_file=brief_p, author_family=['google-gemini'],
            write_set=['tracked.py'], _structured_write_set=True, code_anchor=wrong_anchor,
            working_tree_audit=True, working_tree=True, plan_draft=False,
            audit_exec_seat=None, advisory_bridge_raw=None, ephemeral_worktree=False,
        )
        with self.assertRaisesRegex(ValueError, 'audit_code_anchor_mismatch'):
            run_working_tree_audit_quorum(bad_args, lambda sa: called.append(sa) or ({}, 0))
        self.assertEqual(called, [])

        with self.assertRaisesRegex(ValueError, 'audit_code_anchor_mismatch'):
            build_working_tree_seat_args(
                bad_args, self.root, 'WP-R31', 'SLICE-R31', 'run-1',
                actual_anchor, ['tracked.py'], 'REVIEW-1', 'Audit', [], [],
            )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main([
                'dispatch', '--project-root', str(self.root), '--working-tree-audit',
                '--task-file', str(brief_p), '--author-family', 'google-gemini',
                '--write-set', 'tracked.py', '--code-anchor', wrong_anchor,
            ])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(buf.getvalue())['code'], 'audit_code_anchor_mismatch')

        # R33-4: MCP coop_verify_changed with explicit test_modules never bypasses core_gate_changed full-regression fallback!
        from synodx.interfaces.remote.mcp_orchestration_tools import tool_verify_changed

        (self.root / 'pyproject.toml').write_text('[project]\nname = "synodx"\nversion = "0.0.0"\ndependencies = []\n', encoding='utf-8')
        seen_verify = []
        with mock.patch('synodx.interfaces.governance.verification.run_changed_verification',
                        side_effect=lambda *a, **kw: (seen_verify.append(kw), (True, {'mode': 'full_fallback'}))[-1]):
            res_vc = tool_verify_changed(self.root, None, None, {'test_modules': ['tests.test_mcp_stdio_server']})
        self.assertTrue(res_vc['ok'])
        self.assertEqual(res_vc['mode'], 'full_fallback')
        self.assertIsNone(seen_verify[0]['explicit_modules'])

    def test_ephemeral_worktree_subdirectory_project_root_overlay_and_harvest(self) -> None:
        from synodx.orchestration.dispatch.ephemeral_worktree import _dirty_host_paths

        sub_proj = self.root / 'packages' / 'subproj'
        sub_proj.mkdir(parents=True, exist_ok=True)
        (sub_proj / 'cli_cmd.py').write_text('v = 1\n', encoding='utf-8')
        (sub_proj / 'keep_dirty.py').write_text('k = "base"\n', encoding='utf-8')
        _git(self.root, 'add', 'packages/subproj/cli_cmd.py', 'packages/subproj/keep_dirty.py')
        _git(self.root, 'commit', '-q', '-m', 'add subproject')
        (sub_proj / 'cli_cmd.py').write_text('v = 2\n', encoding='utf-8')
        (sub_proj / 'keep_dirty.py').write_text('k = "dirty_sub"\n', encoding='utf-8')

        dirty_rel = _dirty_host_paths(sub_proj, ('cli_cmd.py',))
        self.assertIn('cli_cmd.py', dirty_rel)
        self.assertIn('keep_dirty.py', dirty_rel)
        self.assertTrue(all((sub_proj / p).is_file() for p in dirty_rel), dirty_rel)

        with open_ephemeral_worktree(sub_proj, ('cli_cmd.py',)) as sb:
            self.assertEqual((sb['sandbox_root'] / 'cli_cmd.py').read_text(encoding='utf-8'), 'v = 2\n')
            self.assertEqual((sb['sandbox_root'] / 'keep_dirty.py').read_text(encoding='utf-8'), 'k = "dirty_sub"\n')
            (sb['sandbox_root'] / 'cli_cmd.py').write_text('v = 3\n', encoding='utf-8')
            res_ok = sb['harvest']()
        self.assertTrue(res_ok['ok'], res_ok)
        self.assertEqual(res_ok['applied_paths'], ['cli_cmd.py'])
        self.assertEqual((sub_proj / 'cli_cmd.py').read_text(encoding='utf-8'), 'v = 3\n')
        self.assertEqual((sub_proj / 'keep_dirty.py').read_text(encoding='utf-8'), 'k = "dirty_sub"\n')

        with open_ephemeral_worktree(sub_proj, ('cli_cmd.py',)) as sb_esc:
            (sb_esc['sandbox_root'].parent.parent / 'tracked.py').write_text('escaped = 1\n', encoding='utf-8')
            res_esc = sb_esc['harvest']()
        self.assertFalse(res_esc['ok'])
        self.assertEqual(res_esc['code'], 'ephemeral_worktree_writeset_violation')

        # R35-3: _verified_pool_candidates honors role_min_tiers (e.g. REVIEW-1 -> tier_s2) matching select_seats!
        from synodx.interfaces.cli.cli_self_host_status import _verified_pool_candidates

        ro_exec = [{'pool': 'p-s2', 'modes': ['ask'], 'declared_readonly': True,
                    'argv_template': ['python', '-c', 'pass']}]
        ro_ev = {('p-s2', 'm-s2', 'verified_readonly_invocation'): {'status': 'valid'}}
        ro_q = {('p-s2', 'm-s2'): {'quota_exhausted': False, 'credit_multiplier': 0.2}}
        s2_m = {'pool': 'p-s2', 'model_id': 'm-s2', 'available': True, 'origin_family': 'openai',
                'capability_tier': 'tier_s2', 'tier_taxonomy_version': 2}
        _, v_aud, v_fams = _verified_pool_candidates(
            'p-s2', [s2_m], ro_exec, ro_ev, set(),
            {'role_min_tiers': {'REVIEW-1': 'tier_s2'}}, ('REVIEW-1', 'SUP-1'),
            ro_q, None, None,
        )
        self.assertEqual(v_aud, ['m-s2'])
        self.assertEqual(v_fams, ['openai'])


if __name__ == '__main__':
    unittest.main()
