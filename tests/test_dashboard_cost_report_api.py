"""WP-A2: cost-report API filters, permission matrix, public_prior and GC redaction."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synodx.interfaces.dashboard import dashboard_control_center_routes as routes
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_gc_health_projection
from synodx.interfaces.dashboard.dashboard_viewer_redaction import is_viewer_role, redact_cost_report_for_viewer, redact_gc_health_for_viewer, redact_runtime_lifecycle_for_viewer, redact_snapshot_for_viewer, redact_sse_envelope_for_viewer

ZERO_LEAK_SENTINELS = (
    'pool-costrpt-sentinel', 'model-costrpt-sentinel',
    '98.7654321', '776655',
    'prior-url-sentinel', 'prior-sha-sentinel', 'prior-version-sentinel',
    'policy-path-sentinel', 'resumable-path-sentinel', 'project-root-sentinel',
)
STRATA_KEYS = ('free_exec', 'paid_exec', 'audit')


class _Handler:
    def __init__(self, root):
        self.server = SimpleNamespace(server_port=8765, state={
            'root': root, 'registry_path': root / 'registry.json'})
        self.responses = []

    def _resolve_target(self, selector):
        return self.server.state['root'], None, {}, {}

    def _json(self, status, payload):
        self.responses.append((status, payload))

    def _drain_unread_body(self):
        pass


class _Base(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'project-root-sentinel'
        self.root.mkdir()
        self.handler = _Handler(self.root)
        self.config = {'effective': {'project_id': 'sample', 'pool_gates': {}},
                       'provenance': {}}
        self.obs = {
            'cost_summary': {}, 'pool_quotas': {}, 'roster_drift_alerts': [],
            'token_summary': {}, 'public_prior': {},
            'cost_quota_policy_source': 'project_runtime',
            'cost_quota_policy_digest': 'digest',
        }

    def _route(self, path, query, role='owner'):
        with patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'load_effective_config', return_value=self.config), \
             patch.object(routes, '_read_actor_role', return_value=role):
            handled = routes.handle_control_center_get(self.handler, path, query, None)
        self.assertTrue(handled)
        return self.handler.responses[-1]

    def _assert_no_leak(self, raw, context):
        for sentinel in ZERO_LEAK_SENTINELS:
            self.assertNotIn(sentinel, raw, (context, sentinel))

    @staticmethod
    def _report():
        return {
            'schema': 'execution-cost-report/1', 'generated_at': 1,
            'since_ts': 100, 'slice_id': 'slice-a', 'window_days': 7,
            'record_count': 2,
            'config': {'public_prior_loaded': True, 'public_prior_status': 'loaded',
                       'enabled_pools': ['pool-costrpt-sentinel']},
            'cost_summary': {'total_calls': 2, 'known_cost_usd': 98.7654321,
                             'free_call_ratio': 0.5,
                             'tokens': {'input_tokens': 776655}},
            'strata': {
                'free_exec': {'calls': 1, 'pool': 'pool-costrpt-sentinel',
                              'model_id': 'model-costrpt-sentinel',
                              'cost_usd': 98.7654321, 'input_tokens': 776655},
                'paid_exec': {'calls': 1, 'pool': 'pool-costrpt-sentinel',
                              'model_id': 'model-costrpt-sentinel',
                              'cost_usd': 98.7654321},
                'audit': {'calls': 0},
                'secret_stratum': {'calls': 99},
            },
            'audit_verdicts': {'PASS': 1}, 'runtime_failures': {},
            'audit_rejections': 0,
            'by_seat': [{'pool': 'pool-costrpt-sentinel',
                         'model_id': 'model-costrpt-sentinel',
                         'cost_usd': 98.7654321, 'input_tokens': 776655}],
        }


class FilterConsistencyTests(_Base):
    def test_parse_filters_valid_and_invalid(self):
        good = {'days': ['7'], 'since_ts': ['1700000100'],
                'slice_id': ['slice-a'], 'source_kind': ['mobile_turn']}
        self.assertEqual(routes._parse_analytics_filters(good), {
            'days': 7, 'since_ts': 1700000100, 'slice_id': 'slice-a',
            'source_kind': 'mobile_turn'})
        self.assertEqual(
            routes._parse_analytics_filters({})['source_kind'], 'all')
        for bad in ({'days': ['0']}, {'days': ['366']}, {'days': ['abc']},
                    {'days': ['true']}, {'since_ts': ['-1']},
                    {'since_ts': ['abc']}, {'source_kind': ['bogus']}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                routes._parse_analytics_filters(bad)

    def test_both_routes_apply_identical_filters(self):
        writes = []

        def fake_write(root, path, filters):
            writes.append(dict(filters))
            path.write_text('', encoding='utf-8')

        def fake_build(_root, **_kwargs):
            return {'overall': {}, 'strata': {}, 'cost_summary': {}}

        def fake_obs(*_args, **_kwargs):
            return dict(self.obs)

        query = {'days': ['7'], 'since_ts': ['1700000100'],
                 'slice_id': ['slice-a'], 'source_kind': ['mobile_turn']}
        with patch.object(routes, '_write_filtered_telemetry', side_effect=fake_write), \
             patch.object(routes, 'build_execution_cost_report', side_effect=fake_build), \
             patch.object(routes, 'summarize_dispatch_analytics', side_effect=fake_build), \
             patch.object(routes, '_observability_for_filters', side_effect=fake_obs):
            cost_status, cost_body = self._route(
                '/api/v1/control-center/cost-report', query)
            analytics_status, analytics_body = self._route(
                '/api/v1/control-center/analytics', query)
        self.assertEqual((cost_status, analytics_status), (200, 200))
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0], writes[1])
        self.assertEqual(writes[0], {
            'days': 7, 'since_ts': 1700000100, 'slice_id': 'slice-a',
            'source_kind': 'mobile_turn'})
        self.assertEqual(cost_body['source_kind'], 'mobile_turn')
        self.assertEqual(analytics_body['source_kind'], 'mobile_turn')
        self.assertEqual(analytics_body['slice_id'], 'slice-a')
        self.assertEqual(analytics_body['since_ts'], 1700000100)

    def test_invalid_filters_return_http_400(self):
        with patch.object(routes, 'authorize_read', return_value=True):
            for path in ('/api/v1/control-center/cost-report',
                         '/api/v1/control-center/analytics'):
                for bad in ({'days': ['0']}, {'since_ts': ['-2']},
                            {'source_kind': ['unknown']}):
                    with self.subTest(path=path, bad=bad):
                        handled = routes.handle_control_center_get(
                            self.handler, path, bad, None)
                        self.assertTrue(handled)
                        status, body = self.handler.responses[-1]
                        self.assertEqual(status, 400)
                        self.assertIn('error', body)

    def test_strict_public_prior_passed_false_when_supported(self):
        seen = {}

        def fake_report(_root, *, strict_public_prior, **_kwargs):
            seen['strict'] = strict_public_prior
            return {'strata': {}, 'cost_summary': {}}

        with patch.object(routes, 'build_execution_cost_report', fake_report), \
             patch.object(routes, '_observability_for_filters',
                          return_value=dict(self.obs)):
            self._route('/api/v1/control-center/cost-report', {'days': ['7']})
        self.assertIs(seen['strict'], False)


class PermissionMatrixTests(_Base):
    def test_owner_and_operator_see_full_report(self):
        report = self._report()
        for role in ('owner', 'operator'):
            with self.subTest(role=role), \
                 patch.object(routes, 'build_execution_cost_report', return_value=report), \
                 patch.object(routes, '_observability_for_filters',
                              return_value=dict(self.obs)):
                status, body = self._route(
                    '/api/v1/control-center/cost-report', {}, role=role)
            self.assertEqual(status, 200)
            raw = json.dumps(body)
            self.assertIn('pool-costrpt-sentinel', raw)
            self.assertIn('model-costrpt-sentinel', raw)
            self.assertIn('98.7654321', raw)

    def test_viewer_cost_report_and_analytics_are_leak_free(self):
        report = self._report()
        analytics = {'overall': {'attempts': 2}, 'by_pool': [
            {'pool': 'pool-costrpt-sentinel', 'cost_usd': 98.7654321}],
            'by_model': [{'model': 'model-costrpt-sentinel',
                          'input_tokens': 776655}]}
        with patch.object(routes, 'build_execution_cost_report', return_value=report), \
             patch.object(routes, 'summarize_dispatch_analytics', return_value=analytics), \
             patch.object(routes, '_observability_for_filters',
                          return_value=dict(self.obs)):
            cost_status, cost_body = self._route(
                '/api/v1/control-center/cost-report', {}, role='viewer')
            analytics_status, analytics_body = self._route(
                '/api/v1/control-center/analytics', {}, role='viewer')
        self.assertEqual((cost_status, analytics_status), (200, 200))
        self._assert_no_leak(json.dumps(cost_body), 'viewer-cost-report')
        self._assert_no_leak(json.dumps(analytics_body), 'viewer-analytics')
        self.assertEqual(tuple(cost_body['strata']), STRATA_KEYS)
        self.assertEqual(cost_body['by_seat'], [])
        self.assertEqual(analytics_body['by_pool'], [])
        self.assertEqual(analytics_body['by_model'], [])

    def test_viewer_role_detection(self):
        self.assertTrue(is_viewer_role(' viewer '))
        self.assertFalse(is_viewer_role('operator'))
        self.assertFalse(is_viewer_role('owner'))


class PublicPriorStateTests(_Base):
    def _run(self, prior, *, report=None, side_effect=None, role='owner'):
        obs = dict(self.obs)
        obs['public_prior'] = prior
        with patch.object(routes, '_observability_for_filters', return_value=obs), \
             patch.object(routes, 'build_execution_cost_report',
                          return_value=report or self._report(),
                          side_effect=side_effect):
            return self._route('/api/v1/control-center/cost-report', {}, role=role)

    def test_loaded_state_keeps_comparisons_for_owner_only(self):
        prior = {'status': 'loaded', 'loaded': True, 'entry_count': 2,
                 'prior_version': 'prior-version-sentinel',
                 'source_url': 'prior-url-sentinel',
                 'prior_sha256': 'prior-sha-sentinel',
                 'comparisons': [{'pool': 'pool-costrpt-sentinel',
                                  'model': 'model-costrpt-sentinel',
                                  'citation_only': True}]}
        status, owner_body = self._run(prior)
        self.assertEqual(status, 200)
        self.assertEqual(owner_body['public_prior']['status'], 'loaded')
        self.assertTrue(owner_body['public_prior']['comparisons'])
        status, viewer_body = self._run(prior, role='viewer')
        self.assertEqual(status, 200)
        self._assert_no_leak(json.dumps(viewer_body), 'viewer-loaded-prior')
        self.assertEqual(viewer_body['config']['public_prior_status'], 'loaded')
        self.assertNotIn('public_prior', viewer_body)

    def test_not_configured_and_load_error_states(self):
        for status_value in ('not_configured', 'load_error'):
            with self.subTest(status=status_value):
                prior = {'status': status_value, 'loaded': False,
                         'entry_count': 0, 'error_code': None if status_value ==
                         'not_configured' else 'public_prior_load_error'}
                status, body = self._run(prior)
                self.assertEqual(status, 200)
                self.assertEqual(body['public_prior']['status'], status_value)

    def test_corrupt_prior_degrades_to_http_200(self):
        from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError

        prior = {'status': 'load_error', 'loaded': False,
                 'error_code': 'public_prior_load_error'}
        status, body = self._run(
            prior, side_effect=CostQuotaPolicyError('prior_corrupt'))
        self.assertEqual(status, 200)
        self.assertEqual(body['cost_summary'], {})
        self.assertEqual(body['strata'], {})
        self.assertEqual(body['public_prior']['status'], 'load_error')


class GcAndPathRedactionTests(_Base):
    def test_unknown_budget_exceeded_preserves_none_counts(self):
        summary = {'resumable_items': [], 'runtime_health': {
            'metrics_status': 'unknown_budget_exceeded',
            'resumable_count': None, 'reclaimable_count': None,
            'reclaimable_bytes': None, 'fast_mode': True,
            'deep_scan_skipped': True}}
        health = build_gc_health_projection(summary)
        self.assertEqual(health['metrics_status'], 'unknown_budget_exceeded')
        self.assertIsNone(health['resumable_count'])
        self.assertIsNone(health['gc_candidate_count'])
        self.assertIsNone(health['reclaimable_bytes'])
        self.assertTrue(health['deep_scan_skipped'])

    def test_gc_health_and_lifecycle_strip_paths(self):
        gc = {'metrics_status': 'complete', 'resumable_count': 1,
              'gc_candidate_count': 0, 'reclaimable_bytes': None,
              'resumable_items': [{'path': 'resumable-path-sentinel'}]}
        safe_gc = redact_gc_health_for_viewer(gc)
        self._assert_no_leak(json.dumps(safe_gc), 'gc-health')
        self.assertEqual(safe_gc['resumable_items'], [])
        lifecycle = {'schema': 'runtime-lifecycle/1',
                     'project_root': 'project-root-sentinel',
                     'policy': {'path': 'policy-path-sentinel'},
                     'runtime_health': {'metrics_status': 'complete',
                                        'reclaimable_count': 0},
                     'resumable_items': [{'path': 'resumable-path-sentinel'}]}
        safe_lifecycle = redact_runtime_lifecycle_for_viewer(lifecycle)
        self._assert_no_leak(json.dumps(safe_lifecycle), 'runtime-lifecycle')
        self.assertEqual(safe_lifecycle['resumable_items'], [])
        self.assertEqual(safe_lifecycle['gc_health']['gc_candidate_count'], 0)

    def test_snapshot_and_sse_strip_gc_and_policy_paths(self):
        snapshot = {'schema': 'dashboard-snapshot/1',
                    'project_root': 'project-root-sentinel',
                    'gc_health': {'resumable_items': [
                        {'path': 'resumable-path-sentinel'}]},
                    'runtime_lifecycle': {
                        'policy': {'path': 'policy-path-sentinel'},
                        'resumable_items': [
                            {'path': 'resumable-path-sentinel'}]}}
        safe_snapshot = redact_snapshot_for_viewer(snapshot)
        self._assert_no_leak(json.dumps(safe_snapshot), 'snapshot')
        self.assertEqual(safe_snapshot['gc_health']['resumable_items'], [])
        envelope = {'cursor_id': 'e:1', 'payload': {
            'project_root': 'project-root-sentinel',
            'gc_health': {'resumable_items': [
                {'path': 'resumable-path-sentinel'}]},
            'runtime_lifecycle': {'policy': {'path': 'policy-path-sentinel'}},
            'safe_field': 'keep-me'}}
        safe_envelope = redact_sse_envelope_for_viewer(envelope)
        self._assert_no_leak(json.dumps(safe_envelope), 'sse-envelope')
        self.assertEqual(safe_envelope['payload']['safe_field'], 'keep-me')


class SafeErrorHandlingTests(_Base):
    """AN-A2-R1-001 / AN-A2-R1-002: no path text leaks, no faked 200 reports."""

    _PATH_EXCEPTION = PermissionError('D:/secret_root/dispatch-telemetry.jsonl')

    def test_safe_error_code_mapping(self):
        self.assertEqual(
            routes._safe_analytics_error_code(
                ValueError('invalid_days'), 'invalid_request'),
            'invalid_days')
        self.assertEqual(
            routes._safe_analytics_error_code(
                PermissionError('D:/secret_root/file.jsonl'), 'telemetry_read_failed'),
            'telemetry_read_failed')
        self.assertEqual(
            routes._safe_analytics_error_code(
                ValueError('D:/secret_root/file.jsonl'), 'invalid_request'),
            'invalid_request')
        clean = ValueError('bad_request')
        clean.code = 'clean.code-1'
        self.assertEqual(
            routes._safe_analytics_error_code(clean, 'invalid_request'),
            'clean.code-1')
        dirty = ValueError('x')
        dirty.code = '../secret/root'
        self.assertEqual(
            routes._safe_analytics_error_code(dirty, 'invalid_request'),
            'invalid_request')

    def _route_with_telemetry_error(self, path, target):
        with patch.object(routes, target, side_effect=self._PATH_EXCEPTION), \
             patch.object(routes, '_observability_for_filters',
                          return_value=dict(self.obs)):
            return self._route(path, {}, role='viewer')

    def test_permission_error_never_leaks_path(self):
        for path, target in (
            ('/api/v1/control-center/analytics', 'summarize_dispatch_analytics'),
            ('/api/v1/control-center/cost-report', 'build_execution_cost_report'),
        ):
            with self.subTest(path=path):
                status, body = self._route_with_telemetry_error(path, target)
                raw = json.dumps(body)
                self.assertIn(status, (400, 500))
                self.assertNotIn('secret_root', raw)
                self.assertNotIn('dispatch-telemetry.jsonl', raw)
                self.assertEqual(body['error'], 'telemetry_read_failed')

    def test_telemetry_permission_error_not_reported_as_prior_load_error(self):
        status, body = self._route_with_telemetry_error(
            '/api/v1/control-center/cost-report', 'build_execution_cost_report')
        self.assertEqual(status, 500)
        for key in ('record_count', 'cost_summary', 'strata', 'config', 'by_seat'):
            self.assertNotIn(key, body)

    def test_cost_quota_policy_error_still_degrades_to_http_200(self):
        from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError

        with patch.object(routes, 'build_execution_cost_report',
                          side_effect=CostQuotaPolicyError('prior_corrupt')), \
             patch.object(routes, '_observability_for_filters',
                          return_value=dict(self.obs)):
            status, body = self._route(
                '/api/v1/control-center/cost-report', {}, role='viewer')
        self.assertEqual(status, 200)
        self.assertEqual(body['record_count'], 0)
        self.assertEqual(body['config']['public_prior_status'], 'load_error')


class NativeCoverageConsistencyTests(_Base):
    """AN-A2-R1-m2: real telemetry, no mocks, both endpoints agree on coverage."""

    def _write_telemetry(self, rows):
        import time

        state_dir = self.root / '.synodx'
        state_dir.mkdir(exist_ok=True)
        path = state_dir / 'dispatch-telemetry.jsonl'
        stamp = int(time.time())
        payload = [
            {'ts': stamp, 'pool': 'native-pool', 'model': 'native-model',
             'role': 'executor', 'ok': True, **row}
            for row in rows
        ]
        path.write_text(
            '\n'.join(json.dumps(row, separators=(',', ':')) for row in payload) + '\n',
            encoding='utf-8')

    def _request_real(self, path, role):
        with patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'load_effective_config', return_value=self.config), \
             patch.object(routes, '_read_actor_role', return_value=role):
            handled = routes.handle_control_center_get(
                self.handler, path, {}, None)
        self.assertTrue(handled)
        return self.handler.responses[-1]

    def test_missing_cost_estimate_counts_in_denominator_for_both_routes(self):
        self._write_telemetry([
            {'cost_estimate': {
                'usage_source': 'runtime_reported', 'cost_source': 'pricing_table',
                'cost_usd': 1.5},
             'token_usage': {
                 'usage_source': 'runtime_reported',
                 'input_tokens': 100, 'cached_input_tokens': 0,
                 'output_tokens': 50, 'reasoning_tokens': 0}},
            {'cost_estimate': {
                'usage_source': 'runtime_reported', 'cost_source': 'pricing_table',
                'cost_usd': 1.5}},  # forged self-report without token_usage
            {'error': 'audit_bootstrap_failed'},  # no cost_estimate
        ])
        analytics_status, analytics_body = self._request_real(
            '/api/v1/control-center/analytics', 'owner')
        cost_status, cost_body = self._request_real(
            '/api/v1/control-center/cost-report', 'owner')
        self.assertEqual((analytics_status, cost_status), (200, 200))
        self.assertEqual(analytics_body['cost_summary']['total_count'], 3)
        self.assertEqual(analytics_body['cost_summary']['priced_count'], 1)
        self.assertEqual(analytics_body['cost_summary']['unknown_count'], 2)
        self.assertAlmostEqual(
            analytics_body['cost_summary']['cost_coverage_ratio'], 1 / 3, places=6)
        self.assertEqual(cost_body['cost_summary']['total_calls'], 3)
        self.assertEqual(cost_body['cost_summary']['priced_count'], 1)
        self.assertEqual(cost_body['cost_summary']['unknown_count'], 2)
        self.assertEqual(cost_body['cost_summary']['cost_coverage_ratio'], 0.3333)

        _, viewer_analytics = self._request_real(
            '/api/v1/control-center/analytics', 'viewer')
        _, viewer_cost = self._request_real(
            '/api/v1/control-center/cost-report', 'viewer')
        self.assertEqual(
            viewer_analytics['cost_summary']['cost_coverage_bucket'], 'partial')
        self.assertEqual(
            viewer_cost['cost_summary']['cost_coverage_bucket'], 'partial')


class R3StrictTelemetryAndExactCountTests(_Base):
    """AN-A2-R2-001/002/m1: strict errors, exact buckets, config error code."""

    _TELEMETRY_EXCEPTION = PermissionError(
        'D:/secret_root/dispatch-telemetry.jsonl')

    def _write_telemetry(self):
        import time

        state_dir = self.root / '.synodx'
        state_dir.mkdir(exist_ok=True)
        stamp = int(time.time())
        record = {
            'ts': stamp, 'pool': 'native-pool', 'model': 'native-model',
            'role': 'executor', 'ok': True,
            'cost_estimate': {
                'usage_source': 'runtime_reported',
                'cost_source': 'pricing_table', 'cost_usd': 1.0},
            'token_usage': {
                'usage_source': 'runtime_reported', 'input_tokens': 10},
        }
        path = state_dir / 'dispatch-telemetry.jsonl'
        path.write_text(json.dumps(record, separators=(',', ':')) + '\n',
                        encoding='utf-8')

    def test_second_telemetry_permission_error_returns_500_safe_code(self):
        from synodx.interfaces.dashboard import dashboard_snapshot_service as snapshot_service

        self._write_telemetry()
        with patch.object(snapshot_service, 'load_dispatch_telemetry',
                          side_effect=self._TELEMETRY_EXCEPTION):
            for path in ('/api/v1/control-center/analytics',
                         '/api/v1/control-center/cost-report'):
                with self.subTest(path=path):
                    status, body = self._route(path, {}, role='viewer')
                    self.assertEqual(status, 500)
                    self.assertEqual(body.get('error'), 'telemetry_read_failed')
                    raw = json.dumps(body)
                    self.assertNotIn('secret_root', raw)
                    self.assertNotIn('dispatch-telemetry.jsonl', raw)

    def test_large_sample_exact_counts_keep_viewer_buckets_partial(self):
        total = 20001
        for known in (20000, 1):
            with self.subTest(known=known):
                ratio = round(known / total, 4)
                self.assertIn(ratio, (1.0, 0.0))
                report = self._report()
                report['record_count'] = total
                report['cost_summary'] = {
                    'total_calls': total, 'exec_calls': total,
                    'free_call_ratio': 0.0,
                    'cost_coverage_ratio': ratio,
                    'token_coverage_ratio': ratio,
                }
                obs = dict(self.obs)
                obs['cost_summary'] = {
                    'known_count': known, 'total_count': total,
                    'cost_coverage_ratio': ratio,
                }
                obs['token_summary'] = {
                    'known_count': known, 'token_covered_count': known,
                    'total_count': total, 'token_coverage_ratio': ratio,
                }
                analytics = {'overall': {'attempts': total},
                             'cost_summary': {}}
                with patch.object(routes, 'build_execution_cost_report',
                                  return_value=report), \
                     patch.object(routes, 'summarize_dispatch_analytics',
                                  return_value=analytics), \
                     patch.object(routes, '_observability_for_filters',
                                  return_value=obs):
                    cost_status, cost_body = self._route(
                        '/api/v1/control-center/cost-report', {},
                        role='viewer')
                    analytics_status, analytics_body = self._route(
                        '/api/v1/control-center/analytics', {},
                        role='viewer')
                self.assertEqual(
                    (cost_status, analytics_status), (200, 200))
                self.assertEqual(
                    cost_body['cost_summary']['cost_coverage_bucket'],
                    'partial')
                self.assertEqual(
                    analytics_body['cost_summary']['cost_coverage_bucket'],
                    'partial')
                self.assertEqual(
                    cost_body['cost_summary']['token_coverage_bucket'],
                    'partial')
                direct = redact_cost_report_for_viewer(
                    report, cost_counts=(known, total),
                    token_counts=(known, total))
                self.assertEqual(
                    direct['cost_summary']['cost_coverage_bucket'], 'partial')
                self.assertEqual(
                    direct['cost_summary']['token_coverage_bucket'], 'partial')

    def test_config_permission_error_returns_config_read_failed(self):
        exc = PermissionError(
            'D:/secret_root/coordination/project-config.json')
        with patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'load_effective_config', side_effect=exc), \
             patch.object(routes, '_read_actor_role', return_value='viewer'):
            for path in ('/api/v1/control-center/analytics',
                         '/api/v1/control-center/cost-report'):
                with self.subTest(path=path):
                    handled = routes.handle_control_center_get(
                        self.handler, path, {}, None)
                    self.assertTrue(handled)
                    status, body = self.handler.responses[-1]
                    self.assertEqual(status, 500)
                    self.assertEqual(body.get('error'), 'config_read_failed')
                    raw = json.dumps(body)
                    self.assertNotIn('secret_root', raw)
                    self.assertNotIn('project-config.json', raw)


if __name__ == '__main__':
    unittest.main()
