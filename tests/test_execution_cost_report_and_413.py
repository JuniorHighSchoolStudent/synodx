"""Telemetry, audit, cost-report and 413-drain contract tests (WP-D3)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import cli, cli_commands, dispatch_command as dc
from synodx.interfaces.dashboard import dashboard_server
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology
from synodx.runtime.evidence.capability_evidence_policy import resolve_evidence_policy
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError, PRICING_CATALOG_SCHEMA, PUBLIC_PRIOR_SCHEMA
from synodx.storage.analytics.dispatch_analytics import build_execution_cost_report, load_dispatch_telemetry, record_dispatch_telemetry
from synodx.policy.config.layered_config_manager import LayeredConfigError, load_effective_config
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.runtime.discovery.runtime_usage_extractor import extract_runtime_token_usage, unknown_usage
from synodx.storage.ledgers.store_project_capability_matrix import save_synced_project_matrix
from synodx.policy.routing.user_selection_policy import apply_user_selection_policy

NOW = 1_000_000
_AUDIT_FIELDS = {
    'role': 'REVIEW-1', 'expected': 'PASS', 'pool': 'pool-audit',
    'model': 'model-audit', 'wp_id': 'wp-1', 'slice_id': 's1', 'code_anchor': 'a' * 40,
}
_AUDIT_PROFILE = {'declared_readonly': True, 'modes': ['ask'],
                  'argv_template': ['python']}
_USAGE_STDOUT = json.dumps({'input_tokens': 100, 'output_tokens': 50})


class StderrTokenUsageTests(unittest.TestCase):
    def test_stderr_jsonl_extraction_propagates_flags(self):
        stderr = json.dumps({
            'input_tokens': 10, 'cached_input_tokens': 2, 'output_tokens': 5,
            'reasoning_tokens': 1, 'total_tokens': 15,
        })
        result = extract_runtime_token_usage(
            None, stderr, input_includes_cached=True, output_includes_reasoning=True)
        self.assertEqual(result['usage_source'], 'runtime_reported')
        self.assertEqual((result['input_tokens'], result['cached_input_tokens']), (10, 2))
        self.assertEqual((result['output_tokens'], result['reasoning_tokens']), (5, 1))
        self.assertEqual(result['total_tokens'], 15)
        self.assertTrue(result['input_includes_cached'])
        self.assertTrue(result['output_includes_reasoning'])

    def test_stderr_plain_stats_extraction_propagates_flags(self):
        stderr = 'input_tokens: 10\noutput_tokens: 5\ncached_input_tokens: 2\n'
        result = extract_runtime_token_usage(
            'no usage here', stderr,
            input_includes_cached=True, output_includes_reasoning=True)
        self.assertEqual(result['usage_source'], 'runtime_reported')
        self.assertEqual((result['input_tokens'], result['output_tokens']), (10, 5))
        self.assertEqual(result['cached_input_tokens'], 2)
        self.assertTrue(result['input_includes_cached'])
        self.assertTrue(result['output_includes_reasoning'])

    def test_unknown_streams_stay_unknown(self):
        result = extract_runtime_token_usage('no usage here', 'still no usage\n')
        self.assertEqual(result, unknown_usage())
        self.assertIsNone(result['input_tokens'])
        self.assertFalse(result['input_includes_cached'])
        self.assertFalse(result['output_includes_reasoning'])

    def test_windows_crlf_plain_summary_matches_lf_extraction(self):
        crlf = extract_runtime_token_usage('tokens used\r\n48,806\r\n')
        lf = extract_runtime_token_usage('tokens used\n48,806\n')
        self.assertEqual(crlf['usage_source'], 'runtime_reported')
        self.assertEqual(crlf['total_tokens'], 48806)
        self.assertEqual(crlf, lf)

    def test_windows_crlf_stderr_plain_stats_match_lf_extraction(self):
        crlf = extract_runtime_token_usage(
            'no usage here', 'input_tokens: 10\r\noutput_tokens: 5\r\n')
        lf = extract_runtime_token_usage(
            'no usage here', 'input_tokens: 10\noutput_tokens: 5\n')
        self.assertEqual(crlf['usage_source'], 'runtime_reported')
        self.assertEqual(
            (crlf['input_tokens'], crlf['output_tokens']), (10, 5))
        self.assertEqual(crlf, lf)


class AuditSeatProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw_profiles = [{
            'backend_pool_id': 'pool-audit', 'model_id': 'model-audit',
            'origin_family': 'fam-audit', 'capability_tier': 'tier_s1',
        }]

    def _good_dependencies(self, stack, selection):
        stack.enter_context(mock.patch.object(
            dc, '_scan_project', return_value={'models': self.raw_profiles}))
        stack.enter_context(mock.patch.object(
            dc, 'build_selection_catalog', return_value=self.raw_profiles))
        stack.enter_context(mock.patch.object(
            dc, 'apply_user_selection_policy', return_value=selection))
        stack.enter_context(mock.patch.object(
            dc, 'read_valid_evidence',
            return_value={('pool-audit', 'model-audit', 'verified_readonly_invocation')}))
        stack.enter_context(mock.patch.object(dc, '_load_executors', return_value=[]))
        stack.enter_context(mock.patch.object(
            dc, 'match_executor_profile', return_value=_AUDIT_PROFILE))

    def _invoke(self, selection_policy, *, selection=None, deps=None):
        selection = selection or {'deselected_profiles': [], 'disabled_pools': []}
        config_view = {'effective': {}, 'selection_policy': selection_policy}
        args = argparse.Namespace()
        with contextlib.ExitStack() as stack:
            self._good_dependencies(stack, selection)
            if deps is not None:
                deps(stack)
            with self.assertRaises(ValueError) as ctx:
                dc._audit_seat_and_profile(self.root, args, config_view, _AUDIT_FIELDS, 1000)
        return str(ctx.exception)

    def test_deselected_profiles_are_blocked(self):
        selection = {'disabled_pools': [], 'deselected_profiles': [
            {'backend_pool_id': 'pool-audit', 'model_id': 'model-audit'}]}
        self.assertEqual(self._invoke({}, selection=selection), 'audit_seat_deselected')

    def test_pool_allowed_roles_are_blocked(self):
        policy = {'pool_allowed_roles': {'pool-audit': ['SUP-1']}}
        self.assertEqual(self._invoke(policy), 'audit_seat_pool_role_disallowed')

    def test_role_model_bindings_are_blocked(self):
        policy = {'role_model_bindings': {'REVIEW-1': 'model:other-model'}}
        self.assertEqual(self._invoke(policy), 'audit_seat_role_binding_mismatch')

    def test_prior_only_tier_s1_is_blocked_with_allow_prior_false(self):
        calls = []

        def fake_tier(model_id, **kwargs):
            calls.append(kwargs)
            return 'tier_s1' if kwargs.get('allow_prior') else 'tier_s2'

        def deps(stack):
            stack.enter_context(mock.patch.object(dc, 'derive_tier', side_effect=fake_tier))

        self.assertEqual(self._invoke({}, deps=deps), 'audit_seat_tier_not_s1')
        self.assertTrue(calls)
        self.assertFalse(calls[0]['allow_prior'])


class DispatchAuditTelemetryTests(unittest.TestCase):
    def _pricing(self, *, table=True, prior=None):
        entry = {'input_per_1m_usd': 1.0, 'output_per_1m_usd': 2.0}
        pricing_table = {'pool-audit:model-audit': entry} if table else {}
        return {'policy': {'model_pricing_table': pricing_table}, 'public_prior': prior}

    def _make_outcome(self, reply='VERDICT: PASS', *, ok=True, exit_code=0, error_code=None):
        return {
            'ok': ok, 'exit_code': exit_code, 'error_code': error_code,
            'reply_text': reply, 'stdout': _USAGE_STDOUT, 'stderr': '', 'duration_ms': 12,
        }

    def _run_audit(self, outcome, *, pricing=None, no_record_usage=False,
                   executor_exc=None, expected_exc=None, fields=None,
                   effective=None, patch_credit=True, config_view_factory=None,
                   raw_output=None, write_reply_exc=None):
        pricing = self._pricing() if pricing is None else pricing
        fields = dict(_AUDIT_FIELDS if fields is None else fields)
        effective = {} if effective is None else effective
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_path = raw_output if raw_output is not None else root / 'raw.txt'
            args = argparse.Namespace(
                now_ts=NOW, no_record_usage=no_record_usage,
                project_root=root, task_file=None, inline_file=[],
                raw_output=raw_path)
            config_view = {'effective': effective, 'selection_policy': {}}
            patchers = [
                mock.patch.object(dc, '_audit_request_fields', return_value=fields),
                mock.patch.object(dc, 'compute_effective_governance_policy_digest',
                                  return_value='dig'),
                mock.patch.object(dc, '_audit_seat_and_profile',
                                  return_value=('fam', {'argv_template': ['python']})),
                mock.patch.object(dc, 'load_task_prompt', return_value={}),
                mock.patch.object(dc, 'compose_prompt', return_value=('prompt', [])),
                mock.patch.object(dc, 'prompt_record', return_value={'sha256': 'h'}),
                mock.patch.object(dc, 'resolve_evidence_policy', return_value={}),
                mock.patch.object(dc, 'effective_entry', return_value=({}, {})),
                mock.patch.object(dc, 'semantic_failure_patterns', return_value=[]),
                mock.patch.object(dc, '_audit_pricing_bundle', return_value=pricing),
                mock.patch.object(dc, '_audit_finish_receipt', return_value=({}, 0)),
            ]
            if config_view_factory is not None:
                patchers.append(mock.patch.object(
                    dc, '_audit_config_view', side_effect=config_view_factory))
            else:
                patchers.append(mock.patch.object(
                    dc, '_audit_config_view', return_value=config_view))
            if patch_credit:
                patchers.append(mock.patch.object(
                    dc, '_audit_credit_multiplier', return_value=0.0))
            if executor_exc is not None:
                patchers.append(mock.patch.object(
                    dc, 'run_declarative_executor', side_effect=executor_exc))
            else:
                patchers.append(mock.patch.object(
                    dc, 'run_declarative_executor', return_value=outcome))
            if write_reply_exc is not None:
                patchers.append(mock.patch.object(
                    dc, 'write_reply', side_effect=write_reply_exc))
            with contextlib.ExitStack() as stack:
                for patcher in patchers:
                    stack.enter_context(patcher)
                if expected_exc is not None:
                    with self.assertRaises(expected_exc):
                        dc._dispatch_audit(args)
                else:
                    dc._dispatch_audit(args)
            return load_dispatch_telemetry(root)

    def test_pass_records_exactly_one_telemetry_entry(self):
        records, corrupt = self._run_audit(self._make_outcome())
        self.assertEqual((len(records), corrupt), (1, 0))
        row = records[0]
        self.assertTrue(row['ok'])
        self.assertEqual(row['semantic_state'], 'ok')
        self.assertIsNone(row['error_code'])
        self.assertEqual(row['audit_verdict'], 'PASS')
        self.assertEqual(row['cost_source'], 'pricing_table')
        self.assertIsNotNone(row['cost_estimate']['cost_usd'])

    def test_changes_requested_is_rejection_not_runtime_failure(self):
        records, _ = self._run_audit(self._make_outcome('VERDICT: CHANGES_REQUESTED'))
        self.assertEqual(len(records), 1)
        row = records[0]
        self.assertTrue(row['ok'])
        self.assertEqual(row['audit_verdict'], 'CHANGES_REQUESTED')
        self.assertIsNone(row['error_code'])

    def test_verdict_parse_error_records_exactly_one(self):
        records, _ = self._run_audit(self._make_outcome(''), expected_exc=ValueError)
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]['ok'])
        self.assertEqual(records[0]['semantic_state'], 'verdict_parse_error')
        self.assertEqual(records[0]['error_code'], 'audit_verdict_parse_failed')

    def test_verdict_parse_error_preserves_raw_output_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw_path = Path(tmp) / 'nested' / 'audit-raw.txt'
            reply = 'no verdict line here'
            records, _ = self._run_audit(
                self._make_outcome(reply), expected_exc=ValueError,
                raw_output=raw_path)
            self.assertEqual(len(records), 1)
            self.assertFalse(records[0]['ok'])
            self.assertEqual(records[0]['error_code'], 'audit_verdict_parse_failed')
            self.assertEqual(
                raw_path.read_bytes(), reply.encode('utf-8'))

    def test_non_zero_exit_records_exactly_one(self):
        outcome = self._make_outcome(ok=False, exit_code=1, error_code='boom')
        records, _ = self._run_audit(outcome)
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]['ok'])
        self.assertEqual(records[0]['error_code'], 'boom')

    def test_launch_oserror_records_exactly_one(self):
        records, _ = self._run_audit(
            None, executor_exc=OSError('spawn failed'), expected_exc=OSError)
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]['ok'])
        self.assertEqual(records[0]['semantic_state'], 'launch_error')
        self.assertEqual(records[0]['error_code'], 'OSError')

    def test_raw_output_permission_error_records_exactly_one_on_pass(self):
        records, _ = self._run_audit(
            self._make_outcome(), expected_exc=PermissionError,
            write_reply_exc=PermissionError('raw output denied'))
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]['ok'])
        self.assertEqual(records[0]['semantic_state'], 'io_error')
        self.assertEqual(
            records[0]['error_code'], 'audit_raw_output_write_failed')

    def test_raw_output_permission_error_records_exactly_one_on_exit_one(self):
        outcome = self._make_outcome(ok=False, exit_code=1, error_code='boom')
        records, _ = self._run_audit(
            outcome, expected_exc=PermissionError,
            write_reply_exc=PermissionError('raw output denied'))
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]['ok'])
        self.assertEqual(records[0]['semantic_state'], 'io_error')
        self.assertEqual(
            records[0]['error_code'], 'audit_raw_output_write_failed')

    def test_no_record_usage_records_zero(self):
        records, _ = self._run_audit(self._make_outcome(), no_record_usage=True)
        self.assertEqual(records, [])

    def test_audit_pricing_via_model_id_hits_pricing_table(self):
        records, _ = self._run_audit(self._make_outcome())
        self.assertEqual(records[0]['cost_source'], 'pricing_table')
        self.assertEqual(records[0]['cost_estimate']['cost_usd'], 0.0002)

    def test_audit_pricing_via_model_id_hits_public_prior_pricing(self):
        prior = {'schema': 'public-prior/1', 'entries': {
            'pool-audit:model-audit': {'pricing': {
                'input_per_1m_usd': 1.0, 'output_per_1m_usd': 2.0}}}}
        records, _ = self._run_audit(
            self._make_outcome(), pricing=self._pricing(table=False, prior=prior))
        self.assertEqual(records[0]['cost_source'], 'public_prior_pricing')
        self.assertIsNotNone(records[0]['cost_estimate']['cost_usd'])

    def test_audit_credit_uses_pool_wildcard_precedence(self):
        effective = {'model_credit_multipliers': {'A:*': 0.0, 'm': 0.8}}
        fields = {**_AUDIT_FIELDS, 'pool': 'A', 'model': 'm'}
        records, _ = self._run_audit(
            self._make_outcome(), fields=fields, effective=effective, patch_credit=False)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['credit_multiplier'], 0.0)
        self.assertEqual(records[0]['cost_source'], 'config_pool_default')

    def test_audit_telemetry_uses_preloaded_config_when_reload_fails(self):
        calls = []

        def config_view_factory(root, args):
            calls.append(root)
            if len(calls) > 1:
                raise OSError('project config unreadable')
            return {'effective': {}, 'selection_policy': {}}

        records, _ = self._run_audit(
            self._make_outcome(), config_view_factory=config_view_factory)
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]['ok'])
        self.assertEqual(len(calls), 1)

    def test_failover_attempt_two_uses_frozen_catalog_price(self):
        """Lock SUP-1 BLOCK-2: mid-failover catalog mutation cannot reprice attempt 2."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = resolve_project_runtime_dir(root)
            runtime.mkdir(parents=True, exist_ok=True)
            catalog = runtime / 'pricing-catalog.json'

            def write_catalog(price):
                catalog.write_text(json.dumps({
                    'schema': PRICING_CATALOG_SCHEMA, 'catalog_version': 'v1',
                    'entries': {'pool-audit:model-audit': {
                        'input_per_1m_usd': price, 'output_per_1m_usd': price}},
                }), encoding='utf-8')

            write_catalog(1.0)
            args = argparse.Namespace(
                now_ts=NOW, no_record_usage=False, project_root=root,
                task_file=None, inline_file=[], raw_output=root / 'raw.txt',
                wp_audit_receipt=root / 'wp-receipt.json')
            fields = {key: value for key, value in _AUDIT_FIELDS.items()
                      if key not in ('pool', 'model')}
            config_view = {'effective': {}, 'selection_policy': {}}
            first = self._make_outcome(
                ok=False, exit_code=1, error_code='executor_timeout')
            first['qualified_stop_proven'] = True
            second = self._make_outcome()
            calls = []

            def executor(runnable, prompt, project_root, **options):
                calls.append(len(calls) + 1)
                if len(calls) == 1:
                    write_catalog(99.0)
                    return first
                return second

            patchers = [
                mock.patch.object(dc, '_audit_request_fields', return_value=fields),
                mock.patch.object(dc, '_audit_config_view', return_value=config_view),
                mock.patch.object(dc, '_select_audit_seat_auto',
                                  return_value=('pool-audit', 'model-audit', False)),
                mock.patch.object(dc, 'compute_effective_governance_policy_digest',
                                  return_value='dig'),
                mock.patch.object(dc, '_audit_seat_and_profile',
                                  return_value=('fam', {'argv_template': ['python']})),
                mock.patch.object(dc, 'load_task_prompt', return_value={}),
                mock.patch.object(dc, 'compose_prompt', return_value=('prompt', [])),
                mock.patch.object(dc, 'prompt_record', return_value={'sha256': 'h'}),
                mock.patch.object(dc, 'resolve_evidence_policy', return_value={}),
                mock.patch.object(dc, 'effective_entry', return_value=({}, {})),
                mock.patch.object(dc, 'semantic_failure_patterns', return_value=[]),
                mock.patch.object(dc, '_audit_credit_multiplier', return_value=0.0),
                mock.patch.object(dc, 'run_declarative_executor', side_effect=executor),
            ]
            with contextlib.ExitStack() as stack:
                for patcher in patchers:
                    stack.enter_context(patcher)
                receipt, code = dc._dispatch_audit(args)
            records, corrupt = load_dispatch_telemetry(root)
            mutated = json.loads(catalog.read_text(encoding='utf-8'))
            self.assertEqual(
                mutated['entries']['pool-audit:model-audit']['input_per_1m_usd'],
                99.0)
            self.assertEqual(calls, [1, 2])
            self.assertEqual((len(records), corrupt), (2, 0))
            self.assertEqual([row['attempt_index'] for row in records], [1, 2])
            self.assertTrue(records[1]['ok'])
            self.assertEqual(records[1]['cost_source'], 'pricing_table')
            self.assertEqual(records[1]['cost_estimate']['cost_usd'], 0.00015)
            self.assertNotEqual(records[1]['cost_estimate']['cost_usd'], 0.01485)
            self.assertEqual(code, 0)
            self.assertEqual(
                receipt['cost_estimate'], records[1]['cost_estimate'])


