"""Self-hosted regression test for multi-literal stderr echo exemption and 402 half-open rediscovery."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synodx.interfaces.cli import audit_wave_failover as awf
from synodx.interfaces.cli import dispatch_cmd_receipt_quota as drq
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    capture_git_workspace_snapshot, compute_executor_fingerprint, snapshots_content_differ,
)
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.dispatch.working_tree_audit import compute_working_tree_anchor
from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
from synodx.runtime.evidence.capability_evidence_ledger import mark_stale, read_valid_evidence, record_evidence
from synodx.runtime.evidence.capability_evidence_policy import (
    resolve_evidence_policy, with_dispatch_evidence_defaults,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    load_project_known_quota, mark_project_model_quota, save_synced_project_matrix,
)

_WRITE = 'verified_isolated_write'
_READ = 'verified_readonly_invocation'


class ArrearsRediscoveryDogfoodTests(unittest.TestCase):
    def test_multi_literal_echo_exemption_and_402_exit_to_half_open_rediscovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch(
            'synodx.runtime.evidence.evidence_invalidation.mark_stale',
            side_effect=lambda *a, **kw: mark_stale(*a, sync_global=False, **kw),
        ):
            root = Path(tmp)
            execs = [{'pool': 'sh-p', 'model_id': 'm1', 'modes': ['work'],
                      'approval_mode': 'auto_approve', 'argv_template': [sys.executable, '-c', 'print("ok")'],
                      'stdin_mode': 'prompt'}]
            fp = compute_executor_fingerprint(execs[0], mode='work')
            save_synced_project_matrix(
                root, project_id='dogfood-proj', config_digest='6' * 64,
                pools={'sh-p': {'pool': 'sh-p', 'enabled': True}},
                models={'sh-p:m1': {'pool': 'sh-p', 'model_id': 'm1', 'quota_exhausted': False}},
                now_ts=900,
            )
            for tier in (_WRITE, _READ):
                record_evidence(root, pool='sh-p', model='m1', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, executor_fingerprint=fp, sync_global=False)
            pol, _ = with_dispatch_evidence_defaults(
                resolve_evidence_policy({'capability_evidence_policy': {'quota_half_open_cooldown_sec': 600}})
            )
            empty_p = root / 'empty.txt'
            empty_p.write_text('', encoding='utf-8')

            # 1) Unnumbered multi-literal tuple & date-named source echo do NOT trigger hard lock-out.
            echo_err = (
                "    'unauthorized', 'unauthenticated', 'not logged in', 'login required',\n"
                "_BAD_WORD_TOKS = frozenset({'error', 'unauthorized', 'unauthenticated'})\n"
                "_HTTP_STATUS_LABELS = {'401': 'unauthorized|forbidden', '402': 'payment_required'}\n"
                "2026-12-28 logs.py:17: payment_required\n"
                "C:\\billing examples.jsonl:42: {\"error_code\":402}\n"
                "/error log.txt:12: HTTP 402\n"
            )
            out_to = _outcome('timeout', -1, '', echo_err, 300, True, True, 'wall', 'wall_only', False, 10.0, {'output_mode': 'output_file'}, empty_p)
            self.assertIsNone(_invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_to, root, now_ts=950, invalidation_tier=_READ))
            self.assertIn(('sh-p', 'm1', _READ), read_valid_evidence(root, now_ts=951))

            # 2) Prefixed ISO-8601 HTTP 402 log seals matrix & dual-tier, stays 0-probe in cooldown, then half-open unseals.
            out_402 = _outcome(None, 1, '', 'ERROR 2026-12-28T12:34:56Z HTTP 402 Payment Required\n', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, empty_p)
            inv_402 = _invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_402, root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertEqual(inv_402['reason'], 'failure:402')
            self.assertEqual(read_valid_evidence(root, now_ts=1001), {})
            self.assertIs(load_project_known_quota(root)[('sh-p', 'm1')]['quota_exhausted'], True)

            models = [{'pool': 'sh-p', 'model_id': 'm1', 'runtime': 'sh-p', 'origin_family': 'openai-gpt',
                       'capability_tier': 'tier_e2', 'tier_taxonomy_version': 2, 'available': True, 'model_source': 'official'}]
            sel_pol = {'cost_balance_mode': 'free_first_weighted'}
            mults = {'sh-p:m1': 0.0}
            probed: list[dict] = []
            q_cool, _ = drq._resolve_quota(SimpleNamespace(quota_evidence=None), root)
            sel_cool = select_seats(
                root, models=models, selection_policy=sel_pol, executors=execs, exec_roles=('EXEC-E2',), audit_roles=(),
                now_ts=1200, evidence_policy=pol, quota_evidence=q_cool, model_credit_multipliers=mults,
                ondemand_probe=True, pool_coverage_probe=True, probe_budget=2,
                prober=lambda reqs, **_k: probed.extend(reqs) or [],
            )
            self.assertFalse(sel_cool['ok'])
            self.assertEqual(probed, [])

            def _recover(reqs, **_k):
                probed.extend(reqs)
                record_evidence(root, pool='sh-p', model='m1', evidence_tier=_WRITE, now_ts=1700,
                                ttl_seconds=7200, executor_fingerprint=fp, sync_global=False)
                return [{'pool': 'sh-p', 'model': 'm1', 'evidence_tier': _WRITE, 'ok': True, 'failure_reason': None}]

            q_rec, _ = drq._resolve_quota(SimpleNamespace(quota_evidence=None), root)
            sel_rec = select_seats(
                root, models=models, selection_policy=sel_pol, executors=execs, exec_roles=('EXEC-E2',), audit_roles=(),
                now_ts=1700, evidence_policy=pol, quota_evidence=q_rec, model_credit_multipliers=mults,
                ondemand_probe=True, pool_coverage_probe=True, probe_budget=2, prober=_recover,
            )
            self.assertTrue(sel_rec['ok'], sel_rec)
            self.assertEqual(len(probed), 1)
            self.assertIs(load_project_known_quota(root)[('sh-p', 'm1')]['quota_exhausted'], False)

    def test_generic_terminal_summary_preserves_prior_402_and_429(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch(
            'synodx.runtime.evidence.evidence_invalidation.mark_stale',
            side_effect=lambda *a, **kw: mark_stale(*a, sync_global=False, **kw),
        ):
            root = Path(tmp)
            empty_p = root / 'empty.txt'
            empty_p.write_text('', encoding='utf-8')
            pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
            save_synced_project_matrix(
                root, project_id='dogfood-proj', config_digest='7' * 64,
                pools={'sh-p': {'pool': 'sh-p', 'enabled': True}},
                models={'sh-p:m1': {'pool': 'sh-p', 'model_id': 'm1', 'quota_exhausted': False}},
                now_ts=900,
            )
            for rc in (0, 1):
                s_402 = '{"type":"error","error":{"code":402}}\n{"type":"result","is_error":true,"error_code":"api_error","result":"Request failed"}\n'
                for mode in ('stream_json', 'json_response', 'jsonl_last_text', 'stdout'):
                    for tier in (_WRITE, _READ):
                        record_evidence(root, pool='sh-p', model='m1', evidence_tier=tier,
                                        now_ts=900, ttl_seconds=7200, executor_fingerprint='fp1', sync_global=False)
                    out_402 = _outcome(None, rc, s_402, '', 40, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, empty_p)
                    inv = _invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_402, root, now_ts=1000, invalidation_tier=_READ)
                    self.assertEqual(inv['reason'], 'failure:402', (rc, mode))
                    self.assertEqual(read_valid_evidence(root, now_ts=1001), {})
                    self.assertIs(load_project_known_quota(root)[('sh-p', 'm1')]['quota_exhausted'], True)
                    self.assertTrue(awf._is_transient_failover_outcome({'payload': {'status': 'failed', 'execution': out_402, 'evidence_invalidation': inv}}))

            # Assistant frame with explicit error="payment_required" vs retryable per-minute 429
            asst_err = '{"type":"assistant","error":"payment_required","message":{"role":"assistant","content":[{"type":"text","text":"Billing error"}]}}\n'
            for mode in ('stdout', 'jsonl_last_text', 'stream_json', 'json_response'):
                for tier in (_WRITE, _READ):
                    record_evidence(root, pool='sh-p', model='m1', evidence_tier=tier,
                                    now_ts=1050, ttl_seconds=7200, executor_fingerprint='fp1', sync_global=False)
                out_a = _outcome(None, 0, asst_err, '', 40, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, empty_p)
                self.assertFalse(out_a['ok'], mode)
                inv_a = _invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_a, root, now_ts=1060, invalidation_tier=_READ)
                self.assertEqual(inv_a['reason'], 'failure:payment_required', mode)

            mark_project_model_quota(root, 'sh-p', 'm1', quota_exhausted=False, source='verified_evidence', now_ts=1100)
            record_evidence(root, pool='sh-p', model='m1', evidence_tier=_READ,
                            now_ts=1100, ttl_seconds=7200, executor_fingerprint='fp1', sync_global=False)
            s_429 = '{"type":"error","error":{"code":429}}\n{"type":"result","is_error":true,"error_code":"api_error","result":"Request failed"}\n'
            out_429 = _outcome(None, 1, s_429, '', 40, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, empty_p)
            self.assertIsNone(_invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_429, root, now_ts=1150, invalidation_tier=_READ))
            j_rpm = '{"type":"result","error":{"status":429,"code":"quota_exceeded","message":"Quota exceeded per minute. Retry after 20s"}}\n'
            out_jrpm = _outcome(None, 1, j_rpm, '', 40, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, empty_p)
            self.assertEqual(out_jrpm.get('fault_kind'), 'capacity_exhausted')
            self.assertIsNone(_invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_jrpm, root, now_ts=1155, invalidation_tier=_READ))
            rpm_429 = 'HTTP/1.1 429 Too Many Requests: quota_exceeded\nRetry-After: 30\n'
            out_rpm = _outcome(None, 1, '', rpm_429, 40, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, empty_p)
            self.assertIsNone(_invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_rpm, root, now_ts=1160, invalidation_tier=_READ))
            self.assertIn(('sh-p', 'm1', _READ), read_valid_evidence(root, now_ts=1161))
            self.assertIs(load_project_known_quota(root)[('sh-p', 'm1')]['quota_exhausted'], False)

            out_colon_402 = _outcome(None, 1, '', 'HTTP: 402\n', 40, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, empty_p)
            inv_c402 = _invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_colon_402, root, now_ts=1170, invalidation_tier=_READ)
            self.assertEqual(inv_c402['reason'], 'failure:402')
            self.assertIs(load_project_known_quota(root)[('sh-p', 'm1')]['quota_exhausted'], True)

            # Exit-0 cross-stream structured 402 in stderr (stream_json) and stdout (output_file)
            partial_p = root / 'partial.txt'
            partial_p.write_text('partial\n', encoding='utf-8')
            for mode, s_out, s_err, out_p in (
                ('stream_json', '{"type":"result","result":"partial"}\n', '{"error":{"code":402}}\n', empty_p),
                ('output_file', '{"error":{"code":402}}\n', '', partial_p),
            ):
                mark_project_model_quota(root, 'sh-p', 'm1', quota_exhausted=False, source='verified_evidence', now_ts=1180)
                for tier in (_WRITE, _READ):
                    record_evidence(root, pool='sh-p', model='m1', evidence_tier=tier,
                                    now_ts=1180, ttl_seconds=7200, executor_fingerprint='fp1', sync_global=False)
                out_xs = _outcome(None, 0, s_out, s_err, 40, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, out_p)
                self.assertFalse(out_xs['ok'], mode)
                inv_xs = _invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_xs, root, now_ts=1190, invalidation_tier=_READ)
                self.assertEqual(inv_xs['reason'], 'failure:402', mode)
                self.assertEqual(read_valid_evidence(root, now_ts=1191), {})
                self.assertIs(load_project_known_quota(root)[('sh-p', 'm1')]['quota_exhausted'], True)

    def test_working_tree_anchor_and_snapshot_detect_pure_permission_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cmd in (('init', '-q'), ('config', 'user.email', 't@e.com'), ('config', 'user.name', 'T')):
                subprocess.run(['git', '-C', str(root), *cmd], check=True, capture_output=True)
            script = root / 'run.py'
            clean_other = root / 'clean_tracked.py'
            script.write_text('print(1)\n', encoding='utf-8')
            clean_other.write_text('print(0)\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(root), 'add', '.'], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(root), 'commit', '-q', '-m', 'init'], check=True, capture_output=True)
            script.write_text('print(2)\n', encoding='utf-8')
            os.chmod(script, stat.S_IREAD | stat.S_IWRITE)
            os.chmod(clean_other, stat.S_IREAD | stat.S_IWRITE)
            try:
                a_before = compute_working_tree_anchor(root, ['run.py'])
                s_before = capture_git_workspace_snapshot(root)
                os.chmod(script, stat.S_IREAD)
                a_after = compute_working_tree_anchor(root, ['run.py'])
                s_after = capture_git_workspace_snapshot(root)
                if a_before['files'][0]['mode'] != a_after['files'][0]['mode']:
                    self.assertNotEqual(a_before['working_tree_sha256'], a_after['working_tree_sha256'])
                    self.assertTrue(snapshots_content_differ(s_before, s_after))
                os.chmod(script, stat.S_IREAD | stat.S_IWRITE)
                # B2: Clean tracked file outside write_set changing permissions alone triggers snapshot drift
                s_clean_b = capture_git_workspace_snapshot(root)
                os.chmod(clean_other, stat.S_IREAD)
                s_clean_a = capture_git_workspace_snapshot(root)
                if (os.lstat(clean_other).st_mode & 0o7777) != (stat.S_IREAD | stat.S_IWRITE):
                    self.assertTrue(snapshots_content_differ(s_clean_b, s_clean_a))
            finally:
                os.chmod(script, stat.S_IREAD | stat.S_IWRITE)
                os.chmod(clean_other, stat.S_IREAD | stat.S_IWRITE)

    def test_slice_a_and_b_final_edge_cases(self) -> None:
        from synodx.interfaces.cli.cli_dispatch_parser import _validate_execution_claim_args
        from synodx.interfaces.remote import mcp_orchestration_tools as mot
        with tempfile.TemporaryDirectory() as tmp, patch(
            'synodx.runtime.evidence.evidence_invalidation.mark_stale',
            side_effect=lambda *a, **kw: mark_stale(*a, sync_global=False, **kw),
        ):
            root = Path(tmp)
            empty_p = root / 'empty.txt'
            empty_p.write_text('', encoding='utf-8')
            pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
            save_synced_project_matrix(
                root, project_id='dogfood-proj', config_digest='8' * 64,
                pools={'sh-p': {'pool': 'sh-p', 'enabled': True}},
                models={'sh-p:m1': {'pool': 'sh-p', 'model_id': 'm1', 'quota_exhausted': False}},
                now_ts=900,
            )
            record_evidence(root, pool='sh-p', model='m1', evidence_tier=_READ,
                            now_ts=900, ttl_seconds=7200, executor_fingerprint='fp1', sync_global=False)
            # A1: Retry-After in stdout tail AND structured headers
            for mode in ('stream_json', 'json_response', 'jsonl_last_text', 'stdout'):
                out1 = _outcome(None, 1, '{"type":"error","status":429,"code":"quota_exceeded"}\nRetry-After: 30\n', '', 40, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, empty_p)
                self.assertEqual(out1.get('fault_kind'), 'capacity_exhausted', mode)
                self.assertIsNone(_invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out1, root, now_ts=920, invalidation_tier=_READ))
            out_hdr = _outcome(None, 1, '{"status":429,"error":{"code":"quota_exceeded"},"headers":{"Retry-After":"30"}}\n', '', 40, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, empty_p)
            self.assertEqual(out_hdr.get('fault_kind'), 'capacity_exhausted')
            # A3: Python dict entry & mixed-type tuple/list echoes exempt
            py_echo = "    'payment_required': 'Payment Required',\n    ('payment_required', 402),\n    ['HTTP 402', 402],\n"
            out_py = _outcome(None, 1, '', py_echo, 40, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, empty_p)
            self.assertEqual(_invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_py, root, now_ts=930, invalidation_tier=_READ)['reason'], 'failure:exit_1')
            # A2: Exit-0 plain-text HTTP 402 in secondary stderr across all 4 modes
            for mode in ('stream_json', 'json_response', 'jsonl_last_text', 'stdout'):
                mark_project_model_quota(root, 'sh-p', 'm1', quota_exhausted=False, source='verified_evidence', now_ts=940)
                record_evidence(root, pool='sh-p', model='m1', evidence_tier=_READ, now_ts=940, ttl_seconds=7200, executor_fingerprint='fp1', sync_global=False)
                out_p402 = _outcome(None, 0, '{"type":"result","result":"partial"}\n', 'HTTP 402 Payment Required\n', 40, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, empty_p)
                self.assertFalse(out_p402['ok'], mode)
                self.assertEqual(_invalidate_evidence(pol, {'pool': 'sh-p', 'model_id': 'm1'}, out_p402, root, now_ts=950, invalidation_tier=_READ)['reason'], 'failure:402', mode)
                self.assertIs(load_project_known_quota(root)[('sh-p', 'm1')]['quota_exhausted'], True)
            # B1 & B3: --working-tree flag conflicts/seat requirement & MCP explicit audit_purpose
            with self.assertRaises(ValueError):
                _validate_execution_claim_args(SimpleNamespace(working_tree=True, working_tree_audit=True, audit_exec_seat='REVIEW-1', advisory_bridge_raw=None, plan_draft=False, ephemeral_worktree=False))
            with self.assertRaises(ValueError):
                _validate_execution_claim_args(SimpleNamespace(working_tree=True, working_tree_audit=False, audit_exec_seat=None, advisory_bridge_raw='r.md', plan_draft=False, ephemeral_worktree=False))
            captured = {}
            tf = root / 'brief.md'
            tf.write_text('# brief\n', encoding='utf-8')
            with patch('synodx.interfaces.cli.dispatch_working_tree_runner.run_working_tree_audit_quorum', side_effect=lambda ns, _fn: (captured.setdefault('ns', ns) and ({'ok': True}, 0))):
                mot.tool_review_working_tree(root, None, None, {'task_file': str(tf), 'author_family': 'google-gemini', 'write_set': ['a.py'], 'audit_purpose': 'general'})
            self.assertEqual(captured['ns'].audit_purpose, 'general')
            self.assertTrue(captured['ns']._audit_purpose_explicit)


if __name__ == '__main__':
    unittest.main()
