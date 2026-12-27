import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synodx.interfaces.dashboard import dashboard_control_center_routes as routes
from synodx.interfaces.dashboard import dashboard_fanout_intent_routes as fanout_routes
from synodx.interfaces.dashboard import dashboard_snapshot_service as snapshot_service
from synodx.runtime.paths import resolve_project_runtime_dir


class Handler:
    def __init__(self, root, body=None):
        self.server = SimpleNamespace(server_port=8765, state={
            'root': root, 'registry_path': root / 'registry.json'})
        self.body = body or {}
        self.responses = []
        self.body_reads = 0

    def _body(self):
        self.body_reads += 1
        return self.body

    def _resolve_target(self, selector):
        return self.server.state['root'], None, {}, {}

    def _json(self, status, payload):
        self.responses.append((status, payload))

    def _drain_unread_body(self):
        self.drained = True


class ControlCenterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.handler = Handler(self.root)
        self.config = {'effective': {'project_id': 'sample', 'pool_gates': {}},
                       'provenance': {}}

    def test_injected_scanner(self):
        expected = {'models': [{'model_id': 'local'}]}
        calls = []
        def scan(root, config):
            calls.append((root, config))
            return expected
        result = routes.run_control_center_scan(self.root, effective_config={}, scanner=scan)
        self.assertIs(result, expected)
        self.assertEqual(calls, [(self.root, {})])

    def test_candidate_file_and_disabled_gate(self):
        path = self.root / 'candidates.json'
        path.write_text(json.dumps({'candidates': [{'pool': 'local', 'model_id': 'm'}]}),
                        encoding='utf-8')
        result = routes.run_control_center_scan(
            self.root, effective_config={'pool_gates': {'local': False}}, candidates_path=path)
        model = result['models'][0]
        self.assertEqual(model['model_id'], 'm')
        self.assertFalse(model['available'])
        self.assertTrue(model['skipped_by_pool_gate'])
        self.assertFalse(result['pools'][0]['enabled'])
        self.assertTrue(result['pools'][0]['skipped_by_pool_gate'])
        self.assertTrue(result['ok'])
        self.assertIn('ready', result['readiness'])

    def test_disabled_pool_gate_without_candidate_file(self):
        result = routes.run_control_center_scan(self.root, effective_config={
            'pool_gates': {'local': {'enabled': False}}, 'pool_usage_weights': {'local': 1}})
        pool = next(item for item in result['pools'] if item['pool'] == 'local')
        self.assertFalse(pool['enabled'])
        self.assertTrue(pool['skipped_by_pool_gate'])
        self.assertFalse(any(item.get('model_id') == item.get('pool') for item in result['models']))
        names = {item.get('pool') for item in result['pools']}
        names.update(item.get('pool') for item in result['models'])
        names.update(item.get('model_id') for item in result['models'])
        self.assertNotIn('local-cli', names)
        self.assertIn('ready', result['readiness'])

    def test_summary_uses_cached_scan(self):
        cached = {'pools': [], 'models': [], 'scanned_at': 'now'}
        key = (str(self.root.resolve()), '')
        self.handler.server.state['discovery_scan_cache'] = {key: cached}
        with patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'load_effective_config', return_value=self.config), \
             patch.object(routes, 'list_registered_projects', return_value=[]), \
             patch.object(routes, 'detect_local_connect_urls', return_value=[]), \
             patch.object(routes, 'detect_local_stt_backends', return_value=[]), \
             patch.object(routes, 'run_control_center_scan') as scan:
            handled = routes.handle_control_center_get(
                self.handler, '/api/v1/control-center/summary', {}, None)
        self.assertTrue(handled)
        self.assertEqual(self.handler.responses[0][1]['discovery'], cached)
        scan.assert_not_called()

    def test_read_auth_gate_and_unknown_route(self):
        with patch.object(routes, 'authorize_read', return_value=False):
            self.assertTrue(routes.handle_control_center_get(
                self.handler, '/api/v1/control-center/summary', {}, None))
        self.assertEqual(self.handler.responses, [])
        self.assertFalse(routes.handle_control_center_get(self.handler, '/other', {}, None))
        self.assertFalse(routes.handle_control_center_post(self.handler, '/other'))

    def test_scan_route_caches_and_publishes(self):
        expected = {'models': [{'model_id': 'm'}], 'pools': [], 'scanned_at': 'now'}
        self.handler.server.state['discovery_scanner'] = lambda root, config: expected
        with patch.object(routes, 'authorize_config', return_value=True), \
             patch.object(routes, 'load_effective_config', return_value=self.config), \
             patch.object(routes, 'publish_cursor') as publish:
            handled = routes.handle_control_center_post(self.handler, '/api/v1/discover/scan')
        self.assertTrue(handled)
        key = (str(self.root.resolve()), '')
        self.assertIs(self.handler.server.state['discovery_scan_cache'][key], expected)
        publish.assert_called_once_with(self.handler, 'discovery_scan_completed', {'model_count': 1})
        self.assertEqual(self.handler.responses[0], (200, expected))

    def test_config_auth_gate(self):
        with patch.object(routes, 'authorize_config', return_value=False):
            for path in ('/api/v1/discover/scan', '/api/v1/projects/onboard'):
                self.assertTrue(routes.handle_control_center_post(self.handler, path))
        self.assertEqual(self.handler.body_reads, 0)
        self.assertEqual(self.handler.responses, [])

    def test_onboard_registers_missing_project_in_observe_only(self):
        owner = {'role': 'owner', 'actor_id': 'owner-1'}
        self.handler.body = {'target_root': str(self.root), 'mode': 'active'}
        with patch.object(routes, 'authorize_config', return_value=True), \
             patch.object(routes, 'resolve_actor', return_value=owner):
            routes.handle_control_center_post(self.handler, '/api/v1/projects/onboard')
        self.assertEqual(self.handler.responses[0][0], 403)
        self.assertEqual(self.handler.responses[0][1]['error'], 'initial_onboard_must_be_observe')
        self.handler.body = {'target_root': str(self.root), 'mode': 'observe'}
        result = {'project_id': 'new', 'mode': 'observe'}
        with patch.object(routes, 'authorize_config', return_value=True), \
             patch.object(routes, 'resolve_actor', return_value=owner), \
             patch.object(routes, 'onboard_external_project', return_value=result) as onboard, \
             patch.object(routes, 'list_registered_projects', return_value=[result]), \
             patch.object(routes, 'publish_cursor') as publish:
            routes.handle_control_center_post(self.handler, '/api/v1/projects/onboard')
        onboard.assert_called_once_with(
            self.root, mode='observe', dashboard_port=8765,
            registry_path=self.handler.server.state['registry_path'])
        self.assertNotIn('register_onboarded_project', routes.post_onboard_project.__code__.co_names)
        publish.assert_called_once_with(self.handler, 'project_onboarded', {'project_id': 'new'})
        self.assertEqual(self.handler.responses[-1][1]['projects'], [result])

    def test_onboard_requires_owner(self):
        with patch.object(routes, 'authorize_config', return_value=True), \
             patch.object(routes, 'resolve_actor', side_effect=routes.DevicePairingError(
                 'insufficient_device_role', status_code=403)):
            routes.post_onboard_project(self.handler)
        self.assertEqual(self.handler.responses[-1][0:2], (403, {'ok': False, 'error': 'owner_required'}))
        self.assertEqual(self.handler.body_reads, 0)

    def test_onboard_validation(self):
        owner = {'role': 'owner', 'actor_id': 'owner-1'}
        with patch.object(routes, 'authorize_config', return_value=True), \
             patch.object(routes, 'resolve_actor', return_value=owner):
            routes.post_onboard_project(self.handler)
            self.assertEqual(self.handler.responses[-1][1]['error'], 'invalid_target_root')
            self.handler.body = {'target_root': str(self.root), 'mode': 'invalid'}
            routes.post_onboard_project(self.handler)
        self.assertEqual(self.handler.responses[-1][1]['error'], 'invalid_mode')

    def test_quick_connect_route(self):
        self.handler.body = {'endpoint_url': 'http://localhost:8765', 'ttl_sec': '30'}
        with patch.object(routes, 'resolve_actor') as resolve, \
             patch.object(routes, 'default_device_ledger_path', return_value=self.root / 'ledger'), \
             patch.object(routes, 'build_quick_connect_bundle', return_value={'ok': True}) as build:
            self.assertTrue(routes.handle_control_center_post(
                self.handler, '/api/v1/control-center/quick-connect'))
        resolve.assert_called_once_with(self.handler, 'owner')
        build.assert_called_once_with(self.root / 'ledger', endpoint_url='http://localhost:8765',
                                      port=8765, role='owner', ttl_sec=30,
                                      include_ansi=False, include_svg=True)
        self.assertEqual(self.handler.responses[0], (200, {'ok': True}))

    def test_quick_connect_unauthorized_malformed_body(self):
        def broken():
            raise ValueError('invalid_json')
        self.handler._body = broken
        with patch.object(routes, 'resolve_actor', side_effect=routes.AuthDenied('denied')):
            routes.post_quick_connect(self.handler)
        self.assertTrue(self.handler.drained)
        self.assertEqual(self.handler.responses[0][0], 403)

    def test_quick_connect_preserves_pairing_status(self):
        err = routes.DevicePairingError('nope', status_code=401)
        with patch.object(routes, 'resolve_actor', side_effect=err):
            routes.post_quick_connect(self.handler)
        self.assertEqual(self.handler.responses[0][0], 401)
        self.assertTrue(self.handler.drained)

    def _view(self, digest, enabled):
        effective = {'project_id': 'sample', 'pool_gates': {'local': enabled}, 'tag': digest}
        return {'effective': effective, 'effective_digest': digest, 'provenance': {}}

    def test_cache_isolated_by_root_and_digest(self):
        other = self.root / 'other'
        other.mkdir()
        calls = []
        def scan(root, *, effective_config, candidates_path=None, scanner=None,
                 force_probe=False, fallback_probe_paths=None):
            calls.append((Path(root).name, effective_config['tag']))
            return {'models': [{'model_id': Path(root).name}], 'pools': [],
                    'scanned_at': effective_config['tag']}
        views = {str(self.root.resolve()): self._view('d1', True),
                 str(other.resolve()): self._view('d2', True)}
        self.handler._resolve_target = lambda selector: (
            other if selector == 'other' else self.root, None, {}, {})
        def load(root, **_cfg):
            return views[str(Path(root).resolve())]
        with patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'authorize_config', return_value=True), \
             patch.object(routes, 'load_effective_config', side_effect=load), \
             patch.object(routes, 'run_control_center_scan', side_effect=scan), \
             patch.object(routes, 'list_registered_projects', return_value=[]), \
             patch.object(routes, 'detect_local_connect_urls', return_value=[]), \
             patch.object(routes, 'detect_local_stt_backends', return_value=[]), \
             patch.object(routes, 'publish_cursor'):
            routes.get_control_center_summary(self.handler, {}, None)
            routes.get_control_center_summary(self.handler, {}, 'other')
            routes.get_control_center_summary(self.handler, {}, None)
            views[str(self.root.resolve())] = self._view('d3', False)
            routes.post_discover_scan(self.handler)
            routes.get_control_center_summary(self.handler, {}, None)
        self.assertEqual(calls, [(self.root.name, 'd1'), (other.name, 'd2'), (self.root.name, 'd3')])
        self.assertEqual(self.handler.responses[2][1]['discovery']['scanned_at'], 'd1')
        self.assertEqual(self.handler.responses[4][1]['discovery']['scanned_at'], 'd3')

    def test_candidate_normalization_ignores_invalid_items(self):
        result = routes.summarize_discovered_candidates({'profiles': [
            None, {'id': 'm'}, {'id': 'kept', 'runtime': 'pool-k'}]})
        self.assertEqual([(row['pool'], row['model_id']) for row in result], [('pool-k', 'kept')])
        self.assertTrue(result[0]['available'])

    def test_scan_accepts_canonical_candidate_shapes(self):
        path = self.root / 'candidates.json'
        path.write_text(json.dumps({'candidates': [
            {'exact_model_id': 'model-q', 'backend_pool_id': 'pool-q', 'origin_family': 'fam-q'},
            {'model_id': 'model-r', 'account_group_id': 'pool-r'},
        ]}), encoding='utf-8')
        result = routes.run_control_center_scan(self.root, effective_config={}, candidates_path=path)
        found = {(item['pool'], item['model_id']) for item in result['models']}
        self.assertEqual(found, {('pool-q', 'model-q'), ('pool-r', 'model-r')})
        pools = {item.get('pool') for item in result['pools']}
        pools.update(item.get('pool') for item in result['models'])
        self.assertNotIn('local', pools)

    def test_scan_reads_catalog_executors_and_configured_pools(self):
        folder = self.root / '.git' / 'synodx'
        folder.mkdir(parents=True)
        (folder / 'discovered-models.json').write_text(json.dumps({'models': [
            {'pool': 'pool-a', 'model_id': 'model-x'},
            {'pool': 'pool-a', 'model_id': 'model-y'}]}), encoding='utf-8')
        (folder / 'turn-executors.json').write_text(json.dumps(
            {'executors': [{'pool': 'pool-b', 'model_id': 'model-z'}]}), encoding='utf-8')
        result = routes.run_control_center_scan(
            self.root, effective_config={'pool_gates': {'pool-c': True}})
        found = {(item['pool'], item['model_id']) for item in result['models']}
        self.assertEqual(found, {('pool-a', 'model-x'), ('pool-a', 'model-y'), ('pool-b', 'model-z')})
        pools = {item['pool'] for item in result['pools']}
        self.assertTrue({'pool-a', 'pool-b', 'pool-c'} <= pools)
        self.assertFalse(any(item.get('model_id') == item.get('pool') for item in result['models']))
        self.assertNotIn('local-cli', pools)
        self.assertFalse(any(item.get('pool') == 'local-cli' or item.get('model_id') == 'local-cli'
                             for item in result['models']))

    def _make_linked_worktree(self) -> tuple[Path, Path]:
        main_repo = self.root / 'main-repo'
        main_git = main_repo / '.git'
        wt_gitdir = main_git / 'worktrees' / 'wt-1'
        wt = self.root / 'wt-1'
        wt_gitdir.mkdir(parents=True)
        wt.mkdir(parents=True)
        (main_git / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
        (wt_gitdir / 'commondir').write_text('../..\n', encoding='utf-8')
        (wt_gitdir / 'HEAD').write_text('ref: refs/heads/wt-1\n', encoding='utf-8')
        (wt / '.git').write_text(f'gitdir: {wt_gitdir.as_posix()}\n', encoding='utf-8')
        return main_repo, wt

    def test_executor_rows_and_scan_use_fallback_turn_executors(self):
        project = self.root / 'project-no-local-executors'
        project.mkdir()
        global_dir = self.root / 'global-home'
        global_dir.mkdir()
        fallback_exec = global_dir / 'turn-executors.json'
        fallback_exec.write_text(json.dumps({
            'executors': [{'pool': 'pool-global', 'model_id': 'model-g'}]}), encoding='utf-8')
        deduped = routes._runtime_candidate_paths(
            project, 'turn-executors.json', extra_paths=(fallback_exec, fallback_exec))
        self.assertEqual(len(deduped), 2)
        self.assertEqual(routes._executor_rows(project), [])
        self.assertEqual(
            routes._executor_rows(project, fallback_paths=(fallback_exec,)),
            [{'pool': 'pool-global', 'model_id': 'model-g'}])
        probe_file = global_dir / 'model-probes.json'
        probe_file.write_text('{}', encoding='utf-8')
        with patch.object(routes, 'fallback_runtime_paths', return_value=()), \
             patch.object(routes, 'probe_all_pools', return_value={}):
            result = routes.run_control_center_scan(
                project, effective_config={}, fallback_probe_paths=(probe_file,))
        found = {(item['pool'], item['model_id']) for item in result['models']}
        self.assertIn(('pool-global', 'model-g'), found)

    def test_scan_uses_fallback_runtime_paths_when_probe_fallbacks_present(self):
        project = self.root / 'project-runtime-fallback'
        project.mkdir()
        probe_dir = self.root / 'probe-dir'
        probe_dir.mkdir()
        probe_file = probe_dir / 'model-probes.json'
        probe_file.write_text('{}', encoding='utf-8')
        runtime_dir = self.root / 'home-runtime'
        runtime_dir.mkdir()
        fallback_exec = runtime_dir / 'turn-executors.json'
        fallback_exec.write_text(json.dumps({
            'executors': [{'pool': 'pool-home', 'model_id': 'model-h'}]}), encoding='utf-8')
        with patch.object(routes, 'fallback_runtime_paths', return_value=(fallback_exec,)) as fb_mock, \
             patch.object(routes, 'probe_all_pools', return_value={}):
            result = routes.run_control_center_scan(
                project, effective_config={}, fallback_probe_paths=(probe_file,))
        fb_mock.assert_called_once_with('turn-executors.json', target_root=project)
        found = {(item['pool'], item['model_id']) for item in result['models']}
        self.assertIn(('pool-home', 'model-h'), found)

    def test_scan_without_probe_fallbacks_stays_isolated_from_home(self):
        project = self.root / 'project-isolated'
        project.mkdir()
        with patch.object(routes, 'fallback_runtime_paths') as fb_mock, \
             patch.object(routes, 'probe_all_pools', return_value={}):
            routes.run_control_center_scan(project, effective_config={})
        fb_mock.assert_not_called()

    def test_worktree_state_base_and_fallback_projection_resolve_common_dir(self):
        main_repo, wt = self._make_linked_worktree()
        common_runtime = main_repo / '.git' / 'synodx'
        common_runtime.mkdir(parents=True)
        snapshot_data = {'schema': 'external-project-snapshot/1', 'project_id': 'main-repo'}
        (common_runtime / 'project-snapshot.json').write_text(
            json.dumps(snapshot_data), encoding='utf-8')
        self.assertEqual(
            fanout_routes._state_base(wt).resolve(),
            common_runtime.resolve())
        proj = snapshot_service._fallback_projection(wt)
        self.assertEqual(proj['project_snapshot'], snapshot_data)


class AnalyticsRoutePhase2Tests(unittest.TestCase):
    """Layer 6 window_days aliases and mapped-slice cost/token alignment."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / '.git').mkdir(parents=True, exist_ok=True)
        self.handler = Handler(self.root)
        self.config = {'effective': {'project_id': 'sample', 'pool_gates': {}},
                       'provenance': {}}
        self.slice_map = {}

    def _record(self, dispatch_id, *, cost_usd, input_tokens, output_tokens):
        return {
            'ts': int(time.time()),
            'dispatch_id': dispatch_id,
            'project_id': 'sample',
            'role': 'EXEC-E2',
            'pool': 'pool-free',
            'model': 'model-free',
            'ok': True,
            'duration_ms': 10,
            'cost_estimate': {
                'schema': 'cost-estimate/1',
                'usage_source': 'runtime_reported',
                'cost_source': 'pricing_table',
                'cost_usd': cost_usd,
            },
            'token_usage': {
                'usage_source': 'runtime_reported',
                'input_tokens': input_tokens,
                'output_tokens': output_tokens,
                'total_tokens': input_tokens + output_tokens,
            },
        }

    def _write_telemetry(self, records):
        path = resolve_project_runtime_dir(self.root) / 'dispatch-telemetry.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            ''.join(json.dumps(r, separators=(',', ':')) + '\n' for r in records),
            encoding='utf-8')

    def _analytics_get(self, query, *, role='owner', direct=False):
        misaligned = {
            'cost_summary': {}, 'pool_quotas': [], 'roster_drift_alerts': [],
            'public_prior': {},
            'cost_breakdown': {'total_count': 999, 'known_cost_usd': 999.0},
            'token_summary': {'total_count': 999, 'tokens': {},
                              'usage_source': 'unknown',
                              'token_coverage_ratio': None},
        }
        with patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'load_effective_config', return_value=self.config), \
             patch.object(routes, '_analytics_pricing_and_slice_context',
                          return_value=(None, None, self.slice_map)), \
             patch.object(routes, '_observability_for_filters',
                          return_value=misaligned), \
             patch.object(routes, '_active_cooldowns_list', return_value=[]), \
             patch.object(routes, '_read_actor_role', return_value=role):
            self.assertTrue(routes.handle_control_center_get(
                self.handler, '/api/v1/analytics', query, None))
        return self.handler.responses[-1]

    def test_parse_analytics_filters_days_and_window_days_compatibility(self):
        cases = (
            ({}, 30),
            ({'days': ''}, 30),
            ({'days': ['']}, 30),
            ({'days': '', 'window_days': '7'}, 7),
            ({'window_days': '7'}, 7),
            ({'days': '7', 'window_days': '7'}, 7),
            ({'days': ['7', '7']}, 7),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(
                    routes._parse_analytics_filters(query)['days'], expected)
        status, payload = self._analytics_get({'window_days': ['7']})
        self.assertEqual(status, 200)
        self.assertEqual(payload['window_days'], 7)

    def test_analytics_rejects_invalid_days_and_conflicts(self):
        bad_queries = (
            {'window_days': 'abc'},
            {'days': '0'},
            {'days': '366'},
            {'days': True},
            {'window_days': True},
            {'days': ['7', '14']},
            {'days': '7', 'window_days': '30'},
        )
        for query in bad_queries:
            with self.subTest(query=query):
                with self.assertRaises(ValueError) as caught:
                    routes._parse_analytics_filters(query)
                self.assertEqual(str(caught.exception), 'invalid_days')
                self.handler.responses.clear()
                status, payload = self._analytics_get(query)
                self.assertEqual(status, 400)
                self.assertEqual(payload, {'ok': False, 'error': 'invalid_days'})

    def test_mapped_slice_cost_and_token_alignment(self):
        self.slice_map = {'d-map-1': 'slice-mapped', 'd-map-2': 'slice-mapped'}
        self._write_telemetry([
            self._record('d-map-1', cost_usd=1.25,
                         input_tokens=100, output_tokens=50),
            self._record('d-map-2', cost_usd=2.50,
                         input_tokens=200, output_tokens=100),
        ])
        status, payload = self._analytics_get({'slice_id': ['slice-mapped']})
        self.assertEqual(status, 200)
        breakdown = payload['slice_task_summary']['cost_breakdown']
        self.assertEqual(payload['cost_breakdown'], breakdown)
        self.assertEqual(breakdown['total_count'], 2)
        self.assertEqual(breakdown['known_cost_usd'], 3.75)
        token_summary = payload['token_summary']
        self.assertEqual(token_summary['total_count'], breakdown['total_count'])
        self.assertEqual(token_summary['known_count'], breakdown['known_count'])
        self.assertEqual(token_summary['tokens']['input_tokens'], 300)
        self.assertEqual(token_summary['tokens']['output_tokens'], 150)
        self.assertEqual(token_summary['tokens']['total_tokens'], 450)
        self.assertEqual(token_summary['usage_source'], 'runtime_reported')
        self.assertEqual(token_summary['token_coverage_ratio'], 1.0)

    def test_empty_mapped_slice_token_summary_stays_unknown(self):
        self.slice_map = {'d-map-1': 'slice-mapped'}
        self._write_telemetry([
            self._record('d-map-1', cost_usd=1.25,
                         input_tokens=100, output_tokens=50),
        ])
        status, payload = self._analytics_get({'slice_id': ['slice-empty']})
        self.assertEqual(status, 200)
        self.assertEqual(payload['cost_breakdown']['total_count'], 0)
        token_summary = payload['token_summary']
        self.assertEqual(token_summary['total_count'], 0)
        self.assertIsNone(token_summary['token_coverage_ratio'])
        self.assertEqual(token_summary['usage_source'], 'unknown')

    def test_viewer_analytics_never_exposes_cost_breakdown_or_slice_summary(self):
        self.slice_map = {'d-map-1': 'slice-mapped'}
        self._write_telemetry([
            self._record('d-map-1', cost_usd=1.25,
                         input_tokens=100, output_tokens=50),
        ])
        status, payload = self._analytics_get(
            {'slice_id': ['slice-mapped']}, role='viewer')
        self.assertEqual(status, 200)
        self.assertTrue(payload['viewer'])
        self.assertNotIn('cost_breakdown', payload)
        self.assertNotIn('slice_task_summary', payload)
        self.assertNotIn('slice-mapped', json.dumps(payload))

    def test_slice_filter_single_read_atomic_under_concurrent_append(self):
        from synodx.storage.analytics import dispatch_analytics

        self.slice_map = {
            'd-atom-1': 'slice-atom',
            'd-atom-2': 'slice-atom',
            'd-atom-3': 'slice-atom',
        }
        rec_known = self._record(
            'd-atom-1', cost_usd=1.0, input_tokens=100, output_tokens=50)
        rec_unknown = self._record(
            'd-atom-2', cost_usd=2.0, input_tokens=0, output_tokens=0)
        rec_unknown['token_usage'] = {'usage_source': 'unknown'}
        rec_extra = self._record(
            'd-atom-3', cost_usd=5.0, input_tokens=900, output_tokens=100)
        path = resolve_project_runtime_dir(self.root) / 'dispatch-telemetry.jsonl'
        real_load = dispatch_analytics.load_dispatch_telemetry

        def run_with_concurrent_append(initial_records, appended_record, role):
            self._write_telemetry(initial_records)
            calls = []

            def load_then_append(*args, **kwargs):
                result = real_load(*args, **kwargs)
                if kwargs.get('source_kind') != 'watched_exec':
                    calls.append(len(calls))
                    if len(calls) == 1:
                        with path.open('a', encoding='utf-8') as handle:
                            handle.write(
                                json.dumps(appended_record, separators=(',', ':')) + '\n')
                return result

            with patch.object(
                routes, 'load_dispatch_telemetry',
                side_effect=AssertionError('must_not_reread_telemetry'),
            ), patch.object(
                dispatch_analytics, 'load_dispatch_telemetry',
                side_effect=load_then_append,
            ):
                status, payload = self._analytics_get(
                    {'slice_id': ['slice-atom']}, role=role)
            return status, payload, len(calls)

        status, owner_payload, owner_calls = run_with_concurrent_append(
            [rec_known, rec_unknown], rec_extra, 'owner')
        self.assertEqual(status, 200)
        self.assertEqual(owner_calls, 1)
        breakdown = owner_payload['slice_task_summary']['cost_breakdown']
        token_summary = owner_payload['token_summary']
        self.assertEqual(breakdown['total_count'], 2)
        self.assertEqual(token_summary['total_count'], 2)
        self.assertEqual(token_summary['known_count'], 1)
        self.assertEqual(token_summary['tokens']['input_tokens'], 100)
        self.assertEqual(token_summary['tokens']['output_tokens'], 50)
        self.assertEqual(token_summary['tokens']['total_tokens'], 150)
        self.assertEqual(token_summary['token_coverage_ratio'], 0.5)

        v_status, viewer_payload, viewer_calls = run_with_concurrent_append(
            [rec_known], rec_unknown, 'viewer')
        self.assertEqual(v_status, 200)
        self.assertEqual(viewer_calls, 1)
        self.assertTrue(viewer_payload['viewer'])
        self.assertEqual(viewer_payload['token_summary']['total_count'], 1)
        self.assertEqual(
            viewer_payload['token_summary']['token_coverage_bucket'], 'full')

    def _write_local_catalog(self, entries, *, catalog_version='cat-v1'):
        path = resolve_project_runtime_dir(self.root) / 'pricing-catalog.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            'schema': 'pricing-catalog/1',
            'catalog_version': catalog_version,
            'currency': 'USD',
            'entries': entries,
        }), encoding='utf-8')
        return path

    def _raw_record(self, dispatch_id, *, pool, model, token_usage,
                    cost_estimate=None, credit_multiplier=None):
        rec = {
            'ts': int(time.time()),
            'dispatch_id': dispatch_id,
            'project_id': 'sample',
            'role': 'EXEC-E2',
            'pool': pool,
            'model': model,
            'ok': True,
            'duration_ms': 15,
            'token_usage': token_usage,
        }
        if cost_estimate is not None:
            rec['cost_estimate'] = cost_estimate
        if credit_multiplier is not None:
            rec['credit_multiplier'] = credit_multiplier
        return rec

    def _dispatch_route(self, path, query, *, role='owner', slice_map=None):
        self.handler.responses.clear()
        g_cfg = self.root / 'empty-global.json'
        p_cfg = self.root / 'empty-project.json'
        self.handler._resolve_target = lambda selector: (
            self.root, None, {'global_config_path': g_cfg, 'project_config_path': p_cfg}, {})
        smap = self.slice_map if slice_map is None else slice_map
        with patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'load_effective_config', return_value=self.config), \
             patch.object(routes, 'build_verified_dispatch_slice_map', return_value=smap), \
             patch.object(routes, 'list_registered_projects', return_value=[]), \
             patch.object(routes, 'detect_local_connect_urls', return_value=[]), \
             patch.object(routes, 'detect_local_stt_backends', return_value=[]), \
             patch.object(routes, 'run_control_center_scan',
                          return_value={'pools': [], 'models': [], 'scanned_at': 'now'}), \
             patch.object(routes, '_active_cooldowns_list', return_value=[]), \
             patch.object(routes, '_read_actor_role', return_value=role):
            handled = routes.handle_control_center_get(self.handler, path, query, None)
        self.assertTrue(handled)
        return self.handler.responses[-1]

    def test_mapped_slice_four_state_and_credit_alignment_with_local_catalog(self):
        self._write_local_catalog({
            'pool-p:model-p': {'input_per_1m_usd': 10.0, 'output_per_1m_usd': 20.0},
        }, catalog_version='cat-align-1')
        self.slice_map = {f'd-fs-{i}': 'slice-four' for i in range(1, 5)}
        self._write_telemetry([
            self._raw_record('d-fs-1', pool='pool-p', model='model-p', token_usage={
                'usage_source': 'runtime_reported', 'input_tokens': 1000, 'output_tokens': 500, 'total_tokens': 1500},
                credit_multiplier=1.5),
            self._raw_record('d-fs-2', pool='pool-f', model='model-f', token_usage={
                'usage_source': 'runtime_reported', 'input_tokens': 200, 'output_tokens': 100, 'total_tokens': 300},
                cost_estimate={'schema': 'cost-estimate/1', 'usage_source': 'runtime_reported',
                               'cost_source': 'free_tier_policy', 'cost_usd': 0.0},
                credit_multiplier=0.0),
            self._raw_record('d-fs-3', pool='pool-p', model='model-p', token_usage={
                'usage_source': 'runtime_reported', 'total_tokens': 300}),
            self._raw_record('d-fs-4', pool='pool-p', model='model-p', token_usage={
                'usage_source': 'unknown'}),
        ])
        cr_st, cr = self._dispatch_route('/api/v1/control-center/cost-report', {'slice_id': ['slice-four']})
        an_st, an = self._dispatch_route('/api/v1/analytics', {'slice_id': ['slice-four']})
        su_st, su = self._dispatch_route('/api/v1/control-center/summary', {})
        self.assertEqual((cr_st, an_st, su_st), (200, 200, 200))
        expected = {
            'priced_count': 1, 'free_tier_count': 1, 'total_tokens_unsplit_count': 1, 'unknown_count': 1,
            'known_count': 2, 'total_count': 4,
            'known_credit_units': 1.5, 'credit_known_count': 2, 'zero_credit_count': 1,
        }
        self.assertEqual(cr['cost_summary']['total_cost_usd'], 0.02)
        self.assertEqual(cr['cost_breakdown']['known_cost_usd'], 0.02)
        self.assertEqual(an['cost_summary']['known_cost_usd'], 0.02)
        self.assertEqual(su['cost_summary']['known_cost_usd'], 0.02)
        for label, summary in (('cost-report', cr['cost_summary']), ('analytics', an['cost_summary']),
                               ('summary', su['cost_summary'])):
            for k, v in expected.items():
                self.assertEqual(summary[k], v, (label, k))

    def test_concurrent_append_atomic_cost_report_and_analytics_owner_and_viewer(self):
        from synodx.storage.analytics import dispatch_analytics

        self.slice_map = {'d-c1': 'slice-conc', 'd-c2': 'slice-conc'}
        rec_known = self._record('d-c1', cost_usd=1.0, input_tokens=100, output_tokens=50)
        rec_unknown = self._raw_record('d-c2', pool='pool-x', model='model-x',
                                       token_usage={'usage_source': 'unknown'})
        path = resolve_project_runtime_dir(self.root) / 'dispatch-telemetry.jsonl'
        real_load = dispatch_analytics.load_dispatch_telemetry

        for endpoint in ('/api/v1/control-center/cost-report', '/api/v1/analytics'):
            for role in ('owner', 'viewer'):
                self._write_telemetry([rec_known])
                reads = []

                def load_then_append(*args, **kwargs):
                    res = real_load(*args, **kwargs)
                    if kwargs.get('source_kind') != 'watched_exec':
                        reads.append(len(reads))
                        if len(reads) == 1:
                            with path.open('a', encoding='utf-8') as fh:
                                fh.write(json.dumps(rec_unknown, separators=(',', ':')) + '\n')
                    return res

                with patch.object(dispatch_analytics, 'load_dispatch_telemetry', side_effect=load_then_append):
                    status, payload = self._dispatch_route(endpoint, {'slice_id': ['slice-conc']}, role=role)
                self.assertEqual(status, 200, (endpoint, role))
                self.assertEqual(len(reads), 1, (endpoint, role))
                cs = payload['cost_summary']
                if role == 'owner':
                    self.assertEqual(cs['total_count'], 1, (endpoint, role))
                    self.assertEqual(cs['known_count'], 1, endpoint)
                    if endpoint.endswith('cost-report'):
                        self.assertEqual(cs['total_calls'], 1)
                else:
                    total_key = 'total_calls' if endpoint.endswith('cost-report') else 'total_count'
                    self.assertEqual(cs[total_key], 1, (endpoint, role))
                    self.assertEqual(cs['cost_coverage_bucket'], 'full', endpoint)
                    tok = cs if endpoint.endswith('cost-report') else payload['token_summary']
                    self.assertEqual(tok['token_coverage_bucket'], 'full', endpoint)

    def test_three_branch_viewer_report_compatibility(self):
        from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError

        non_empty_obs = {
            'cost_summary': {'known_count': 5, 'total_count': 10, 'cost_coverage_ratio': 0.5},
            'token_summary': {'known_count': 5, 'total_count': 10, 'token_coverage_ratio': 0.5},
            'pool_quotas': {}, 'roster_drift_alerts': [], 'public_prior': {},
        }
        with patch.object(routes, 'build_execution_cost_report',
                          side_effect=CostQuotaPolicyError('prior_bad')), \
             patch.object(routes, '_observability_for_filters', return_value=non_empty_obs):
            st, deg = self._dispatch_route('/api/v1/control-center/cost-report', {}, role='viewer')
        self.assertEqual(st, 200)
        self.assertEqual(deg['cost_summary']['cost_coverage_bucket'], 'none')
        self.assertEqual(deg['cost_summary']['token_coverage_bucket'], 'none')
        self.assertFalse(deg['cost_summary']['has_known_cost'])

        legacy_stub = {
            'schema': 'execution-cost-report/1', 'generated_at': 1, 'since_ts': None,
            'slice_id': None, 'window_days': 30, 'record_count': 20001,
            'config': {'public_prior_loaded': False, 'public_prior_status': 'not_configured', 'enabled_pools': []},
            'cost_summary': {'total_calls': 20001, 'exec_calls': 20001, 'free_call_ratio': 0.0,
                             'cost_coverage_ratio': 1.0, 'token_coverage_ratio': 1.0},
            'strata': {}, 'audit_verdicts': {}, 'runtime_failures': {}, 'audit_rejections': 0, 'by_seat': [],
        }
        obs_match = {
            'cost_summary': {'known_count': 20000, 'total_count': 20001, 'cost_coverage_ratio': 1.0},
            'token_summary': {'known_count': 20000, 'total_count': 20001, 'token_coverage_ratio': 1.0},
            'pool_quotas': {}, 'roster_drift_alerts': [], 'public_prior': {},
        }
        with patch.object(routes, 'build_execution_cost_report', return_value=dict(legacy_stub)), \
             patch.object(routes, '_observability_for_filters', return_value=obs_match):
            st_m, body_m = self._dispatch_route('/api/v1/control-center/cost-report', {}, role='viewer')
        self.assertEqual(st_m, 200)
        self.assertEqual(body_m['cost_summary']['cost_coverage_bucket'], 'partial')
        self.assertEqual(body_m['cost_summary']['token_coverage_bucket'], 'partial')

        obs_mismatch = {
            'cost_summary': {'known_count': 20000, 'total_count': 20002, 'cost_coverage_ratio': 1.0},
            'token_summary': {'known_count': 20000, 'total_count': 20002, 'token_coverage_ratio': 1.0},
            'pool_quotas': {}, 'roster_drift_alerts': [], 'public_prior': {},
        }
        with patch.object(routes, 'build_execution_cost_report', return_value=dict(legacy_stub)), \
             patch.object(routes, '_observability_for_filters', return_value=obs_mismatch), \
             patch.object(routes, 'redact_cost_report_for_viewer',
                          wraps=routes.redact_cost_report_for_viewer) as redact_spy:
            st_mm, _ = self._dispatch_route('/api/v1/control-center/cost-report', {}, role='viewer')
        self.assertEqual(st_mm, 200)
        self.assertIsNone(redact_spy.call_args.kwargs['cost_counts'])
        self.assertIsNone(redact_spy.call_args.kwargs['token_counts'])

    def _http_call(self, base_url, path, *, body=None, headers=None):
        from urllib.error import HTTPError
        from urllib.request import ProxyHandler, Request, build_opener

        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            req_headers['Content-Type'] = 'application/json'
        req = Request(base_url + path, data=data, headers=req_headers)
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=20) as resp:
                return resp.status, resp.read().decode('utf-8')
        except HTTPError as err:
            return err.code, err.read().decode('utf-8')

    def test_five_endpoints_and_sse_viewer_zero_leak_with_local_catalog(self):
        import threading
        from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server

        g_cfg = self.root / 'g.json'
        p_cfg = self.root / 'p.json'
        reg_path = self.root / 'registry.json'
        ledger_path = self.root / 'devices.json'
        g_cfg.write_text('{}', encoding='utf-8')
        p_cfg.write_text(json.dumps({'project_id': 'sample'}), encoding='utf-8')
        self._write_local_catalog({
            'pool-sentinel:model-sentinel': {
                'input_per_1m_usd': 123.4567, 'output_per_1m_usd': 234.5678,
            },
        }, catalog_version='SENTINEL-CAT-VER-991')
        self._write_telemetry([
            self._raw_record('d-sent-1', pool='pool-sentinel', model='model-sentinel', token_usage={
                'usage_source': 'runtime_reported', 'input_tokens': 1000000, 'output_tokens': 0, 'total_tokens': 1000000},
                credit_multiplier=7.6543),
        ])
        server, _ = make_dashboard_server(
            self.root, port=0, global_config_path=g_cfg, project_config_path=p_cfg,
            session_token='sess-tok-zero-leak', registry_path=reg_path,
            device_ledger_path=ledger_path, enable_device_pairing=True, secure_transport=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=5)))
        base = f'http://127.0.0.1:{server.server_port}'
        st, raw = self._http_call(base, '/api/v1/pair/challenge', body={'role': 'viewer', 'ttl_sec': 60},
                                  headers={'X-Synodx-Session-Token': 'sess-tok-zero-leak'})
        self.assertEqual(st, 200, raw)
        ch = json.loads(raw)
        st, raw = self._http_call(base, '/api/v1/pair/complete', body={
            'challenge_id': ch['challenge_id'], 'one_time_code': ch['one_time_code'], 'device_label': 'v'})
        self.assertEqual(st, 200, raw)
        v_headers = {'Authorization': 'Bearer ' + json.loads(raw)['device_token']}
        forbidden = (
            'priced_count', 'known_credit_units', 'catalog_version', 'pricing_catalog', 'cost_usd',
            'SENTINEL-CAT-VER-991', 'pool-sentinel', 'model-sentinel', '123.4567', '234.5678', '7.6543',
        )
        for path in ('/api/v1/plugins', '/api/v1/control-center/summary', '/api/v1/analytics',
                     '/api/v1/control-center/cost-report', '/api/v1/snapshot'):
            status, body = self._http_call(base, path, headers=v_headers)
            self.assertEqual(status, 200, (path, body))
            for needle in forbidden:
                self.assertNotIn(needle, body, (path, needle))
        sse_status, sse_body = self._http_call(base, '/api/v1/events?once=1', headers=v_headers)
        self.assertEqual(sse_status, 200, sse_body)
        self.assertIn('data: ', sse_body)
        for needle in forbidden:
            self.assertNotIn(needle, sse_body, ('sse', needle))

    def test_first_policy_read_passes_isolated_global_dir_across_snapshot_and_routes(self):
        iso_dir = self.root / 'isolated-global-cfg'
        iso_dir.mkdir(parents=True, exist_ok=True)
        g_cfg = iso_dir / 'user-config.json'
        p_cfg = self.root / 'project-config.json'
        g_cfg.write_text('{}', encoding='utf-8')
        p_cfg.write_text('{}', encoding='utf-8')
        self.handler.responses.clear()
        self.handler._resolve_target = lambda selector: (
            self.root, None, {'global_config_path': g_cfg, 'project_config_path': p_cfg}, {})
        with patch.object(snapshot_service, 'load_cost_quota_policy_file',
                          wraps=snapshot_service.load_cost_quota_policy_file) as snap_spy, \
             patch.object(routes, 'load_cost_quota_policy_file',
                          wraps=routes.load_cost_quota_policy_file) as route_spy, \
             patch.object(routes, 'authorize_read', return_value=True), \
             patch.object(routes, 'load_effective_config', return_value=self.config), \
             patch.object(routes, 'build_verified_dispatch_slice_map', return_value={}), \
             patch.object(routes, 'list_registered_projects', return_value=[]), \
             patch.object(routes, 'detect_local_connect_urls', return_value=[]), \
             patch.object(routes, 'detect_local_stt_backends', return_value=[]), \
             patch.object(routes, 'run_control_center_scan',
                          return_value={'pools': [], 'models': [], 'scanned_at': 'now'}), \
             patch.object(routes, '_active_cooldowns_list', return_value=[]), \
             patch.object(routes, '_read_actor_role', return_value='owner'):
            handled = routes.handle_control_center_get(
                self.handler, '/api/v1/analytics', {}, None)
        self.assertTrue(handled)
        self.assertEqual(self.handler.responses[-1][0], 200)
        self.assertTrue(snap_spy.called)
        self.assertTrue(route_spy.called)
        for spy_name, spy in (('snapshot_service', snap_spy), ('routes', route_spy)):
            for call in spy.call_args_list:
                self.assertEqual(call.kwargs.get('global_dir'), iso_dir, spy_name)


if __name__ == '__main__':
    unittest.main()