class PublicPriorFailClosedTests(unittest.TestCase):
    def _invoke_audit(self, prior_content):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if prior_content is not None:
                (root / 'prior.json').write_text(prior_content, encoding='utf-8')
            args = argparse.Namespace(
                audit_exec_seat='REVIEW-1', project_root=root, now_ts=NOW,
                task_file=Path('task.md'), inline_file=[], policy=None,
                receipt=None)
            config_view = {'effective': {'public_prior_path': 'prior.json'},
                           'selection_policy': {}}
            executor = mock.Mock()
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(
                    dc, '_audit_request_fields', return_value=dict(_AUDIT_FIELDS)))
                stack.enter_context(mock.patch.object(
                    dc, '_audit_config_view', return_value=config_view))
                stack.enter_context(mock.patch.object(
                    dc, 'compute_effective_governance_policy_digest',
                    return_value='dig'))
                stack.enter_context(mock.patch.object(
                    dc, '_audit_seat_and_profile',
                    return_value=('fam', {'argv_template': ['python']})))
                stack.enter_context(mock.patch.object(
                    dc, 'load_task_prompt', return_value={}))
                stack.enter_context(mock.patch.object(
                    dc, 'compose_prompt', return_value=('prompt', [])))
                stack.enter_context(mock.patch.object(
                    dc, 'prompt_record', return_value={'sha256': 'h'}))
                stack.enter_context(mock.patch.object(
                    dc, 'resolve_evidence_policy', return_value={}))
                stack.enter_context(mock.patch.object(
                    dc, 'effective_entry', return_value=({}, {})))
                stack.enter_context(mock.patch.object(
                    dc, 'semantic_failure_patterns', return_value=[]))
                stack.enter_context(mock.patch.object(
                    dc, 'run_declarative_executor', executor))
                emit = stack.enter_context(mock.patch.object(dc, '_emit'))
                code = dc.execute_dispatch_subcommand(args)
            return code, emit.call_args[0][0], executor.call_count

    def test_invalid_public_prior_blocks_audit_exec_seat_dispatch(self):
        cases = (
            ('missing', None),
            ('empty_entries', json.dumps({
                'schema': PUBLIC_PRIOR_SCHEMA,
                'prior_version': 'v1',
                'published_at': '2026-12-18T00:00:00Z',
                'source_url': 'https://example.com/prior',
                'entries': {},
            })),
        )
        for label, content in cases:
            with self.subTest(label=label):
                code, receipt, calls = self._invoke_audit(content)
                self.assertNotEqual(code, 0)
                self.assertEqual(receipt['status'], 'invalid_dispatch_request')
                self.assertEqual(calls, 0)


class ExecutionCostReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.global_path = self.root / 'global-config.json'
        self.project_path = self.root / 'project-config.json'
        self._write_config({})

    def _write_config(self, extra):
        self.global_path.write_text(json.dumps({
            'schema': 'user-global-config/1'}), encoding='utf-8')
        project = {'schema': 'project-coop-config/1', 'project_id': 'test'}
        project.update(extra)
        self.project_path.write_text(json.dumps(project), encoding='utf-8')

    def _report(self, **kwargs):
        return build_execution_cost_report(
            self.root, now_ts=kwargs.pop('now_ts', NOW),
            window_days=kwargs.pop('window_days', 7),
            global_config_path=self.global_path,
            project_config_path=self.project_path, **kwargs)

    def test_free_first_zero_paid_calls_not_flagged_as_drift(self):
        for pool in ('pool-a', 'pool-b'):
            for _ in range(2):
                record_dispatch_telemetry(
                    self.root, pool=pool, model='m', role='EXEC-E2', ok=True,
                    credit_multiplier=0.0, now_ts=NOW, slice_id='s1')
        report = self._report()
        free = report['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['target_share'], free['actual_share'])
        self.assertFalse(free['weight_drift_alert'])
        self.assertFalse(report['strata']['paid_exec']['weight_drift_alert'])
        self.assertEqual(report['cost_summary']['paid_calls'], 0)

    def test_slice_id_filtering(self):
        for slice_id in ('s1', 's1', 's2'):
            record_dispatch_telemetry(
                self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW, slice_id=slice_id)
        report = self._report(slice_id='s1')
        self.assertEqual(report['record_count'], 2)
        self.assertEqual(report['slice_id'], 's1')

    def test_audit_verdicts_and_runtime_failures_are_distinct(self):
        record_dispatch_telemetry(
            self.root, pool='pool-audit', model='m', role='REVIEW-1', ok=True,
            credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        record_dispatch_telemetry(
            self.root, pool='pool-audit', model='m', role='REVIEW-1', ok=True,
            credit_multiplier=0.5, now_ts=NOW, audit_verdict='CHANGES_REQUESTED')
        record_dispatch_telemetry(
            self.root, pool='pool-exec', model='m', role='EXEC-E2', ok=False,
            credit_multiplier=0.5, now_ts=NOW, error_code='boom', timed_out=True)
        report = self._report()
        self.assertEqual(report['audit_verdicts']['PASS'], 1)
        self.assertEqual(report['audit_verdicts']['CHANGES_REQUESTED'], 1)
        self.assertEqual(report['audit_rejections'], 1)
        failures = report['runtime_failures']
        self.assertEqual(failures['total'], 1)
        self.assertEqual(failures['by_code'], {'boom': 1})
        self.assertEqual(failures['timeouts'], 1)

    def test_free_exec_includes_zero_call_enabled_pool(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
            'pool_include_models': {'pool-a': ['m'], 'pool-b': ['m']},
            'model_credit_multipliers': {'m': 0.0},
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['target_share'],
                         {'pool-a': 0.5, 'pool-b': 0.5})
        self.assertEqual(free['actual_share'],
                         {'pool-a': 1.0, 'pool-b': 0.0})
        self.assertEqual(free['drift_delta'], 0.5)
        self.assertTrue(free['weight_drift_alert'])

    def test_zero_call_tier_override_pool_enters_target_share_and_alerts(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
            'model_tier_overrides': {
                'pool-a:m': 'tier_s1', 'pool-b:m': 'tier_s1'},
            'model_credit_multipliers': {'tier_s1': 0.0},
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['target_share'], {'pool-a': 0.5, 'pool-b': 0.5})
        self.assertEqual(free['actual_share'], {'pool-a': 1.0, 'pool-b': 0.0})
        self.assertTrue(free['weight_drift_alert'])

    def test_free_model_excluded_by_pool_include_is_not_counted(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
            'pool_include_models': {'pool-a': ['paid'], 'pool-b': ['free']},
            'pool_preferred_models': {'pool-a': ['free']},
            'model_credit_multipliers': {'paid': 1.0, 'free': 0.0},
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-b', model='free', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['target_share'], {'pool-b': 1.0})
        self.assertEqual(free['actual_share'], {'pool-b': 1.0})
        self.assertFalse(free['weight_drift_alert'])

    def test_restricted_pool_wildcard_does_not_create_fake_free_pool(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['paid']},
            'model_credit_multipliers': {'A:*': 0.0, 'A:paid': 1.0, 'B:free': 0.0},
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='free', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        report = self._report()
        free = report['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['target_share'], {'B': 1.0})
        self.assertEqual(free['actual_share'], {'B': 1.0})
        self.assertEqual(free['drift_delta'], 0.0)
        self.assertFalse(free['weight_drift_alert'])
        self.assertIn('A', report['strata']['paid_exec']['target_share'])

    def test_audit_stratum_excludes_pool_bound_to_other_pool_by_role_binding(self):
        pools = ('A', 'B', 'C', 'D')
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {pool: True for pool in pools},
            'pool_usage_weights': {pool: 1.0 for pool in pools},
            'pool_include_models': {pool: ['m'] for pool in pools},
            'pool_allowed_roles': {'A': ['REVIEW-1']},
            'role_model_bindings': {'REVIEW-1': 'B:m'},
            'model_credit_multipliers': {'m': 0.5},
        })
        for pool in ('B', 'C', 'D'):
            for _ in range(2):
                record_dispatch_telemetry(
                    self.root, pool=pool, model='m', role='REVIEW-1', ok=True,
                    credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        audit = self._report()['strata']['audit']
        self.assertEqual(audit['calls'], 6)
        self.assertEqual(audit['target_share'],
                         {'B': 0.3333, 'C': 0.3333, 'D': 0.3333})
        self.assertEqual(audit['actual_share'],
                         {'B': 0.3333, 'C': 0.3333, 'D': 0.3333})
        self.assertNotIn('A', audit['target_share'])
        self.assertFalse(audit['weight_drift_alert'])

    def test_audit_role_binding_formats_match_pool_and_model(self):
        formats = ('B:m', 'profile:B:m', 'model:m', 'm')
        for seat in ('REVIEW-1', 'SUP-1'):
            for binding in formats:
                with self.subTest(seat=seat, binding=binding):
                    label = f'{seat}-{binding}'
                    self._write_config({
                        'enforce_pool_gates': True,
                        'pool_gates': {'A': True, 'B': True},
                        'pool_usage_weights': {'A': 1.0, 'B': 1.0},
                        'pool_include_models': {'A': ['m'], 'B': ['m']},
                        'pool_allowed_roles': {
                            'A': [seat], 'B': [seat]},
                        'role_model_bindings': {seat: binding},
                        'model_credit_multipliers': {'m': 0.5},
                    })
                    for _ in range(4):
                        record_dispatch_telemetry(
                            self.root, pool='B', model='m', role=seat,
                            ok=True, credit_multiplier=0.5, now_ts=NOW,
                            audit_verdict='PASS', slice_id=label)
                    audit = self._report(slice_id=label)['strata']['audit']
                    self.assertEqual(audit['calls'], 4)
                    self.assertEqual(audit['target_share'], {'B': 1.0})
                    self.assertEqual(audit['actual_share'], {'B': 1.0})
                    self.assertFalse(audit['weight_drift_alert'])

    def test_audit_model_binding_excludes_other_pool_model(self):
        for binding in ('profile:B:m', 'model:m'):
            with self.subTest(binding=binding):
                self._write_config({
                    'enforce_pool_gates': True,
                    'pool_gates': {'A': True, 'B': True},
                    'pool_usage_weights': {'A': 1.0, 'B': 1.0},
                    'pool_include_models': {
                        'A': ['m-other'], 'B': ['m']},
                    'pool_allowed_roles': {
                        'A': ['REVIEW-1'], 'B': ['REVIEW-1']},
                    'role_model_bindings': {'REVIEW-1': binding},
                    'model_credit_multipliers': {
                        'm': 0.5, 'm-other': 0.5},
                })
                for _ in range(4):
                    record_dispatch_telemetry(
                        self.root, pool='B', model='m', role='REVIEW-1',
                        ok=True, credit_multiplier=0.5, now_ts=NOW,
                        audit_verdict='PASS', slice_id=binding)
                audit = self._report(slice_id=binding)['strata']['audit']
                self.assertEqual(audit['calls'], 4)
                self.assertEqual(audit['target_share'], {'B': 1.0})
                self.assertEqual(audit['actual_share'], {'B': 1.0})
                self.assertFalse(audit['weight_drift_alert'])

    def _audit_joint_binding_config(self, binding, a_model_tier):
        pools = ('A', 'B', 'C', 'D')
        return {
            'enforce_pool_gates': True,
            'pool_gates': {pool: True for pool in pools},
            'pool_usage_weights': {pool: 1.0 for pool in pools},
            'pool_include_models': {
                'A': ['m', 'x'], 'B': ['m'],
                'C': ['m-c'], 'D': ['m-d']},
            'pool_allowed_roles': {'A': ['REVIEW-1']},
            'role_model_bindings': {'REVIEW-1': binding},
            'model_tier_overrides': {
                'A:m': a_model_tier, 'A:x': 'tier_s1',
                'B:m': 'tier_s1', 'C:m-c': 'tier_s1',
                'D:m-d': 'tier_s1'},
            'model_credit_multipliers': {'tier_s1': 0.5, 'tier_s2': 0.5},
        }

    def _record_balanced_audit_calls(self, label):
        calls = (
            ('B', 'm', 'REVIEW-1'),
            ('C', 'm-c', 'REVIEW-2'),
            ('D', 'm-d', 'SUP-1'),
        )
        for pool, model, role in calls:
            for _ in range(2):
                record_dispatch_telemetry(
                    self.root, pool=pool, model=model, role=role,
                    ok=True, credit_multiplier=0.5, now_ts=NOW,
                    audit_verdict='PASS', slice_id=label)

    def test_audit_joint_seat_model_binding_and_tier_excludes_pool(self):
        for binding in ('model:m', 'm', 'profile:A:m'):
            with self.subTest(binding=binding):
                self._write_config(
                    self._audit_joint_binding_config(binding, 'tier_s2'))
                self._record_balanced_audit_calls(binding)
                audit = self._report(slice_id=binding)['strata']['audit']
                self.assertEqual(audit['calls'], 6)
                self.assertEqual(audit['target_share'],
                                 {'B': 0.3333, 'C': 0.3333, 'D': 0.3333})
                self.assertEqual(audit['actual_share'],
                                 {'B': 0.3333, 'C': 0.3333, 'D': 0.3333})
                self.assertNotIn('A', audit['target_share'])
                self.assertFalse(audit['weight_drift_alert'])

    def test_audit_joint_seat_model_binding_and_tier_includes_upgraded_pool(self):
        for binding in ('model:m', 'm', 'profile:A:m'):
            with self.subTest(binding=binding):
                self._write_config(
                    self._audit_joint_binding_config(binding, 'tier_s1'))
                self._record_balanced_audit_calls(binding)
                audit = self._report(slice_id=binding)['strata']['audit']
                self.assertEqual(audit['calls'], 6)
                self.assertEqual(audit['target_share'], {
                    'A': 0.25, 'B': 0.25, 'C': 0.25, 'D': 0.25})

    def test_audit_stratum_excludes_historical_non_quorum_seat_pool(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['m'], 'B': ['m']},
            'quorum_min_reviewers': 2,
            'quorum_min_supervisors': 1,
            'pool_allowed_roles': {'A': ['REVIEW-3'], 'B': ['REVIEW']},
            'model_credit_multipliers': {'m': 0.5},
        })
        record_dispatch_telemetry(
            self.root, pool='A', model='m', role='REVIEW-3', ok=True,
            credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='REVIEW-1', ok=True,
                credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        report = self._report()
        audit = report['strata']['audit']
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'B': 1.0})
        self.assertEqual(audit['actual_share'], {'B': 1.0})
        self.assertFalse(audit['weight_drift_alert'])
        self.assertEqual(report['cost_summary']['total_calls'], 5)
        seats = {(row['pool'], row['role']): row['calls']
                 for row in report['by_seat']}
        self.assertEqual(seats[('A', 'REVIEW-3')], 1)

    def test_audit_stratum_excludes_low_tier_only_pool(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['m-s2'], 'B': ['m-s1']},
            'model_tier_overrides': {'A:m-s2': 'tier_s2', 'B:m-s1': 'tier_s1'},
            'model_credit_multipliers': {'m-s2': 0.5, 'm-s1': 0.5},
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m-s1', role='REVIEW-1', ok=True,
                credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        audit = self._report()['strata']['audit']
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'B': 1.0})
        self.assertEqual(audit['actual_share'], {'B': 1.0})
        self.assertEqual(audit['drift_delta'], 0.0)
        self.assertFalse(audit['weight_drift_alert'])

    def test_audit_stratum_ignores_public_prior_tier_for_probed_s2_pool(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['m'], 'B': ['m']},
            'model_credit_multipliers': {'m': 0.5},
        })
        global_cfg = json.loads(self.global_path.read_text(encoding='utf-8'))
        global_cfg['public_prior_path'] = 'prior.json'
        self.global_path.write_text(json.dumps(global_cfg), encoding='utf-8')
        (self.root / 'prior.json').write_text(json.dumps({
            'schema': PUBLIC_PRIOR_SCHEMA,
            'prior_version': 'v1',
            'published_at': '2026-12-18T00:00:00Z',
            'source_url': 'https://example.com/prior',
            'entries': {'A:m': {'prior_tier': 'tier_s1'}},
        }), encoding='utf-8')
        save_synced_project_matrix(
            self.root, project_id='test', config_digest='d',
            pools={'A': {}, 'B': {}}, now_ts=NOW,
            models={'A:m': {'pool': 'A', 'model_id': 'm',
                            'probed_capability_tier': 'tier_s2'},
                    'B:m': {'pool': 'B', 'model_id': 'm',
                            'probed_capability_tier': 'tier_s1'}})
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='REVIEW-1', ok=True,
                credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        audit = self._report()['strata']['audit']
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'B': 1.0})
        self.assertEqual(audit['actual_share'], {'B': 1.0})
        self.assertEqual(audit['drift_delta'], 0.0)
        self.assertFalse(audit['weight_drift_alert'])

    def test_audit_stratum_includes_probed_only_tier_s1_pool(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True},
            'pool_usage_weights': {'A': 1.0},
            'pool_include_models': {'A': ['m']},
            'model_credit_multipliers': {'m': 0.5},
        })
        save_synced_project_matrix(
            self.root, project_id='test', config_digest='d',
            pools={'A': {}}, now_ts=NOW,
            models={'A:m': {'pool': 'A', 'model_id': 'm',
                            'probed_capability_tier': 'tier_s1'}})
        audit = self._report()['strata']['audit']
        self.assertEqual(audit['calls'], 0)
        self.assertEqual(audit['target_share'], {'A': 1.0})

    def test_probed_tier_drives_exec_stratum_targets_for_all_pools(self):
        save_synced_project_matrix(
            self.root, project_id='test', config_digest='d',
            pools={'A': {}, 'B': {}}, now_ts=NOW,
            models={
                'A:m': {'pool': 'A', 'model_id': 'm',
                        'probed_capability_tier': 'tier_e1'},
                'B:m': {'pool': 'B', 'model_id': 'm',
                        'probed_capability_tier': 'tier_e1'},
            })
        for credit, stratum in ((0.0, 'free_exec'), (0.5, 'paid_exec')):
            with self.subTest(stratum=stratum):
                self._write_config({
                    'enforce_pool_gates': True,
                    'pool_gates': {'A': True, 'B': True},
                    'pool_usage_weights': {'A': 1.0, 'B': 1.0},
                    'model_credit_multipliers': {'tier_e1': credit},
                })
                for _ in range(4):
                    record_dispatch_telemetry(
                        self.root, pool='B', model='m', role='EXEC-E2',
                        ok=True, credit_multiplier=credit, now_ts=NOW,
                        slice_id=stratum)
                stats = self._report(slice_id=stratum)['strata'][stratum]
                self.assertEqual(stats['calls'], 4)
                self.assertEqual(
                    stats['target_share'], {'A': 0.5, 'B': 0.5})
                self.assertEqual(
                    stats['actual_share'], {'A': 0.0, 'B': 1.0})
                self.assertEqual(stats['drift_delta'], 0.5)
                self.assertTrue(stats['weight_drift_alert'])

    def test_audit_stratum_registers_matrix_probed_members_without_include_list(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'model_credit_multipliers': {'m': 0.5},
        })
        save_synced_project_matrix(
            self.root, project_id='test', config_digest='d',
            pools={'A': {}, 'B': {}}, now_ts=NOW,
            models={
                'A:m': {'pool': 'A', 'model_id': 'm',
                        'probed_capability_tier': 'tier_s1'},
                'B:m': {'pool': 'B', 'model_id': 'm',
                        'probed_capability_tier': 'tier_s1'},
            })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='REVIEW-1', ok=True,
                credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        audit = self._report()['strata']['audit']
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'A': 0.5, 'B': 0.5})
        self.assertEqual(audit['actual_share'], {'A': 0.0, 'B': 1.0})
        self.assertEqual(audit['drift_delta'], 0.5)
        self.assertTrue(audit['weight_drift_alert'])

    def _run_audit_floor_case(self, extra_config):
        config = {
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['m'], 'B': ['m']},
            'model_credit_multipliers': {'m': 0.5},
        }
        config.update(extra_config)
        self._write_config(config)
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='REVIEW-1', ok=True,
                credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        return self._report()['strata']['audit']

    def test_audit_floor_excludes_pool_whose_allowed_role_needs_higher_tier(self):
        audit = self._run_audit_floor_case({
            'audit_role_min_tiers': {'REVIEW': 'tier_s1', 'SUP': 'tier_s'},
            'pool_allowed_roles': {
                'A': ['REVIEW-1'], 'B': ['REVIEW-1', 'SUP-1']},
            'model_tier_overrides': {'A:m': 'tier_s', 'B:m': 'tier_s1'},
        })
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'B': 1.0})
        self.assertEqual(audit['actual_share'], {'B': 1.0})
        self.assertFalse(audit['weight_drift_alert'])

    def test_audit_floor_includes_pool_whose_allowed_role_fits_tier(self):
        audit = self._run_audit_floor_case({
            'audit_role_min_tiers': {'REVIEW': 'tier_s1', 'SUP': 'tier_s'},
            'pool_allowed_roles': {
                'A': ['SUP-1'], 'B': ['REVIEW-1', 'SUP-1']},
            'model_tier_overrides': {'A:m': 'tier_s', 'B:m': 'tier_s1'},
        })
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'A': 0.5, 'B': 0.5})
        self.assertEqual(audit['actual_share'], {'A': 0.0, 'B': 1.0})
        self.assertTrue(audit['weight_drift_alert'])

    def test_audit_floor_uses_concrete_quorum_seats_not_group_prefix(self):
        audit = self._run_audit_floor_case({
            'quorum_min_reviewers': 2,
            'quorum_min_supervisors': 1,
            'audit_role_min_tiers': {
                'REVIEW': 'tier_s',
                'REVIEW-1': 'tier_s1',
                'REVIEW-2': 'tier_s1',
            },
            'pool_allowed_roles': {'A': ['REVIEW'], 'B': ['REVIEW']},
            'model_tier_overrides': {'A:m': 'tier_s', 'B:m': 'tier_s1'},
        })
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'B': 1.0})
        self.assertEqual(audit['actual_share'], {'B': 1.0})
        self.assertFalse(audit['weight_drift_alert'])

    def test_audit_floor_uses_longest_prefix_for_review_two_role(self):
        audit = self._run_audit_floor_case({
            'audit_role_min_tiers': {
                'REVIEW-1': 'tier_s', 'REVIEW': 'tier_s1'},
            'pool_allowed_roles': {'A': ['REVIEW-2'], 'B': ['REVIEW-1']},
            'model_tier_overrides': {'A:m': 'tier_s', 'B:m': 'tier_s1'},
        })
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'B': 1.0})
        self.assertEqual(audit['actual_share'], {'B': 1.0})
        self.assertFalse(audit['weight_drift_alert'])

    def test_audit_stratum_from_discovered_models_without_matrix(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
        })
        runtime = self.root / '.synodx'
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / 'discovered-models.json').write_text(json.dumps({
            'models': [
                {'pool': 'A', 'model_id': 'm',
                 'capability_tier': 'tier_s1'},
                {'pool': 'B', 'model_id': 'm',
                 'capability_tier': 'tier_s1'},
            ],
        }), encoding='utf-8')
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='REVIEW-1', ok=True,
                credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        audit = self._report()['strata']['audit']
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'A': 0.5, 'B': 0.5})
        self.assertEqual(audit['actual_share'], {'A': 0.0, 'B': 1.0})
        self.assertTrue(audit['weight_drift_alert'])

    def test_audit_stratum_prior_only_pool_not_promoted_from_discovered_models(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
        })
        global_cfg = json.loads(self.global_path.read_text(encoding='utf-8'))
        global_cfg['public_prior_path'] = 'prior.json'
        self.global_path.write_text(json.dumps(global_cfg), encoding='utf-8')
        (self.root / 'prior.json').write_text(json.dumps({
            'schema': PUBLIC_PRIOR_SCHEMA,
            'prior_version': 'v1',
            'published_at': '2026-12-18T00:00:00Z',
            'source_url': 'https://example.com/prior',
            'entries': {'A:m': {'prior_tier': 'tier_s1'}},
        }), encoding='utf-8')
        runtime = self.root / '.synodx'
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / 'discovered-models.json').write_text(json.dumps({
            'models': [
                {'pool': 'B', 'model_id': 'm',
                 'capability_tier': 'tier_s1'},
            ],
        }), encoding='utf-8')
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='REVIEW-1', ok=True,
                credit_multiplier=0.5, now_ts=NOW, audit_verdict='PASS')
        audit = self._report()['strata']['audit']
        self.assertEqual(audit['calls'], 4)
        self.assertEqual(audit['target_share'], {'B': 1.0})
        self.assertEqual(audit['actual_share'], {'B': 1.0})
        self.assertFalse(audit['weight_drift_alert'])

    def test_weight_drift_exactly_point_twenty_does_not_alert(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 3.0, 'pool-b': 2.0},
            'pool_include_models': {'pool-a': ['m'], 'pool-b': ['m']},
            'model_credit_multipliers': {'m': 0.0},
        })
        for pool, count in (('pool-a', 4), ('pool-b', 1)):
            for _ in range(count):
                record_dispatch_telemetry(
                    self.root, pool=pool, model='m', role='EXEC-E2', ok=True,
                    credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['target_share'], {'pool-a': 0.6, 'pool-b': 0.4})
        self.assertEqual(free['actual_share'], {'pool-a': 0.8, 'pool-b': 0.2})
        self.assertEqual(free['drift_delta'], 0.2)
        self.assertFalse(free['weight_drift_alert'])
        self.assertIsNone(free['attribution'])

    def test_weight_drift_unaligned_shares_use_unrounded_raw_delta(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 17.0, 'pool-b': 36.0},
            'pool_include_models': {'pool-a': ['m'], 'pool-b': ['m']},
            'model_credit_multipliers': {'m': 0.0},
        })
        for pool, count in (('pool-a', 25), ('pool-b', 23)):
            for _ in range(count):
                record_dispatch_telemetry(
                    self.root, pool=pool, model='m', role='EXEC-E2', ok=True,
                    credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['calls'], 48)
        self.assertTrue(free['weight_drift_alert'])

    def test_drift_attribution_scoped_to_current_stratum(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
            'pool_include_models': {'pool-a': ['m', 'paid'],
                                    'pool-b': ['m', 'paid']},
            'model_credit_multipliers': {'m': 0.0, 'paid': 1.0},
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-b', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW,
                scheduling_decision={'skipped_preferred_models': []})
        record_dispatch_telemetry(
            self.root, pool='pool-a', model='paid', role='EXEC-E2', ok=True,
            credit_multiplier=1.0, now_ts=NOW,
            scheduling_decision={'skipped_preferred_models': ['x']})
        free = self._report()['strata']['free_exec']
        self.assertTrue(free['weight_drift_alert'])
        self.assertEqual(free['attribution'], 'weight_drift')

    def test_invalid_public_prior_fails_closed_for_report(self):
        global_cfg = json.loads(self.global_path.read_text(encoding='utf-8'))
        global_cfg['public_prior_path'] = 'prior.json'
        self.global_path.write_text(json.dumps(global_cfg), encoding='utf-8')
        for label, content in (('missing', None), ('empty_entries', json.dumps({
            'schema': PUBLIC_PRIOR_SCHEMA,
            'prior_version': 'v1',
            'published_at': '2026-12-18T00:00:00Z',
            'source_url': 'https://example.com/prior',
            'entries': {},
        }))):
            with self.subTest(label=label):
                prior = self.root / 'prior.json'
                if prior.exists():
                    prior.unlink()
                if content is not None:
                    prior.write_text(content, encoding='utf-8')
                with self.assertRaises((CostQuotaPolicyError, LayeredConfigError)):
                    self._report()

    def test_invalid_public_prior_path_value_fails_closed(self):
        for value in (' ', 123):
            with self.subTest(value=value):
                global_cfg = json.loads(
                    self.global_path.read_text(encoding='utf-8'))
                global_cfg['public_prior_path'] = value
                self.global_path.write_text(
                    json.dumps(global_cfg), encoding='utf-8')
                with self.assertRaises(LayeredConfigError):
                    self._report()

    def test_config_permission_error_propagates_fail_closed(self):
        with mock.patch(
                'synodx.policy.config.layered_config_manager.load_effective_config',
                side_effect=PermissionError('permission denied')):
            with self.assertRaises(PermissionError):
                self._report()

    def test_include_families_counts_telemetry_family_calls(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True},
            'pool_usage_weights': {'pool-a': 1.0},
            'pool_include_models': {'pool-a': ['m']},
            'model_credit_multipliers': {'m': 0.0},
            'include_families': ['alpha'],
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW, origin_family='alpha')
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['actual_share'], {'pool-a': 1.0})
        self.assertFalse(free['weight_drift_alert'])

    def test_exclude_families_excludes_telemetry_family_calls(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True},
            'pool_usage_weights': {'pool-a': 1.0},
            'pool_include_models': {'pool-a': ['m']},
            'model_credit_multipliers': {'m': 0.0},
            'exclude_families': ['alpha'],
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW, origin_family='alpha')
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['calls'], 0)
        self.assertNotIn('pool-a', free['target_share'])
        self.assertFalse(free['weight_drift_alert'])

    def test_observed_model_id_prefix_excluded_without_false_drift(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['m'], 'B': ['free-model']},
            'exclude_model_prefixes': ['blocked'],
            'model_credit_multipliers': {'m': 0.0, 'free-model': 0.0},
        })
        telemetry = self.root / 'telemetry.jsonl'
        rows = []
        for _ in range(4):
            rows.append({
                'schema': 'dispatch-telemetry-record/1', 'ts': NOW,
                'pool': 'A', 'model': 'm', 'role': 'EXEC-E2',
                'ok': True, 'credit_multiplier': 0.0,
                'observed_model_id': 'blocked-v1',
            })
        for _ in range(4):
            rows.append({
                'schema': 'dispatch-telemetry-record/1', 'ts': NOW,
                'pool': 'B', 'model': 'free-model', 'role': 'EXEC-E2',
                'ok': True, 'credit_multiplier': 0.0,
            })
        telemetry.write_text(
            '\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
        free = self._report(telemetry_path=telemetry)['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['target_share'], {'B': 1.0})
        self.assertEqual(free['actual_share'], {'B': 1.0})
        self.assertEqual(free['drift_delta'], 0.0)
        self.assertFalse(free['weight_drift_alert'])

    def test_matrix_observed_model_id_excludes_pool_without_telemetry_field(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['m'], 'B': ['free-model']},
            'exclude_model_prefixes': ['blocked'],
            'model_credit_multipliers': {'m': 0.0, 'free-model': 0.0},
        })
        save_synced_project_matrix(
            self.root, project_id='test', config_digest='d',
            pools={'A': {}, 'B': {}}, now_ts=NOW,
            models={'A:m': {'pool': 'A', 'model_id': 'm',
                            'observed_model_id': 'blocked-v1'}})
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='A', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='free-model', role='EXEC-E2',
                ok=True, credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['target_share'], {'B': 1.0})
        self.assertEqual(free['actual_share'], {'B': 1.0})
        self.assertEqual(free['drift_delta'], 0.0)
        self.assertFalse(free['weight_drift_alert'])

    def test_excluded_model_prefix_removes_pool_from_free_universe(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['blocked-model'], 'B': ['free-model']},
            'exclude_model_prefixes': ['blocked'],
            'model_credit_multipliers': {'free-model': 0.0},
        })
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='free-model', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['target_share'], {'B': 1.0})
        self.assertEqual(free['actual_share'], {'B': 1.0})
        self.assertEqual(free['drift_delta'], 0.0)
        self.assertFalse(free['weight_drift_alert'])

    def test_wildcard_rates_do_not_revive_excluded_pool(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'include_models': ['m'],
            'exclude_model_prefixes': ['blocked'],
            'model_credit_multipliers': {'A:*': 0.0, 'B:*': 0.0},
        })
        save_synced_project_matrix(
            self.root, project_id='test', config_digest='d',
            pools={'A': {}, 'B': {}}, now_ts=NOW,
            models={'A:m': {'pool': 'A', 'model_id': 'm',
                            'observed_model_id': 'blocked-v1'}})
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['target_share'], {'B': 1.0})
        self.assertEqual(free['actual_share'], {'B': 1.0})
        self.assertEqual(free['drift_delta'], 0.0)
        self.assertFalse(free['weight_drift_alert'])

    def test_preview_excludes_blocked_and_custom_source_pool_without_drift(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {
                'A': ['m'], 'B': ['free-model', 'paid-model']},
            'exclude_model_prefixes': ['blocked'],
            'allowed_model_sources': ['official'],
            'model_credit_multipliers': {
                'm': 0.0, 'free-model': 0.0, 'paid-model': 1.0},
        })
        runtime = self.root / '.synodx'
        runtime.mkdir(parents=True, exist_ok=True)
        rows = []
        for _ in range(4):
            rows.append({
                'schema': 'dispatch-telemetry-record/1', 'ts': NOW,
                'pool': 'A', 'model': 'm', 'role': 'EXEC-E2',
                'ok': True, 'credit_multiplier': 0.0,
            })
            rows.append({
                'schema': 'dispatch-telemetry-record/1', 'ts': NOW,
                'pool': 'B', 'model': 'free-model', 'role': 'EXEC-E2',
                'ok': True, 'credit_multiplier': 0.0,
            })
            rows.append({
                'schema': 'dispatch-telemetry-record/1', 'ts': NOW,
                'pool': 'B', 'model': 'paid-model', 'role': 'EXEC-E2',
                'ok': True, 'credit_multiplier': 1.0,
            })
        telemetry = self.root / 'telemetry.jsonl'
        telemetry.write_text(
            '\n'.join(json.dumps(row) for row in rows) + '\n',
            encoding='utf-8')
        cases = (
            ('prefix', {'observed_model_id': 'blocked-v1'}),
            ('source', {'model_source': 'custom'}),
            ('both', {'observed_model_id': 'blocked-v1',
                      'model_source': 'custom'}),
        )
        for label, identity in cases:
            with self.subTest(label=label):
                (runtime / 'discovered-models.json').write_text(json.dumps({
                    'models': [
                        {'pool': 'A', 'model_id': 'm',
                         'capability_tier': 'tier_e2', **identity},
                        {'pool': 'B', 'model_id': 'free-model',
                         'model_source': 'official',
                         'capability_tier': 'tier_e2'},
                        {'pool': 'B', 'model_id': 'paid-model',
                         'model_source': 'official',
                         'capability_tier': 'tier_e2'},
                    ],
                }), encoding='utf-8')
                strata = self._report(telemetry_path=telemetry)['strata']
                for name in ('free_exec', 'paid_exec'):
                    stats = strata[name]
                    self.assertEqual(stats['calls'], 4)
                    self.assertEqual(stats['target_share'], {'B': 1.0})
                    self.assertEqual(stats['actual_share'], {'B': 1.0})
                    self.assertEqual(stats['drift_delta'], 0.0)
                    self.assertFalse(stats['weight_drift_alert'])

    def test_preview_effective_credit_restores_allowed_model_free_tier(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'A': True, 'B': True},
            'pool_usage_weights': {'A': 1.0, 'B': 1.0},
            'pool_include_models': {'A': ['m'], 'B': ['m']},
            'model_credit_multipliers': {'tier_e2': 0.0},
        })
        runtime = self.root / '.synodx'
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / 'discovered-models.json').write_text(json.dumps({
            'models': [{
                'pool': 'A', 'model_id': 'm',
                'capability_tier': 'tier_e2',
            }],
        }), encoding='utf-8')
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='B', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['calls'], 4)
        self.assertEqual(free['target_share'], {'A': 0.5, 'B': 0.5})
        self.assertEqual(free['actual_share'], {'A': 0.0, 'B': 1.0})
        self.assertEqual(free['drift_delta'], 0.5)
        self.assertTrue(free['weight_drift_alert'])

    def test_empty_skipped_preferred_models_not_attributed_to_allowlist(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
            'pool_include_models': {'pool-a': ['m'], 'pool-b': ['m']},
            'model_credit_multipliers': {'m': 0.0},
        })
        decision = {
            'schema': 'scheduling-decision/1',
            'why': 'normal_dispatch',
            'skipped_preferred_models': [],
        }
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-b', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW,
                scheduling_decision=decision)
        free = self._report()['strata']['free_exec']
        self.assertTrue(free['weight_drift_alert'])
        self.assertEqual(free['attribution'], 'weight_drift')

    def test_non_empty_skipped_preferred_models_attributed_to_allowlist(self):
        self._write_config({
            'enforce_pool_gates': True,
            'pool_gates': {'pool-a': True, 'pool-b': True},
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
            'pool_include_models': {'pool-a': ['m'], 'pool-b': ['m']},
            'model_credit_multipliers': {'m': 0.0},
        })
        decision = {
            'schema': 'scheduling-decision/1',
            'why': 'normal_dispatch',
            'skipped_preferred_models': [
                {'pool': 'pool-a', 'model': 'preferred'}],
        }
        for _ in range(4):
            record_dispatch_telemetry(
                self.root, pool='pool-b', model='m', role='EXEC-E2', ok=True,
                credit_multiplier=0.0, now_ts=NOW,
                scheduling_decision=decision)
        free = self._report()['strata']['free_exec']
        self.assertTrue(free['weight_drift_alert'])
        self.assertEqual(free['attribution'], 'allowlist')

    def test_partial_weights_keep_explicit_values_and_default_others(self):
        self._write_config({
            'pool_gates': {'pool-a': True, 'pool-b': True, 'pool-c': True},
            'pool_usage_weights': {'pool-a': 3.0},
            'pool_include_models': {
                'pool-a': ['m'], 'pool-b': ['m'], 'pool-c': ['m']},
            'model_credit_multipliers': {'m': 0.0},
        })
        record_dispatch_telemetry(
            self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
            credit_multiplier=0.0, now_ts=NOW)
        free = self._report()['strata']['free_exec']
        self.assertEqual(free['target_share'],
                         {'pool-a': 0.6, 'pool-b': 0.2, 'pool-c': 0.2})

    def test_unknown_token_totals_stay_none(self):
        usage = unknown_usage()
        record_dispatch_telemetry(
            self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
            credit_multiplier=0.0, now_ts=NOW, token_usage=usage)
        report = self._report()
        tokens = report['cost_summary']['tokens']
        self.assertEqual(set(tokens), {
            'input_tokens', 'cached_input_tokens', 'output_tokens',
            'reasoning_tokens', 'total_tokens'})
        self.assertTrue(all(value is None for value in tokens.values()))
        self.assertTrue(all(
            value is None for value in report['by_seat'][0]['tokens'].values()))


