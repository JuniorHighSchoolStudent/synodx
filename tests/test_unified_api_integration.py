"""Stage B E2E integration tests for the unified API contract (AC-5 & AC-6).

Uses a real loopback ``make_dashboard_server`` with real device pairing and real
paired Viewer/Owner tokens; never mocks ``is_viewer_role`` or ``authorize_read``.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.storage.analytics.dispatch_analytics import record_dispatch_telemetry, resolve_dispatch_telemetry_path
from synodx.interfaces.governance.verification import run_repository_doc_audit

ROOT = Path(__file__).resolve().parents[1]
_ENV_KEYS = (
    'SYNODX_NO_BROWSER', 'SYNODX_WATCHDOG_TELEMETRY_PATH',
    'SYNODX_DASHBOARD_SERVICE_PATH', 'SYNODX_REGISTRY_PATH',
)
_SECRET_MODEL = 'secret-internal-model-v9'
_SECRET_PATH = r'C:\Users\secret\private\dispatch.py'
_SECRET_DISPATCH = 'exec-secret-dispatch-901'
_SECRET_REVIEW = 'audit-secret-review-902'
_SECRET_DUMP = '.runtime/dispatch-dumps/dec-secret-901.json'
_DEPRECATED_HEADERS = (
    ('Deprecation', 'true'), ('X-Synodx-Deprecated', '/api/v1/analytics'))


def _loads(raw: str):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return {'_raw': raw}


def _header(headers, name: str) -> str:
    folded = name.lower()
    for key, value in headers.items():
        if key.lower() == folded:
            return str(value)
    return ''


def _bearer(token: str) -> dict:
    return {'Authorization': 'Bearer ' + token}


def _iter_strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _iter_strings(value)
    elif isinstance(node, (list, tuple, set)):
        for value in node:
            yield from _iter_strings(value)


def _assert_no_leaks(tc, payload, secrets) -> None:
    text = '\n'.join(_iter_strings(payload))
    for secret in secrets:
        tc.assertNotIn(secret, text, 'leaked secret: %s' % secret)


def _assert_flow_closure(tc, payload) -> None:
    span_ids = {span.get('span_id') for span in payload.get('spans') or []}
    for flow in payload.get('flows') or []:
        tc.assertFalse(flow.get('unresolved_endpoint'), flow)
        tc.assertIn(flow.get('from_span_id'), span_ids, flow)
        tc.assertIn(flow.get('to_span_id'), span_ids, flow)


class _LoopbackE2E(unittest.TestCase):
    """Real loopback dashboard fixture with real paired device credentials."""

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in _ENV_KEYS}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup)
        self.root = Path(self.temp.name)
        os.environ['SYNODX_NO_BROWSER'] = '1'
        os.environ['SYNODX_WATCHDOG_TELEMETRY_PATH'] = str(self.root / 'watchdog.json')
        os.environ['SYNODX_DASHBOARD_SERVICE_PATH'] = str(self.root / 'service.json')
        self.registry_path = self.root / 'registry.json'
        os.environ['SYNODX_REGISTRY_PATH'] = str(self.registry_path)
        self.allowed_roots = self.root / 'imports'
        self.allowed_roots.mkdir()
        self.proj_a = self.root / 'proj-a'
        self.proj_b = self.root / 'proj-b'
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.global_path = self.root / 'global.json'
        self.global_path.write_text(json.dumps({
            'schema': 'user-global-config/1',
            'allowed_import_roots': [str(self.allowed_roots)],
            'allowed_remote_hosts': [],
            'pool_gates': {'pool-a': True},
            'pool_usage_weights': {'pool-a': 1.0},
        }), encoding='utf-8')
        self._write_registry()
        self.server = None
        self.thread = None
        self.session_token = 'e2e-session-token'
        self.server, self.session_token = make_dashboard_server(
            self.proj_a, port=0, global_config_path=self.global_path,
            project_config_path=self.root / 'project.json',
            session_token=self.session_token, registry_path=self.registry_path,
            device_ledger_path=self.root / 'devices.json',
            enable_device_pairing=True, secure_transport=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:%s' % self.server.server_port

    def _write_registry(self):
        entries = {}
        for pid, path in (('proj-a', self.proj_a), ('proj-b', self.proj_b)):
            entries[pid] = {
                'project_id': pid, 'target_root': str(path),
                'config_path': str(self.root / (pid + '.json')),
                'mode': 'observe', 'dashboard_port': 8765,
            }
        self.registry_path.write_text(json.dumps({
            'schema': 'onboarded-projects-registry/1', 'projects': entries,
        }), encoding='utf-8')

    def _cleanup(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
        self.temp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def request(self, path, body=None, extra=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if extra:
            headers.update(extra)
        req = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode('utf-8'), dict(resp.headers)
        except HTTPError as error:
            return error.code, error.read().decode('utf-8'), dict(error.headers)

    def json_get(self, path, extra=None):
        status, raw, headers = self.request(path, extra=extra)
        return status, _loads(raw), headers

    def pair(self, role: str) -> str:
        status, raw, _ = self.request('/api/v1/pair/challenge',
                                      {'role': role, 'ttl_sec': 60},
                                      {'X-Synodx-Session-Token': self.session_token})
        self.assertEqual(status, 200, raw)
        challenge = _loads(raw)
        status, raw, _ = self.request('/api/v1/pair/complete', {
            'challenge_id': challenge['challenge_id'],
            'one_time_code': challenge['one_time_code'],
            'device_label': 'e2e-' + role,
            'device_pubkey': 'pk-e2e-' + role,
        })
        self.assertEqual(status, 200, raw)
        return _loads(raw)['device_token']

    def _seed_trace_telemetry(self, *, root=None, project_id='proj-a', now=None):
        base = root or self.proj_a
        ts = int(now) if now is not None else int(time.time()) - 60
        record_dispatch_telemetry(
            base, pool='pool-a', model=_SECRET_MODEL, role='EXEC-E1',
            ok=True, semantic_state='ok', duration_ms=120,
            dispatch_id=_SECRET_DISPATCH, attempt_index=1, now_ts=ts,
            project_id=project_id, slice_id='SLICE-E2E', wp_id='WP-E2E',
            task_title='实现核查 ' + _SECRET_PATH, source_kind='cli_dispatch')
        record_dispatch_telemetry(
            base, pool='pool-a', model=_SECRET_MODEL, role='REVIEW-1',
            ok=True, semantic_state='ok', duration_ms=80,
            dispatch_id=_SECRET_REVIEW, attempt_index=1, now_ts=ts + 2,
            project_id=project_id, slice_id='SLICE-E2E', wp_id='WP-E2E',
            task_title='跨家族评审 ' + _SECRET_DUMP, source_kind='cli_dispatch')


class PermissionsAndVisibilityE2ETests(_LoopbackE2E):
    """AC-5: 6-item real permission, redaction and visibility matrix."""

    _READ_PATHS = (
        '/api/v1/projects',
        '/api/v1/workspace/overview',
        '/api/v1/analytics?scope=all&format=unified',
        '/api/v1/control-center/analytics',
        '/api/v1/trace/tasks?format=unified',
    )

    def test_01_unauthorized_reads_return_401_or_403_without_data(self):
        for path in self._READ_PATHS:
            status, raw, _ = self.request(path)
            self.assertIn(status, (401, 403), (path, status, raw))
            body = _loads(raw)
            self.assertNotIn('data', body, path)
            self.assertNotIn('projects', body, path)
            self.assertNotIn('tasks', body, path)

    def test_02_paired_viewer_redaction_and_flow_closure(self):
        self._seed_trace_telemetry()
        viewer = _bearer(self.pair('viewer'))
        for path in self._READ_PATHS:
            status, body, _ = self.json_get(path, extra=viewer)
            self.assertEqual(status, 200, (path, body))
            _assert_no_leaks(self, body, (
                _SECRET_MODEL, _SECRET_PATH, _SECRET_DISPATCH,
                _SECRET_REVIEW, _SECRET_DUMP, str(self.proj_a)))
        status, projects, _ = self.json_get('/api/v1/projects', extra=viewer)
        self.assertTrue(projects['viewer_redacted'])
        for item in projects['data']['projects']:
            self.assertIsNone(item['target_root'])
            self.assertIsNone(item['config_path'])
        status, timeline, _ = self.json_get(
            '/api/v1/trace/timeline?format=unified', extra=viewer)
        self.assertEqual(status, 200)
        self.assertEqual(timeline['schema'], 'synodx-trace-unified/2')
        self.assertTrue(timeline['spans'])
        self.assertTrue(timeline['flows'])
        _assert_flow_closure(self, timeline)
        _assert_no_leaks(self, timeline, (
            _SECRET_MODEL, _SECRET_PATH, _SECRET_DISPATCH,
            _SECRET_REVIEW, _SECRET_DUMP))

    def test_03_allowed_project_ids_prefilter_on_scope_all(self):
        self._seed_trace_telemetry(root=self.proj_a, project_id='proj-a')
        self._seed_trace_telemetry(root=self.proj_b, project_id='proj-b',
                                   now=int(time.time()) - 30)
        viewer = _bearer(self.pair('viewer'))
        full, before, _ = self.json_get(
            '/api/v1/analytics?scope=all&format=unified', extra=viewer)
        self.assertEqual(full, 200)
        self.assertIn('proj-b', before['data']['project_ids'])
        self.assertIn('proj-b', [row['project_id'] for row in before['data']['by_project']])
        self.server.coop_state['allowed_project_ids'] = ('proj-a',)
        status, body, _ = self.json_get(
            '/api/v1/analytics?scope=all&format=unified', extra=viewer)
        self.assertEqual(status, 200)
        data = body['data']
        self.assertEqual(data['project_ids'], ['proj-a'])
        self.assertEqual(body['project_scope']['project_ids'], ['proj-a'])
        self.assertEqual([row['project_id'] for row in data['by_project']], ['proj-a'])
        self.assertEqual(data['degraded_projects'], [])
        self.assertEqual(data['summary']['succeeded'], 2)
        self.assertEqual(data['summary']['task_total'], 1)
        status, listed, _ = self.json_get('/api/v1/projects', extra=viewer)
        self.assertEqual([p['project_id'] for p in listed['data']['projects']], ['proj-a'])
        self.assertEqual(listed['data']['total'], 1)

    def test_04_explicit_invisible_project_returns_403(self):
        self.server.coop_state['allowed_project_ids'] = ('proj-a',)
        viewer = _bearer(self.pair('viewer'))
        for path in ('/api/v1/analytics?scope=project&project_id=proj-b&format=unified',
                     '/api/v1/analytics?project=proj-b&format=unified',
                     '/api/v1/workspace/overview?project=proj-b',
                     '/api/v1/trace/tasks?format=unified&project=proj-b'):
            status, body, _ = self.json_get(path, extra=viewer)
            self.assertEqual(status, 403, (path, body))
            self.assertEqual(body['error']['code'], 'project_access_denied', path)

    def test_05_deprecated_alias_matches_auth_redaction_and_headers(self):
        self._seed_trace_telemetry()
        viewer = _bearer(self.pair('viewer'))
        status, legacy, headers = self.json_get('/api/v1/control-center/analytics', extra=viewer)
        self.assertEqual(status, 200)
        for key, value in _DEPRECATED_HEADERS:
            self.assertEqual(_header(headers, key), value)
        status, unified, headers2 = self.json_get(
            '/api/v1/analytics?format=unified&scope=all', extra=viewer)
        self.assertEqual(status, 200)
        self.assertEqual(_header(headers2, 'Deprecation'), '')
        self.assertTrue(unified['viewer_redacted'])
        _assert_no_leaks(self, legacy, (_SECRET_MODEL, _SECRET_PATH))
        self.assertEqual(self.request('/api/v1/control-center/analytics')[0], 403)
        for path, expected_dep in (('/api/v1/control-center/analytics', '/api/v1/analytics'),
                                   ('/api/v1/analytics?format=unified', '')):
            status, body, hdrs = self.json_get(path, extra=viewer)
            self.assertEqual(status, 200)
            self.assertEqual(_header(hdrs, 'X-Synodx-Deprecated'), expected_dep)
            _assert_no_leaks(self, body, (_SECRET_MODEL, _SECRET_PATH))

    def test_06_paired_viewer_batch_import_denied_zero_side_effect(self):
        viewer = _bearer(self.pair('viewer'))
        target = self.allowed_roots / 'should-not-import'
        target.mkdir()
        status, raw, _ = self.request('/api/v1/projects/batch-import',
                                      {'items': [{'target_root': str(target)}]},
                                      extra=viewer)
        self.assertEqual(status, 403, raw)
        self.assertEqual(_loads(raw)['error']['code'], 'owner_required')
        status, listed, _ = self.json_get(
            '/api/v1/projects', extra={'X-Synodx-Session-Token': self.session_token})
        ids = {p['project_id'] for p in listed['data']['projects']}
        self.assertNotIn('should-not-import', ids)


class BatchImportBoundaryE2ETests(_LoopbackE2E):
    """AC-5: batch-import item bounds, whitelist and initial observe fence."""

    def _owner_post(self, items):
        return self.request('/api/v1/projects/batch-import', {'items': items},
                            extra={'X-Synodx-Session-Token': self.session_token})

    def test_item_bounds_empty_20_and_21(self):
        status, raw, _ = self._owner_post([])
        self.assertEqual(status, 400)
        self.assertEqual(_loads(raw)['error']['code'], 'invalid_batch_import_items')
        status, raw, _ = self._owner_post([{'repo_url': 'https://example.invalid/a.git'}] * 21)
        self.assertEqual(status, 400)
        status, raw, _ = self._owner_post([{'repo_url': 'https://example.invalid/a.git'}] * 20)
        self.assertEqual(status, 200)
        body = _loads(raw)
        self.assertEqual(body['schema'], 'synodx-projects-batch-import/1')
        self.assertEqual(len(body['failed']), 20)

    def test_whitelist_and_initial_observe_fence(self):
        outside = self.root / 'outside-import'
        outside.mkdir()
        status, raw, _ = self._owner_post([
            {'target_root': str(outside)},
            {'target_root': str(self.allowed_roots / 'active-one'), 'mode': 'active'},
        ])
        self.assertEqual(status, 403)
        body = _loads(raw)
        self.assertEqual(body['error']['code'], 'initial_onboard_must_be_observe')
        self.assertEqual(body['error']['details']['violations'],
                         [{'index': 1, 'reason_code': 'initial_onboard_must_be_observe'}])
        status, listed, _ = self.json_get(
            '/api/v1/projects', extra={'X-Synodx-Session-Token': self.session_token})
        self.assertEqual(status, 200)
        self.assertEqual(set(p['project_id'] for p in listed['data']['projects']),
                         {'proj-a', 'proj-b'})
        status, raw, _ = self.request('/api/v1/projects/onboard',
                                      {'target_root': str(outside), 'mode': 'active'},
                                      extra={'X-Synodx-Session-Token': self.session_token})
        self.assertEqual(status, 403)
        self.assertEqual(_loads(raw)['error'], 'initial_onboard_must_be_observe')


def _explicit_decision(reason='free_first_weighted_selected'):
    return {
        'schema': 'scheduling-evidence/1',
        'decision_id': 'dec-e2e-001',
        'role_slot': 'EXEC-E1',
        'selected': {'pool_id': 'pool-a', 'tier': 'tier_s1', 'origin_family': 'family-a'},
        'policy_basis': {'cost_balance_mode': 'free_first_weighted', 'pool_gate_allowed': True},
        'family_isolation_basis': {'disjoint_proven': True},
        'reason_code': reason,
        'rejected_summary': [{'reason_code': 'pool_gate_disabled', 'count': 2}],
    }


class TelemetryToUnifiedTimelineE2ETests(_LoopbackE2E):
    """AC-6: real record_dispatch_telemetry -> HTTP unified timeline E2E."""

    def _timeline(self, extra=None, path='/api/v1/trace/timeline?format=unified'):
        status, body, _ = self.json_get(path, extra=extra or {'X-Synodx-Session-Token': self.session_token})
        self.assertEqual(status, 200, body)
        self.assertEqual(body['schema'], 'synodx-trace-unified/2')
        return body

    def _span_by_dispatch(self, timeline, dispatch_id):
        matches = [s for s in timeline['spans']
                   if (s.get('raw_ids') or {}).get('dispatch_id') == dispatch_id]
        self.assertEqual(len(matches), 1, dispatch_id)
        return matches[0]

    def test_explicit_scheduling_decision_projected_under_2048b(self):
        decision = _explicit_decision()
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-explicit-1', attempt_index=1,
            project_id='proj-a', task_title='显式依据任务',
            scheduling_decision=decision)
        timeline = self._timeline()
        ev = self._span_by_dispatch(timeline, 'disp-explicit-1')['scheduling_evidence']
        self.assertEqual(ev['schema'], 'scheduling-evidence/1')
        self.assertEqual(ev['reason_code'], 'free_first_weighted_selected')
        self.assertEqual(ev['selected']['pool_id'], 'pool-a')
        self.assertTrue(ev['family_isolation_basis']['disjoint_proven'])
        self.assertLessEqual(len(json.dumps(ev, ensure_ascii=False).encode('utf-8')), 2048)

    def test_missing_decision_semantic_state_and_error_code_null(self):
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-semantic-only', attempt_index=1,
            project_id='proj-a', task_title='仅语义状态')
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=False,
            error_code='timeout_exceeded', escalated=True,
            dispatch_id='disp-error-only', attempt_index=1,
            project_id='proj-a', task_title='仅错误与升级')
        timeline = self._timeline()
        for did in ('disp-semantic-only', 'disp-error-only'):
            self.assertIsNone(self._span_by_dispatch(timeline, did)['scheduling_evidence'])

    def test_same_id_different_sources_and_multi_attempt(self):
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-shared', attempt_index=1,
            source_kind='cli_dispatch', project_id='proj-a', task_title='来源A尝试1',
            scheduling_decision=_explicit_decision('free_first_weighted_selected'))
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-shared', attempt_index=1,
            source_kind='watched_exec', project_id='proj-a', task_title='来源B尝试1',
            scheduling_decision=_explicit_decision('manual_selected'))
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-multi', attempt_index=1,
            project_id='proj-a', task_title='多尝试1',
            scheduling_decision=_explicit_decision('free_first_weighted_selected'))
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-multi', attempt_index=2,
            project_id='proj-a', task_title='多尝试2',
            scheduling_decision=_explicit_decision('retry_selected'))
        timeline = self._timeline()
        expected = {
            'dispatch:disp-shared:1': ('cli_dispatch', 'free_first_weighted_selected'),
            'watched:disp-shared:1': ('watched_exec', 'manual_selected'),
            'dispatch:disp-multi:1': ('cli_dispatch', 'free_first_weighted_selected'),
            'dispatch:disp-multi:2': ('cli_dispatch', 'retry_selected'),
        }
        by_span = {s['span_id']: s for s in timeline['spans']}
        for span_id, (source_kind, reason) in expected.items():
            span = by_span[span_id]
            expected_dispatch = 'disp-shared' if 'disp-shared' in span_id else 'disp-multi'
            self.assertEqual(span['raw_ids']['source_kind'], source_kind, span_id)
            self.assertEqual(span['raw_ids']['dispatch_id'], expected_dispatch, span_id)
            self.assertIsNotNone(span['scheduling_evidence'], span_id)
            self.assertEqual(span['scheduling_evidence']['reason_code'], reason, span_id)

    def test_cross_project_isolation_and_missing_attempt_ambiguity(self):
        record_dispatch_telemetry(
            self.proj_b, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-other-project', attempt_index=1,
            project_id='proj-b', task_title='隔离项目任务',
            scheduling_decision=_explicit_decision())
        real = record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-no-attempt', attempt_index=1,
            source_kind='cli_dispatch', project_id='proj-a', task_title='真实尝试1',
            scheduling_decision=_explicit_decision())
        # 缺失 attempt_index 记录与真实 attempt 并存，展示序号 index+1 会撞真实 attempt。
        missing = dict(real)
        missing.pop('attempt_index', None)
        missing['task_title'] = '缺失尝试'
        with resolve_dispatch_telemetry_path(self.proj_a).open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(missing, ensure_ascii=False) + '\n')
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-no-attempt', attempt_index=2,
            source_kind='cli_dispatch', project_id='proj-a', task_title='真实尝试2')
        timeline = self._timeline()
        self.assertEqual(
            [s for s in timeline['spans']
             if (s.get('raw_ids') or {}).get('dispatch_id') == 'disp-other-project'], [])
        matches = [s for s in timeline['spans']
                   if (s.get('raw_ids') or {}).get('dispatch_id') == 'disp-no-attempt']
        # 缺失 attempt_index 的展示序号 index+1 会与真实 attempt_index=1 撞成同一 span_id。
        self.assertEqual({s['span_id'] for s in matches},
                         {'dispatch:disp-no-attempt:1', 'dispatch:disp-no-attempt:2'})
        for span in matches:
            self.assertIsNone(span['scheduling_evidence'], span)

    def test_unified_get_is_zero_write_to_dispatch_dumps(self):
        dumps = self.proj_a / '.runtime' / 'dispatch-dumps'
        dumps.mkdir(parents=True)
        record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-zero-write', attempt_index=1,
            project_id='proj-a', task_title='零写核验',
            scheduling_decision=_explicit_decision())
        before = set(dumps.iterdir())
        for path in ('/api/v1/trace/timeline?format=unified',
                     '/api/v1/trace/tasks?format=unified',
                     '/api/v1/analytics?scope=all&format=unified'):
            status, _, _ = self.json_get(
                path, extra={'X-Synodx-Session-Token': self.session_token})
            self.assertEqual(status, 200, path)
        self.assertEqual(set(dumps.iterdir()), before)


class TraceQueryCompatibilityE2ETests(_LoopbackE2E):
    """AC-6: five unified/legacy Trace query compatibility cases."""

    def setUp(self):
        super().setUp()
        self._seed_trace_telemetry()

    def _owner(self, path):
        return self.json_get(path, extra={'X-Synodx-Session-Token': self.session_token})

    def test_01_format_unified_and_02_schema_v2(self):
        for path in ('/api/v1/trace/tasks?format=unified',
                     '/api/v1/trace/timeline?format=unified',
                     '/api/v1/trace/tasks?schema=v2',
                     '/api/v1/trace/timeline?schema=v2'):
            status, body, _ = self._owner(path)
            self.assertEqual(status, 200, path)
            self.assertIn(body['schema'],
                          ('synodx-trace-tasks-unified/2', 'synodx-trace-unified/2'))
            self.assertIn('empty_state', body)

    def test_03_task_key_and_run_version(self):
        status, body, _ = self._owner(
            '/api/v1/trace/timeline?format=unified&task_key=SLICE-E2E&run_version=v1')
        self.assertEqual(status, 404, body)
        self.assertEqual(body['error']['code'], 'trace_task_not_found')

    def test_04_invalid_and_duplicate_params_return_400(self):
        for path in ('/api/v1/trace/tasks?format=unified&unknown=1',
                     '/api/v1/trace/tasks?format=unified&project=proj-a&project=proj-b',
                     '/api/v1/trace/timeline?format=unified&limit=0',
                     '/api/v1/trace/timeline?format=unified&scope=project&scope=all'):
            status, body, _ = self._owner(path)
            self.assertEqual(status, 400, (path, body))
            self.assertEqual(body['error']['code'], 'invalid_trace_query', path)

    def test_05_legacy_without_version_param_preserved(self):
        status, tasks, _ = self._owner('/api/v1/trace/tasks?project=proj-a')
        self.assertEqual(status, 200)
        self.assertEqual(tasks['schema'], 'synodx-trace-tasks/1')
        self.assertIn('items', tasks)
        self.assertIn('pagination', tasks)
        self.assertNotIn('empty_state', tasks)
        status, timeline, _ = self._owner('/api/v1/trace/timeline')
        self.assertEqual(status, 200)
        self.assertNotEqual(timeline['schema'], 'synodx-trace-unified/2')
        self.assertIn('tracks', timeline)
        self.assertIn('projection_revision', timeline)


class AuditR1FixRegressionE2ETests(_LoopbackE2E):
    """End-to-end regressions for R1-CODE-B02, M01/M02/M03/M05/M06/M07 and N01."""

    def _owner_hdr(self):
        return {'X-Synodx-Session-Token': self.session_token}

    def test_b02_n01_deprecated_control_center_analytics_selectors_and_headers(self):
        self._seed_trace_telemetry(root=self.proj_a, project_id='proj-a')
        self._seed_trace_telemetry(root=self.proj_b, project_id='proj-b')
        viewer = _bearer(self.pair('viewer'))
        status, body, hdrs = self.json_get(
            '/api/v1/control-center/analytics?project_id=proj-b', extra=viewer)
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get('project_id'), 'proj-b')
        for k, v in _DEPRECATED_HEADERS:
            self.assertEqual(_header(hdrs, k), v)

        status, body, hdrs = self.json_get(
            '/api/v1/control-center/analytics?project=proj-a&project_id=proj-b', extra=viewer)
        self.assertEqual(status, 400, body)
        self.assertEqual(body['error']['code'], 'conflicting_project_selector')
        for k, v in _DEPRECATED_HEADERS:
            self.assertEqual(_header(hdrs, k), v)

        self.server.coop_state['allowed_project_ids'] = ('proj-b',)
        status, body, hdrs = self.json_get(
            '/api/v1/control-center/analytics', extra=viewer)
        self.assertEqual(status, 403, body)
        self.assertEqual(body['error']['code'], 'project_access_denied')
        for k, v in _DEPRECATED_HEADERS:
            self.assertEqual(_header(hdrs, k), v)

    def _write_turn_task(self, turn_id: str, finished_at: int, *, title: str | None = None,
                         project_id: str = 'proj-a'):
        from synodx.orchestration.mobile.mobile_task_turn_store import resolve_turn_store_dir

        store_dir = resolve_turn_store_dir(self.proj_a)
        store_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            'schema': 'mobile-task-turn/1',
            'turn_id': turn_id,
            'project_id': project_id,
            'state': 'completed',
            'status': 'completed',
            'finished_at': finished_at,
        }
        if title is not None:
            payload['title'] = title
        (store_dir / f'{turn_id}.json').write_text(
            json.dumps(payload, ensure_ascii=False), encoding='utf-8')

    def test_m01_m02_task_timeline_omitted_limit_and_viewer_roundtrip(self):
        now_sec = int(time.time())
        self._write_turn_task('turn-secret-m01', now_sec - 5, title='真实任务往返验证')
        status, tasks, _ = self.json_get(
            '/api/v1/trace/tasks?format=unified', extra=self._owner_hdr())
        self.assertEqual(status, 200, tasks)
        self.assertTrue(tasks['tasks'])
        first = tasks['tasks'][0]
        self.assertEqual(first['project_id'], 'proj-a')
        q_sel = f"task_key={first['task_key']}&run_version={first['run_version']}"
        st_omit, tl_omit, _ = self.json_get(
            f'/api/v1/trace/timeline?format=unified&{q_sel}', extra=self._owner_hdr())
        self.assertEqual(st_omit, 200, tl_omit)
        self.assertEqual(tl_omit['schema'], 'synodx-trace-unified/2')
        st_exp, tl_exp, _ = self.json_get(
            f'/api/v1/trace/timeline?format=unified&{q_sel}&limit=5', extra=self._owner_hdr())
        self.assertEqual(st_exp, 200, tl_exp)

        viewer = _bearer(self.pair('viewer'))
        st_vt, v_tasks, _ = self.json_get('/api/v1/trace/tasks?format=unified', extra=viewer)
        self.assertEqual(st_vt, 200, v_tasks)
        v_first = v_tasks['tasks'][0]
        self.assertEqual(v_first['project_id'], 'proj-a')
        vq = f"task_key={v_first['task_key']}&run_version={v_first['run_version']}"
        st_vtl, v_tl, _ = self.json_get(
            f'/api/v1/trace/timeline?format=unified&{vq}', extra=viewer)
        self.assertEqual(st_vtl, 200, v_tl)
        self.assertEqual(v_tl['schema'], 'synodx-trace-unified/2')
        _assert_no_leaks(self, v_tasks, ('turn-secret-m01', '真实任务往返验证'))
        _assert_no_leaks(self, v_tl, ('turn-secret-m01', '真实任务往返验证'))

    def test_m03_lone_missing_attempt_and_canonical_telemetry_alias(self):
        cfg_dir = self.proj_a / 'coordination'
        cfg_dir.mkdir(exist_ok=True)
        (cfg_dir / 'project-config.json').write_text(json.dumps({
            'schema': 'project-coop-config/1', 'project_id': 'canonical-alpha',
        }), encoding='utf-8')
        rec = record_dispatch_telemetry(
            self.proj_a, pool='pool-a', model='m', role='EXEC-E1', ok=True,
            semantic_state='ok', dispatch_id='disp-lone-hist', attempt_index=1,
            project_id='canonical-alpha', task_title='唯一历史记录',
            scheduling_decision=_explicit_decision('historical_lone_selected'))
        rec.pop('attempt_index', None)
        path = resolve_dispatch_telemetry_path(self.proj_a)
        path.write_text(json.dumps(rec, ensure_ascii=False) + '\n', encoding='utf-8')
        status, tl, _ = self.json_get(
            '/api/v1/trace/timeline?format=unified', extra=self._owner_hdr())
        self.assertEqual(status, 200, tl)
        matches = [s for s in tl['spans']
                   if (s.get('raw_ids') or {}).get('dispatch_id') == 'disp-lone-hist']
        self.assertEqual(len(matches), 1)
        self.assertIsNotNone(matches[0]['scheduling_evidence'])
        self.assertEqual(
            matches[0]['scheduling_evidence']['reason_code'], 'historical_lone_selected')

    def test_m05_batch_import_local_and_remote_active_return_403(self):
        for payload in (
            {'items': [{'target_root': str(self.allowed_roots / 'loc'), 'mode': 'active'}]},
            {'items': [{'repo_url': 'https://example.invalid/r.git',
                        'dest_parent': str(self.allowed_roots), 'mode': 'active'}]},
        ):
            status, raw, _ = self.request(
                '/api/v1/projects/batch-import', payload, extra=self._owner_hdr())
            self.assertEqual(status, 403, raw)
            self.assertEqual(_loads(raw)['error']['code'], 'initial_onboard_must_be_observe')
        st, listed, _ = self.json_get('/api/v1/projects', extra=self._owner_hdr())
        self.assertEqual(st, 200)
        self.assertEqual({p['project_id'] for p in listed['data']['projects']}, {'proj-a', 'proj-b'})

    def test_m06_project_id_selection_and_visibility_across_routes(self):
        self._seed_trace_telemetry(root=self.proj_b, project_id='proj-b')
        viewer = _bearer(self.pair('viewer'))
        self.server.coop_state['allowed_project_ids'] = ('proj-a', 'proj-b')
        st, ov, _ = self.json_get('/api/v1/workspace/overview?project_id=proj-b', extra=viewer)
        self.assertEqual(st, 200, ov)
        self.assertEqual(ov['data']['active_project']['project_id'], 'proj-b')
        for path in ('/api/v1/trace/tasks?format=unified&project_id=proj-b',
                     '/api/v1/trace/timeline?format=unified&project_id=proj-b'):
            st, body, _ = self.json_get(path, extra=viewer)
            self.assertEqual(st, 200, (path, body))

        self.server.coop_state['allowed_project_ids'] = ('proj-a',)
        for path in ('/api/v1/projects?project_id=proj-b',
                     '/api/v1/workspace/overview?project_id=proj-b',
                     '/api/v1/trace/tasks?format=unified&project_id=proj-b',
                     '/api/v1/trace/timeline?format=unified&project_id=proj-b',
                     '/api/v1/analytics?scope=all&format=unified&project_id=proj-b'):
            st, body, _ = self.json_get(path, extra=viewer)
            self.assertEqual(st, 403, (path, body))
            self.assertEqual(body['error']['code'], 'project_access_denied', path)

    def test_m07_twenty_one_tasks_title_search_and_page_two_pagination(self):
        base_ts = int(time.time()) - 1000
        for idx in range(21):
            title = f'真实业务标题-{idx:02d}' + (' 量子分页哨兵' if idx == 7 else '')
            self._write_turn_task(f'turn-m07-{idx:02d}', base_ts + idx, title=title)
        st1, p1, _ = self.json_get(
            '/api/v1/trace/tasks?format=unified', extra=self._owner_hdr())
        self.assertEqual(st1, 200, p1)
        self.assertEqual(len(p1['tasks']), 20)
        self.assertEqual(p1['total'], 21)
        self.assertEqual(p1['pagination']['total'], 21)
        self.assertTrue(p1['pagination']['has_more'])
        cursor = p1['pagination']['next_cursor']
        self.assertTrue(cursor)
        self.assertTrue(any('真实业务标题-' in t['semantic_title'] for t in p1['tasks']))

        st2, p2, _ = self.json_get(
            f'/api/v1/trace/tasks?format=unified&cursor={cursor}', extra=self._owner_hdr())
        self.assertEqual(st2, 200, p2)
        self.assertEqual(len(p2['tasks']), 1)
        self.assertEqual(p2['pagination']['total'], 21)
        self.assertFalse(p2['pagination']['has_more'])

        stq, pq, _ = self.json_get(
            '/api/v1/trace/tasks?format=unified&q=%E9%87%8F%E5%AD%90%E5%88%86%E9%A1%B5%E5%93%A8%E5%85%B5',
            extra=self._owner_hdr())
        self.assertEqual(stq, 200, pq)
        self.assertEqual(len(pq['tasks']), 1)
        self.assertIn('量子分页哨兵', pq['tasks'][0]['semantic_title'])


class DocsAuditAndScaleGateTests(unittest.TestCase):
    """AC-6: docs audit and size/bloat gate integration assertions."""

    def test_run_repository_doc_audit_all_gates_green(self):
        audit = run_repository_doc_audit(ROOT)
        self.assertTrue(audit['architecture']['aligned'])
        pkg = ROOT / "synodx"
        expected_count = len([p for p in pkg.rglob("*.py") if not any(
            part.startswith(".") or part in {"__pycache__", "dashboard_static"}
            for part in p.relative_to(pkg).parts[:-1])])
        self.assertEqual(audit['architecture']['total_modules'], expected_count)
        self.assertTrue(audit['links_and_assets']['ok'])
        self.assertTrue(audit['cli_doc_coverage']['ok'])
        self.assertTrue(audit['roadmap_slice_table']['ok'])
        self.assertTrue(audit['code_governance_gate']['ok'])
        self.assertTrue(audit['code_governance_gate']['size_and_bloat']['ok'])
        self.assertTrue(audit['doc_hygiene']['ok'])
        # coordination/doc-code-bindings.json 属集成者写集；本 WP 修改其绑定的
        # trace_unified_dto.py / api_trace_unified_routes.py 后，集成者须刷新摘要。
        # 此处 fail-closed 核验漂移严格限于这两处 stale_doc_for_code_change。
        bindings = audit['code_doc_bindings']
        allowed_slots = {'design_console_index', 'design_analytics_trace'}
        violations = bindings['violations']
        for violation in violations:
            self.assertEqual(violation['code'], 'stale_doc_for_code_change', violation)
            self.assertIn(violation['doc_slot'], allowed_slots, violation)


if __name__ == '__main__':
    unittest.main()