class ExternalPriorForwardingTests(unittest.TestCase):
    def test_external_prior_in_allowed_roots_succeeds_through_select_seats(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / 'project'
            root.mkdir()
            external = base / 'external'
            external.mkdir()
            prior_path = external / 'prior.json'
            prior_path.write_text(json.dumps({
                'schema': PUBLIC_PRIOR_SCHEMA,
                'prior_version': 'v1',
                'published_at': '2026-12-18T00:00:00Z',
                'source_url': 'https://example.com/prior',
                'entries': {
                    'pool-exec:model-exec': {
                        'credit_multiplier': 0.0, 'prior_tier': 'tier_e2'},
                },
            }), encoding='utf-8')
            global_path = base / 'global-config.json'
            global_path.write_text(json.dumps({
                'schema': 'user-global-config/1',
                'public_prior_path': str(prior_path),
                'allowed_import_roots': [str(external.resolve())],
            }), encoding='utf-8')
            project_path = root / 'project-config.json'
            project_path.write_text(json.dumps({
                'schema': 'project-coop-config/1', 'project_id': 'p1',
            }), encoding='utf-8')
            config_view = load_effective_config(
                root, global_config_path=global_path,
                project_config_path=project_path)
            self.assertNotIn('allowed_import_roots', config_view['selection_policy'])
            self.assertEqual(config_view['effective']['allowed_import_roots'],
                             [str(external.resolve())])
            args = argparse.Namespace(
                author_family=[], refresh_stale=False, evidence_ttl_seconds=3600,
                max_credit_multiplier=None)
            scan = {'models': [{
                'pool': 'pool-exec', 'model_id': 'model-exec',
                'runtime': 'pool-exec', 'origin_family': 'fam-exec',
                'capability_tier': 'tier_e2', 'model_source': 'official',
            }]}
            effective = config_view['effective']
            selection = dc._select_for_step(
                root, scan, config_view, [], ('EXEC-E2',), (), args,
                resolve_evidence_policy(effective), {}, {}, {},
                effective, 12000, {}, quota_low_pools=frozenset())
            self.assertIn('ok', selection)


class AnalyticsReportCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        record_dispatch_telemetry(
            self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
            credit_multiplier=0.0, now_ts=NOW, slice_id='s1')
        record_dispatch_telemetry(
            self.root, pool='pool-a', model='m', role='EXEC-E2', ok=True,
            credit_multiplier=0.0, now_ts=NOW, slice_id='s2')
        self.parser = argparse.ArgumentParser()
        register_product_subcommands(
            self.parser.add_subparsers(dest='command', required=True))

    def _execute(self, *extra):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(
                self.parser.parse_args(('analytics', *extra)))
        return code, output.getvalue()

    def test_report_markdown_written_to_output(self):
        out = self.root / 'report.md'
        code, stdout = self._execute(
            '--report', '--format', 'md', '--project-root', str(self.root),
            '--output', str(out))
        self.assertEqual(code, 0)
        self.assertEqual(stdout, '')
        text = out.read_text(encoding='utf-8')
        self.assertIn('# 执行成本报告', text)
        self.assertIn('## 汇总', text)

    def test_report_json_written_to_output(self):
        out = self.root / 'report.json'
        code, stdout = self._execute(
            '--report', '--format', 'json', '--project-root', str(self.root),
            '--output', str(out))
        self.assertEqual(code, 0)
        self.assertEqual(stdout, '')
        payload = json.loads(out.read_text(encoding='utf-8'))
        self.assertEqual(payload['schema'], 'execution-cost-report/1')

    def test_report_honors_since_ts_and_slice_id(self):
        code, stdout = self._execute(
            '--report', '--format', 'json', '--project-root', str(self.root),
            '--since-ts', str(NOW - 1), '--slice-id', 's1')
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload['record_count'], 1)

    def test_without_report_keeps_legacy_summary(self):
        code, stdout = self._execute('--project-root', str(self.root), '--days', '7')
        self.assertEqual(code, 0)
        self.assertIn('Dispatch Analytics Summary', stdout)

    def test_report_cli_returns_nonzero_for_invalid_config(self):
        config_dir = self.root / 'coordination'
        config_dir.mkdir(parents=True)
        (config_dir / 'project-config.json').write_text(json.dumps({
            'schema': 'project-coop-config/1',
            'project_id': 'p1',
            'public_prior_path': ' ',
        }), encoding='utf-8')
        stderr = io.StringIO()
        with mock.patch(
                'synodx.policy.config.layered_config_manager.default_global_config_path',
                return_value=self.root / 'missing-global.json'):
            with contextlib.redirect_stderr(stderr):
                code = cli.main([
                    'analytics', '--report', '--format', 'json',
                    '--project-root', str(self.root)])
        self.assertNotEqual(code, 0)
        self.assertIn('public_prior_path_invalid', stderr.getvalue())

    def test_report_cli_returns_nonzero_for_config_permission_error(self):
        stderr = io.StringIO()
        with mock.patch(
                'synodx.policy.config.layered_config_manager.load_effective_config',
                side_effect=PermissionError('permission denied')):
            with contextlib.redirect_stderr(stderr):
                code = cli.main([
                    'analytics', '--report', '--format', 'json',
                    '--project-root', str(self.root)])
        self.assertNotEqual(code, 0)
        self.assertIn('permission denied', stderr.getvalue())

    def test_r2_cli_analytics_filters_resolved_project_id_in_shared_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / 'shared'
            gitdir = shared / '.git'
            gitdir.mkdir(parents=True)
            roots = {}
            for name in ('proj-a', 'proj-b'):
                root = shared / name
                cfg = root / 'coordination'
                cfg.mkdir(parents=True)
                (root / '.git').write_text(
                    'gitdir: ' + str(gitdir), encoding='utf-8')
                (cfg / 'project-config.json').write_text(json.dumps({
                    'schema': 'project-coop-config/1', 'project_id': name,
                    'enforce_pool_gates': False, 'default_pool_enabled': True,
                }), encoding='utf-8')
                roots[name] = root
            for name, root in roots.items():
                record_dispatch_telemetry(
                    root, pool='pool-a', model='model-' + name, role='EXEC-E2',
                    ok=True, credit_multiplier=0.0, now_ts=NOW,
                    slice_id='slice-shared', project_id=name)
            global_cfg = Path(tmp) / 'isolated-global.json'
            global_cfg.write_text(
                json.dumps({'schema': 'user-global-config/1'}), encoding='utf-8')
            root_a = roots['proj-a']
            with mock.patch(
                    'synodx.policy.config.layered_config_manager.default_global_config_path',
                    return_value=global_cfg):
                dashboard_report = build_execution_cost_report(
                    root_a, now_ts=NOW, since_ts=NOW - 1,
                    slice_id='slice-shared', project_id='proj-a')
                code, stdout = self._execute(
                    '--report', '--format', 'json', '--project-root', str(root_a),
                    '--slice-id', 'slice-shared', '--since-ts', str(NOW - 1))
                report = json.loads(stdout)
                code_plain, stdout_plain = self._execute(
                    '--json', '--project-root', str(root_a),
                    '--slice-id', 'slice-shared', '--since-ts', str(NOW - 1))
                plain = json.loads(stdout_plain)
            self.assertEqual(code, 0)
            self.assertEqual(code_plain, 0)
            self.assertEqual(report['record_count'], 1)
            self.assertEqual(dashboard_report['record_count'], 1)
            self.assertEqual(report['cost_summary'], dashboard_report['cost_summary'])
            self.assertEqual(plain['overall']['attempts'], 1)
            self.assertEqual(
                plain['overall']['attempts'],
                build_execution_cost_report(
                    root_a, now_ts=NOW, since_ts=NOW - 1,
                    slice_id='slice-shared', project_id='proj-a')['record_count'])


class PayloadTooLargeDrainTests(unittest.TestCase):
    def test_send_payload_too_large_half_closes_and_drains(self):
        handler = object.__new__(dashboard_server._DashboardHandler)
        handler.connection = mock.Mock()
        handler.wfile = mock.Mock()
        handler.rfile = mock.Mock()
        handler.rfile.read1.side_effect = [b'x' * 100, b'']
        handler._write_response = mock.Mock()

        handler._send_payload_too_large('payload_too_large')

        handler._write_response.assert_called_once_with(
            413, {'error': 'payload_too_large'})
        handler.wfile.flush.assert_called_once_with()
        handler.connection.shutdown.assert_called_once_with(socket.SHUT_WR)
        self.assertTrue(handler._post_body_read)

    def test_drain_unread_body_skips_oversized_body_read(self):
        handler = object.__new__(dashboard_server._DashboardHandler)
        handler.headers = {'Content-Length': str(dashboard_server.MAX_JSON_BODY_BYTES + 1)}
        handler.rfile = mock.Mock()
        handler._drain_unread_body()
        handler.rfile.read.assert_not_called()
        handler.rfile.read1.assert_not_called()
        self.assertTrue(handler._post_body_read)

    def test_send_413_delegates_to_payload_too_large(self):
        handler = object.__new__(dashboard_server._DashboardHandler)
        handler._send_payload_too_large = mock.Mock()
        handler._send(413, {'error': 'custom_too_large'})
        handler._send_payload_too_large.assert_called_once_with('custom_too_large')


class ExecutionTelemetryForwardingTests(unittest.TestCase):
    def test_exec_telemetry_forwards_cost_source_and_policy_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = argparse.Namespace(
                no_record_usage=False, anchor_id=None, slice_id='s1')
            seat = {'role': 'EXEC-E1', 'pool': 'pool-a', 'model': 'm',
                    'family': 'fam-a'}
            dc._record_attempt_post(
                args, root, seat, {'semantic_state': 'ok', 'duration_ms': 5},
                current_role='EXEC-E1',
                plan={'classification': {'complexity': 'simple'},
                      'initial_roles': ['EXEC-E1']},
                dispatch_id='dsp-test', attempt_index=1, finish_ts=NOW,
                cost_estimate={'cost_source': 'pricing_table', 'cost_usd': 0.1},
                project_id='proj', policy_digest='digest-exec')
            records, corrupt = load_dispatch_telemetry(root)
            self.assertEqual((len(records), corrupt), (1, 0))
            row = records[0]
            self.assertEqual(row['cost_source'], 'pricing_table')
            self.assertEqual(row['policy_digest'], 'digest-exec')


class AllocateCliOptionsForwardingTests(unittest.TestCase):
    @staticmethod
    def _args():
        return argparse.Namespace(pool_weights=None, pool_limits=None)

    @staticmethod
    def _profile(pool, model, family):
        return {
            'profile_id': f'{pool}:{model}', 'runtime_id': 'runtime',
            'model_id': model,
            'permission_set_id': 'verified_isolated_worktree_write',
            'origin_family': family, 'backend_pool_id': pool,
            'tier': 'tier_e1', 'evidence_tier': 'verified_isolated_write',
            'handshake_passed': True, 'available': True,
            'quota_exhausted': False, 'expires_at': 2000,
            'credit_multiplier': 0.2,
        }

    def _allocate(self, view, policy, profiles=None):
        profiles = profiles or [
            self._profile('pool-a', 'm-a', 'fam-a'),
            self._profile('pool-b', 'm-b', 'fam-b'),
        ]
        selection = apply_user_selection_policy(profiles, policy)
        options = cli_commands._allocate_options(
            self._args(), view, ('REVIEW-1',), selection)
        result = allocate_diverse_topology(
            selection['selected_profiles'], exec_roles=('EXEC-E1',),
            audit_roles=(), now_ts=0, max_credit_multiplier=1.0, **options)
        return options, result

    def test_allocate_options_forward_role_acl_and_balance_mode(self):
        view = {'effective': {
            'pool_allowed_roles': {'pool-a': ['REVIEW-1']},
            'cost_balance_mode': 'free_first_weighted',
        }}
        options = cli_commands._allocate_options(self._args(), view, ('REVIEW-1',), None)
        self.assertEqual(options['pool_allowed_roles'], {'pool-a': ['REVIEW-1']})
        self.assertEqual(options['cost_balance_mode'], 'free_first_weighted')

    def test_allocate_options_selection_values_override_effective(self):
        view = {'effective': {
            'pool_allowed_roles': {'pool-a': ['REVIEW-1']},
            'cost_balance_mode': 'free_first_weighted',
        }}
        selection = {
            'pool_usage_weights': {}, 'audit_role_min_rank': {},
            'pool_gate_policy': {},
            'pool_allowed_roles': {'pool-b': ['EXEC-E3']},
            'cost_balance_mode': 'cost_first',
        }
        options = cli_commands._allocate_options(
            self._args(), view, ('REVIEW-1',), selection)
        self.assertEqual(options['pool_allowed_roles'], {'pool-b': ['EXEC-E3']})
        self.assertEqual(options['cost_balance_mode'], 'cost_first')

    def test_selection_policy_pool_allowed_roles_reaches_allocator(self):
        view = {'effective': {
            'pool_usage_weights': {'pool-a': 9.0, 'pool-b': 1.0},
            'cost_balance_mode': 'weighted_then_cost',
        }}
        policy = {'pool_allowed_roles': {'pool-a': ['REVIEW-1']}}
        options, result = self._allocate(view, policy)
        self.assertEqual(options['pool_allowed_roles'], {'pool-a': ['REVIEW-1']})
        self.assertEqual(
            result['exec_assignments']['EXEC-E1']['backend_pool_id'], 'pool-b')
        self.assertEqual(
            result['selection_diagnostics']['pool_allowed_roles'],
            {'pool-a': ['REVIEW-1']})

    def test_selection_policy_balance_mode_is_not_overridden_by_layered_config(self):
        profiles = [
            self._profile('pool-a', 'm-a', 'fam-a'),
            self._profile('pool-b', 'm-b', 'fam-b'),
        ]
        for layered, explicit in (
            ('free_first_weighted', 'cost_first'),
            ('cost_first', 'free_first_weighted'),
        ):
            with self.subTest(layered=layered, explicit=explicit):
                view = {'effective': {'cost_balance_mode': layered}}
                options, result = self._allocate(
                    view, {'cost_balance_mode': explicit}, profiles)
                self.assertEqual(options['cost_balance_mode'], explicit)
                self.assertEqual(
                    result['selection_diagnostics']['cost_balance_mode'], explicit)

    def test_selection_policy_without_fields_inherits_layered_config(self):
        view = {'effective': {
            'pool_allowed_roles': {'pool-a': ['REVIEW-1']},
            'cost_balance_mode': 'free_first_weighted',
            'pool_usage_weights': {'pool-a': 1.0, 'pool-b': 1.0},
        }}
        options, result = self._allocate(view, {})
        self.assertEqual(options['pool_allowed_roles'], {'pool-a': ['REVIEW-1']})
        self.assertEqual(options['cost_balance_mode'], 'free_first_weighted')
        diagnostics = result['selection_diagnostics']
        self.assertEqual(diagnostics['pool_allowed_roles'], {'pool-a': ['REVIEW-1']})
        self.assertEqual(diagnostics['cost_balance_mode'], 'free_first_weighted')

    def test_selection_role_model_bindings_override_free_model(self):
        view = {'effective': {'cost_balance_mode': 'free_first_weighted'}}
        profiles = [
            {**self._profile('pool-a', 'paid', 'fam-a'),
             'credit_multiplier': 0.2},
            {**self._profile('pool-b', 'free', 'fam-b'),
             'credit_multiplier': 0.0},
        ]
        policy = {
            'cost_balance_mode': 'free_first_weighted',
            'role_model_bindings': {'EXEC-E1': 'model:paid'},
        }
        options, result = self._allocate(view, policy, profiles)
        self.assertEqual(
            options['role_model_bindings'], {'EXEC-E1': 'model:paid'})
        assignment = result['exec_assignments']['EXEC-E1']
        self.assertEqual(assignment['model_id'], 'paid')
        self.assertEqual(assignment['backend_pool_id'], 'pool-a')

    def test_allocate_role_model_bindings_inherit_layered_config(self):
        view = {'effective': {
            'role_model_bindings': {'EXEC-E1': 'model:paid'}}}
        options = cli_commands._allocate_options(
            self._args(), view, ('REVIEW-1',), None)
        self.assertEqual(
            options['role_model_bindings'], {'EXEC-E1': 'model:paid'})

    @staticmethod
    def _audit_profile(pool, model, family):
        return {
            'profile_id': f'{pool}:{model}', 'runtime_id': 'runtime',
            'model_id': model,
            'permission_set_id': 'readonly_zero_shell_zero_write',
            'origin_family': family, 'backend_pool_id': pool,
            'tier': 'tier_s', 'evidence_tier': 'verified_readonly_invocation',
            'handshake_passed': True, 'available': True,
            'quota_exhausted': False, 'expires_at': 2000,
            'credit_multiplier': 0.2,
        }

    def test_selection_policy_without_audit_tiers_keeps_layered_tier_s1_floor(self):
        view = {'effective': {
            'audit_role_min_tiers': {'REVIEW-1': 'tier_s1'},
            'pool_usage_weights': {'pool-a': 1.0},
        }}
        profiles = [self._audit_profile('pool-a', 'm-a', 'fam-a')]
        for policy in (
            {'cost_balance_mode': 'free_first_weighted'},
            {'pool_allowed_roles': {'pool-a': ['REVIEW-1']}},
        ):
            with self.subTest(policy=policy):
                selection = apply_user_selection_policy(
                    profiles, policy, audit_roles=('REVIEW-1',))
                self.assertEqual(
                    selection['audit_role_min_rank']['REVIEW-1'], 2)
                options = cli_commands._allocate_options(
                    self._args(), view, ('REVIEW-1',), selection,
                    effective_policy=policy)
                self.assertEqual(
                    options['audit_role_min_rank'], {'REVIEW-1': 3})
                with self.assertRaises(AllocationHoldError):
                    allocate_diverse_topology(
                        selection['selected_profiles'], exec_roles=(),
                        audit_roles=('REVIEW-1',), now_ts=0,
                        max_credit_multiplier=1.0, **options)


class DiscoverSelectionForwardingTests(unittest.TestCase):
    @staticmethod
    def _profile(pool, model, family):
        return AllocateCliOptionsForwardingTests._profile(
            pool, model, family)

    def test_selection_options_forward_only_effective_fields(self):
        profiles = [
            self._profile('pool-a', 'm-a', 'fam-a'),
            self._profile('pool-b', 'm-b', 'fam-b'),
        ]
        empty = apply_user_selection_policy(profiles, {})
        options = cli_commands._selection_options(empty)
        self.assertNotIn('pool_allowed_roles', options)
        self.assertNotIn('cost_balance_mode', options)
        explicit_default = apply_user_selection_policy(
            profiles, {'cost_balance_mode': 'weighted_then_cost'})
        options = cli_commands._selection_options(explicit_default)
        self.assertEqual(options['cost_balance_mode'], 'weighted_then_cost')

    def test_discover_readiness_uses_pool_acl_and_balance_mode(self):
        profiles = [
            self._profile('pool-a', 'm-a', 'fam-a'),
            self._profile('pool-b', 'm-b', 'fam-b'),
        ]
        policy = {
            'pool_allowed_roles': {'pool-a': ['REVIEW-1']},
            'cost_balance_mode': 'free_first_weighted',
        }
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / 'policy.json'
            policy_path.write_text(json.dumps(policy), encoding='utf-8')
            args = argparse.Namespace(
                selection_policy=policy_path, enable_pool=[], disable_pool=[],
                enforce_pool_gates_override=None,
                default_pool_enabled_override=None,
                pool_limits=None, output=None, exec_roles='EXEC-E1',
                audit_roles='', now_ts=0)
            output = io.StringIO()
            with mock.patch.object(
                    cli_commands, '_discover_snapshot',
                    return_value={'dispatchable_profiles': profiles}):
                with contextlib.redirect_stdout(output):
                    code = cli_commands._discover(args)
        self.assertEqual(code, 0)
        readiness = json.loads(output.getvalue())['readiness']
        allocation = readiness['sample_allocation']
        self.assertEqual(
            allocation['exec_assignments']['EXEC-E1']['backend_pool_id'],
            'pool-b')
        diagnostics = allocation['selection_diagnostics']
        self.assertEqual(
            diagnostics['pool_allowed_roles'],
            {'pool-a': ['REVIEW-1']})
        self.assertEqual(
            diagnostics['cost_balance_mode'], 'free_first_weighted')

    def test_discover_readiness_honors_explicit_role_model_bindings(self):
        profiles = [
            {**self._profile('pool-a', 'paid', 'fam-a'),
             'credit_multiplier': 0.2},
            {**self._profile('pool-b', 'free', 'fam-b'),
             'credit_multiplier': 0.0},
        ]
        policy = {
            'cost_balance_mode': 'free_first_weighted',
            'role_model_bindings': {'EXEC-E1': 'model:paid'},
        }
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / 'policy.json'
            policy_path.write_text(json.dumps(policy), encoding='utf-8')
            args = argparse.Namespace(
                selection_policy=policy_path, enable_pool=[], disable_pool=[],
                enforce_pool_gates_override=None,
                default_pool_enabled_override=None,
                pool_limits=None, output=None, exec_roles='EXEC-E1',
                audit_roles='', now_ts=0)
            output = io.StringIO()
            with mock.patch.object(
                    cli_commands, '_discover_snapshot',
                    return_value={'dispatchable_profiles': profiles}):
                with contextlib.redirect_stdout(output):
                    code = cli_commands._discover(args)
        self.assertEqual(code, 0)
        readiness = json.loads(output.getvalue())['readiness']
        assignment = readiness['sample_allocation'][
            'exec_assignments']['EXEC-E1']
        self.assertEqual(assignment['model_id'], 'paid')
        self.assertEqual(assignment['backend_pool_id'], 'pool-a')


class TelemetryOptionalFieldCompatibilityTests(unittest.TestCase):
    def test_optional_fields_omitted_when_absent_or_none(self):
        optional = ('audit_verdict', 'slice_id', 'cost_source', 'policy_digest')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records = [
                record_dispatch_telemetry(
                    root, pool='p', model='m', role='EXEC-E2', ok=True,
                    credit_multiplier=0.0, now_ts=NOW),
                record_dispatch_telemetry(
                    root, pool='p', model='m', role='EXEC-E2', ok=True,
                    credit_multiplier=0.0, now_ts=NOW,
                    audit_verdict=None, slice_id=None, cost_source=None,
                    policy_digest=None),
            ]
            for record in records:
                self.assertEqual(record['schema'], 'dispatch-telemetry-record/1')
                for key in optional:
                    self.assertNotIn(key, record)
            loaded, corrupt = load_dispatch_telemetry(root)
            self.assertEqual((len(loaded), corrupt), (2, 0))


class FrozenPricingAndUsdQuotaTests(unittest.TestCase):
    """STAT-03: execution/audit freeze one catalog read and charge a USD ledger."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = resolve_project_runtime_dir(self.root)
        self.global_cfg = self.root / 'isolated-global' / 'user-config.json'
        self.global_cfg.parent.mkdir(parents=True, exist_ok=True)
        self.global_cfg.write_text('{}', encoding='utf-8')
        self.config_view = {'effective': {}, 'global_path': str(self.global_cfg)}
        self.seat = {'pool': 'pool-a', 'model': 'model-x',
                     'role': 'EXEC-E2', 'family': 'fam-a'}
        self.args = argparse.Namespace(no_record_usage=False, now_ts=NOW)

    @staticmethod
    def _catalog_bytes(multiplier: float) -> bytes:
        return json.dumps({
            'schema': PRICING_CATALOG_SCHEMA, 'catalog_version': 'v1',
            'entries': {'pool-a:model-x': {
                'input_per_1m_usd': 1.0 * multiplier,
                'output_per_1m_usd': 2.0 * multiplier,
            }},
        }).encode('utf-8')

    @staticmethod
    def _usage() -> dict:
        return extract_runtime_token_usage(_USAGE_STDOUT)

    @staticmethod
    def _period() -> str:
        return time.strftime('%Y-%m', time.gmtime(NOW))

    def _read_ledger(self):
        path = self.runtime / 'cost-quota-ledger.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None

    def _setup(self, *, multiplier=1.0, prior_price=None, corrupt=False):
        self.runtime.mkdir(parents=True, exist_ok=True)
        (self.runtime / 'cost-quota-policy.json').write_text(json.dumps({
            'schema': 'cost-quota-policy/1',
            'model_pricing_table': {},
            'pool_quota_policies': {'pool-a': {
                'period_limit': 100.0, 'period_unit': 'usd',
                'reserve_flagship_threshold': 0.1, 'account_id': 'acct-usd',
            }},
        }), encoding='utf-8')
        catalog = self.runtime / 'pricing-catalog.json'
        if corrupt:
            catalog.write_text('{corrupt', encoding='utf-8')
        else:
            catalog.write_bytes(self._catalog_bytes(multiplier))
        if prior_price is not None:
            (self.root / 'public-prior.json').write_text(json.dumps({
                'schema': PUBLIC_PRIOR_SCHEMA, 'prior_version': 'v1',
                'published_at': '2026-12-23T00:00:00Z',
                'source_url': 'https://example.com/prior',
                'entries': {'pool-a:model-x': {'pricing': prior_price}},
            }), encoding='utf-8')
            self.config_view['effective'] = {'public_prior_path': 'public-prior.json'}
        return self.config_view

    def _charge(self, bundle, *, dispatch_id='d-exec', attempt_index=1,
                cost_estimate=None, args=None):
        dc._maybe_record_quota(
            self.root, self.args if args is None else args, bundle, self.seat,
            None, 'EXEC-E2', dispatch_id, attempt_index, NOW,
            self._usage(), cost_estimate or {})
        return self._read_ledger()

    def _emit_exec(self, bundle, *, attempt_index, ok, args=None):
        usage = self._usage()
        estimate = dc._estimate_attempt_cost(usage, self.seat, bundle)
        exec_args = self.args if args is None else args
        exec_args.anchor_id = None
        exec_args.slice_id = 's1'
        exec_block = {
            'semantic_state': 'ok' if ok else 'failed',
            'duration_ms': 12,
            'error_code': None if ok else 'failover_error',
        }
        dc._record_attempt_post(
            exec_args, self.root, self.seat, exec_block,
            current_role='EXEC-E2',
            plan={'classification': {'complexity': 'simple'},
                  'initial_roles': ['EXEC-E2']},
            dispatch_id='d-exec', attempt_index=attempt_index, finish_ts=NOW,
            token_usage=usage, cost_estimate=estimate,
            project_id='proj-test', policy_bundle=bundle,
            record_cooldown=False, task_terminal=True)
        return estimate

    def _emit_audit(self, bundle, *, attempt_index, ok, verdict, args=None):
        usage = self._usage()
        estimate = dc._estimate_attempt_cost(usage, self.seat, bundle)
        dc._audit_emit_telemetry(
            self.args if args is None else args, self.root,
            {**_AUDIT_FIELDS, 'pool': 'pool-a', 'model': 'model-x'},
            'fam-a', 'dig', NOW, ok=ok,
            semantic_state='ok' if ok else 'failed',
            error_code=None if ok else 'failover_error',
            timed_out=False, duration_ms=12, audit_verdict=verdict,
            token_usage=usage, cost_estimate=estimate,
            credit_multiplier=0.0, credit_source=None,
            dispatch_id='d-audit', attempt_index=attempt_index,
            pricing_bundle=bundle)
        return estimate

    def test_execution_freezes_catalog_digest_and_charges_usd_ledger_idempotently(self):
        self._setup()
        bundle, _low = dc._load_policy_context(self.root, self.config_view)
        self.assertEqual(bundle['policy']['model_pricing_table'], {})
        self.assertEqual(bundle['pricing_catalog_status'], 'loaded')
        self.assertRegex(bundle['pricing_catalog_digest'], r'^[0-9a-f]{64}$')
        (self.runtime / 'pricing-catalog.json').write_bytes(self._catalog_bytes(100.0))
        first = self._emit_exec(bundle, attempt_index=1, ok=False)
        second_attempt = self._emit_exec(bundle, attempt_index=2, ok=True)
        self.assertEqual(
            (first['cost_source'], first['cost_usd']),
            ('pricing_table', 0.0002))
        self.assertEqual(
            (second_attempt['cost_source'], second_attempt['cost_usd']),
            ('pricing_table', 0.0002))
        records, corrupt = load_dispatch_telemetry(self.root)
        self.assertEqual((len(records), corrupt), (2, 0))
        for row in records:
            self.assertEqual(row['cost_source'], 'pricing_table')
            self.assertEqual(row['cost_estimate']['cost_usd'], 0.0002)
        ledger = self._read_ledger()
        bucket = ledger['buckets']['pool-a']['acct-usd'][self._period()]
        self.assertEqual(len(ledger['records']), 2)
        self.assertEqual(bucket['consumed'], 0.0004)
        self._emit_exec(bundle, attempt_index=2, ok=True)
        self.assertEqual(len(self._read_ledger()['records']), 2)
        no_usage = argparse.Namespace(no_record_usage=True, now_ts=NOW)
        self._emit_exec(bundle, attempt_index=3, ok=True, args=no_usage)
        self.assertEqual(len(self._read_ledger()['records']), 2)
        self.assertEqual(len(load_dispatch_telemetry(self.root)[0]), 2)

    def test_midrun_catalog_mutation_does_not_change_frozen_attempt_price(self):
        self._setup()
        bundle, _ = dc._load_policy_context(self.root, self.config_view)
        digest = bundle['pricing_catalog_digest']
        frozen = dc._estimate_attempt_cost(self._usage(), self.seat, bundle)
        (self.runtime / 'pricing-catalog.json').write_bytes(self._catalog_bytes(100.0))
        self.assertEqual(dc._estimate_attempt_cost(self._usage(), self.seat, bundle), frozen)
        self.assertEqual(bundle['pricing_catalog_digest'], digest)
        fresh, _ = dc._load_policy_context(self.root, self.config_view)
        self.assertNotEqual(fresh['pricing_catalog_digest'], digest)
        self.assertEqual(
            dc._estimate_attempt_cost(self._usage(), self.seat, fresh)['cost_usd'],
            0.02)
        self.assertEqual(len(self._charge(bundle, cost_estimate=frozen)['records']), 1)

    def test_audit_freezes_catalog_across_failover_attempts_and_charges_ledger(self):
        self._setup(prior_price={'input_per_1m_usd': 9.0, 'output_per_1m_usd': 9.0})
        bundle = dc._audit_pricing_bundle(self.root, self.config_view)
        self.assertEqual(bundle['pricing_catalog_status'], 'loaded')
        self.assertRegex(bundle['pricing_catalog_digest'], r'^[0-9a-f]{64}$')
        usage = self._usage()
        estimate = dc._estimate_attempt_cost(usage, self.seat, bundle)
        self.assertEqual((estimate['cost_source'], estimate['cost_usd']),
                         ('pricing_table', 0.0002))
        (self.runtime / 'pricing-catalog.json').write_bytes(self._catalog_bytes(100.0))
        self.assertEqual(
            dc._estimate_attempt_cost(usage, self.seat, bundle)['cost_usd'], 0.0002)
        for attempt_index, ok, verdict in ((1, False, None), (2, True, 'PASS')):
            frozen = self._emit_audit(
                bundle, attempt_index=attempt_index, ok=ok, verdict=verdict)
            self.assertEqual(frozen['cost_usd'], 0.0002)
        records, corrupt = load_dispatch_telemetry(self.root)
        self.assertEqual((len(records), corrupt), (2, 0))
        self.assertEqual(
            [(row['attempt_index'], row['ok'], row.get('audit_verdict'))
             for row in records],
            [(1, False, None), (2, True, 'PASS')])
        for row in records:
            self.assertEqual(row['cost_source'], 'pricing_table')
            self.assertEqual(row['cost_estimate']['cost_usd'], 0.0002)
        ledger = self._read_ledger()
        self.assertEqual(len(ledger['records']), 2)
        self.assertEqual(
            ledger['buckets']['pool-a']['acct-usd'][self._period()]['consumed'],
            0.0004)
        self._emit_audit(bundle, attempt_index=2, ok=True, verdict='PASS')
        self.assertEqual(len(self._read_ledger()['records']), 2)
        self.assertEqual(len(load_dispatch_telemetry(self.root)[0]), 2)
        no_usage = argparse.Namespace(no_record_usage=True, now_ts=NOW)
        self._emit_audit(bundle, attempt_index=3, ok=True, verdict='PASS',
                         args=no_usage)
        self.assertEqual(len(self._read_ledger()['records']), 2)
        self.assertEqual(len(load_dispatch_telemetry(self.root)[0]), 2)

    def test_corrupt_catalog_with_available_prior_never_falls_back_silently(self):
        self._setup(corrupt=True, prior_price={
            'input_per_1m_usd': 1.0, 'output_per_1m_usd': 2.0})
        bundles = (
            dc._load_policy_context(self.root, self.config_view)[0],
            dc._audit_pricing_bundle(self.root, self.config_view),
        )
        for label, bundle in zip(('exec', 'audit'), bundles):
            with self.subTest(bundle=label):
                self.assertEqual(bundle['pricing_catalog_status'], 'load_error')
                self.assertFalse(bundle['allow_prior_fallback'])
                self.assertIsNone(bundle['pricing_catalog_digest'])
                estimate = dc._estimate_attempt_cost(
                    self._usage(), self.seat, bundle)
                self.assertEqual(estimate['cost_source'], 'unknown')
                self.assertIsNone(estimate['cost_usd'])
        self._emit_exec(bundles[0], attempt_index=1, ok=False)
        self._emit_audit(bundles[1], attempt_index=1, ok=True, verdict='PASS')
        self.assertIsNone(self._read_ledger())
        records, _ = load_dispatch_telemetry(self.root)
        self.assertEqual(len(records), 2)
        self.assertTrue(all(row['cost_estimate']['cost_source'] == 'unknown'
                            for row in records))
        self.assertIsNone(self._charge(bundles[0]))

    def test_no_record_usage_keeps_zero_usd_ledger(self):
        self._setup()
        bundle, _ = dc._load_policy_context(self.root, self.config_view)
        estimate = dc._estimate_attempt_cost(self._usage(), self.seat, bundle)
        no_usage = argparse.Namespace(no_record_usage=True, now_ts=NOW)
        self.assertIsNone(
            self._charge(bundle, cost_estimate=estimate, args=no_usage))


if __name__ == '__main__':
    unittest.main()
