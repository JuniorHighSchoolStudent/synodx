"""Regression tests for json_map probe, global fallback, JSON-safe preview, and weighted exec dispatch."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from synodx.capability_discovery_allocator import allocate_diverse_topology
from synodx.dashboard_control_center_layout import render_control_center_panel_html
from synodx.dashboard_control_center_routes import run_control_center_scan
from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_server import make_dashboard_server
from synodx.layered_config_manager import preview_config_patch
from synodx.mobile_task_executor import select_turn_executor
from synodx.runtime_model_probe import load_probe_specs, probe_all_pools, probe_pool


def _cmd(code: str) -> dict:
    return {'kind': 'command', 'argv': [sys.executable, '-c', code], 'timeout_sec': 15}


def _http(port: int, path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode('utf-8')
    headers = {'X-Synodx-Session-Token': token}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8'))


def _candidate(pool: str, model: str, family: str, tier: str) -> dict:
    is_exec = tier.startswith('tier_e')
    return {
        'profile_id': f'{pool}:{model}', 'runtime_id': pool,
        'model_id': model, 'exact_model_id': model,
        'permission_set_id': 'verified_isolated_worktree_write' if is_exec else 'readonly_zero_shell_zero_write',
        'origin_family': family, 'backend_pool_id': pool, 'model_source': 'official',
        'tier': tier,
        'evidence_tier': 'verified_isolated_write' if is_exec else 'verified_readonly_invocation',
        'handshake_passed': True, 'available': True, 'quota_exhausted': False,
        'expires_at': 100, 'credit_multiplier': 0.2 if is_exec else 0.5,
    }


def _seed_preview_fixture(tmp: str) -> tuple[Path, Path, Path, Path, list[dict]]:
    root, base = Path(tmp) / 'repo', Path(tmp)
    root.mkdir()
    cands = [
        _candidate('pool-a', 'exec-a', 'fam-a', 'tier_e1'),
        _candidate('pool-b', 'exec-b', 'fam-b', 'tier_e2'),
        _candidate('pool-c', 'audit-c', 'fam-c', 'tier_s1'),
        _candidate('pool-d', 'audit-d', 'fam-d', 'tier_s1'),
        _candidate('pool-e', 'audit-e', 'fam-e', 'tier_s1'),
        _candidate('pool-f', 'audit-f', 'fam-f', 'tier_s1'),
        _candidate('pool-g', 'audit-g', 'fam-g', 'tier_s1'),
    ]
    cpath = base / 'candidates.json'
    cpath.write_text(json.dumps({'candidates': cands}), encoding='utf-8')
    return root, base / 'home' / 'user-config.json', root / 'coordination' / 'project-config.json', cpath, cands


class ProbeFallbackAndPreviewJsonTests(unittest.TestCase):
    def test_json_map_probe_parses_kimi_provider_list_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'config.toml'
            cfg.write_text('default_model = "kimi-code/kimi-for-coding"\n', encoding='utf-8')
            payload = {
                'providers': {'managed:kimi-code': {'type': 'kimi'}},
                'models': {
                    'kimi-code/k3.1-pro': {'provider': 'managed:kimi-code', 'displayName': 'K3.1 Pro'},
                    'kimi-code/kimi-for-coding': {'provider': 'managed:kimi-code', 'displayName': 'K2.8 Preview'},
                    'kimi-code/skip-me': {'provider': 'other', 'displayName': 'Skip'},
                },
            }
            spec = {
                'pool': 'kimi-code-pool',
                'source': _cmd(f'print({json.dumps(json.dumps(payload))})'),
                'parse': {'kind': 'json_map', 'map_key': 'models', 'label_key': 'displayName',
                          'where': {'provider': 'managed:kimi-code'}},
                'default': {'kind': 'text_file_regex', 'path': str(cfg),
                            'pattern': r'(?m)^\s*default_model\s*=\s*"([^"]+)"'},
                'family_rules': [{'prefix': 'kimi', 'family': 'moonshot-kimi'}],
                'tier_rules': [{'contains': 'k3.1-pro', 'tier': 'tier_s1'},
                               {'contains': 'kimi-for-coding', 'tier': 'tier_s2'}],
            }
            result = probe_pool(spec)
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(result['default_model'], 'kimi-code/kimi-for-coding')
            self.assertEqual([m['model_id'] for m in result['models']],
                             ['kimi-code/k3.1-pro', 'kimi-code/kimi-for-coding'])
            self.assertEqual(result['models'][0]['label'], 'K3.1 Pro')
            self.assertEqual(result['models'][0]['capability_tier'], 'tier_s1')

    def test_new_project_falls_back_to_global_probe_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            new_proj = base / 'new-project'
            (new_proj / '.git').mkdir(parents=True)
            global_probes = base / 'home' / 'model-probes.json'
            global_probes.parent.mkdir(parents=True)
            spec = {'pool': 'pool-a', 'source': _cmd('print("model: m-live")'),
                    'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'}}
            global_probes.write_text(json.dumps({'schema': 'model-probes/1', 'probes': [spec]}), encoding='utf-8')
            self.assertEqual(load_probe_specs(new_proj), [])
            self.assertEqual([s['pool'] for s in load_probe_specs(new_proj, fallback_paths=(global_probes,))], ['pool-a'])
            probed = probe_all_pools(new_proj, fallback_paths=(global_probes,))
            self.assertEqual(probed['pool-a']['models'][0]['model_id'], 'm-live')
            scan = run_control_center_scan(new_proj, effective_config={}, fallback_probe_paths=(global_probes,))
            self.assertEqual([m['model_id'] for m in scan['models']], ['m-live'])

    def test_preview_and_apply_over_http_serialize_tainted_families(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, g_path, p_path, cpath, cands = _seed_preview_fixture(tmp)
            direct = preview_config_patch(
                root, {'pool_usage_weights': {'pool-a': 3}}, target_scope='project',
                global_config_path=g_path, project_config_path=p_path, candidates=cands)
            self.assertIsInstance(direct['allocation_preview']['allocation']['tainted_families'], list)
            json.dumps(direct)
            server, token = make_dashboard_server(
                root, port=0, global_config_path=g_path, project_config_path=p_path,
                candidates_path=cpath, registry_path=Path(tmp) / 'registry.json')
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                port = server.server_address[1]
                patch = {'pool_usage_weights': {'pool-a': 3}, 'pool_preferred_models': {'pool-a': ['exec-a']}}
                st, prev = _http(port, '/api/v1/config/preview', token, {'patch': patch, 'target_scope': 'project'})
                self.assertEqual(st, 200)
                self.assertIsInstance(prev['allocation_preview']['allocation']['tainted_families'], list)
                st2, applied = _http(port, '/api/v1/config/apply', token, {
                    'patch': patch, 'target_scope': 'project', 'expected_sha256': prev['base_sha256']})
                self.assertEqual(st2, 200)
                self.assertTrue(applied.get('applied_sha256'))
                saved = json.loads(p_path.read_text(encoding='utf-8'))
                self.assertEqual(saved['pool_usage_weights']['pool-a'], 3)
                self.assertEqual(saved['pool_preferred_models']['pool-a'], ['exec-a'])
            finally:
                server.shutdown()
                server.server_close()

    def test_weighted_exec_matrix_and_turn_selector_spread_across_all_eligible_pools(self):
        cands = [
            _candidate('pool-heavy', 'm-h1', 'fam-a', 'tier_e1'),
            _candidate('pool-heavy', 'm-h2', 'fam-b', 'tier_e2'),
            _candidate('pool-light', 'm-l1', 'fam-c', 'tier_e1'),
            _candidate('pool-third', 'm-t1', 'fam-d', 'tier_e2'),
        ]
        al = allocate_diverse_topology(
            cands, exec_roles=('EXEC-E1', 'EXEC-E2'), audit_roles=(), now_ts=0,
            pool_usage_weights={'pool-heavy': 4.0, 'pool-light': 2.0, 'pool-third': 2.0})
        self.assertEqual(len(al['backend_pool_usage']), 2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / '.synodx' / 'model-probes-cache.json'
            cache.parent.mkdir(parents=True)
            cache.write_text(json.dumps({'schema': 'model-probes-cache/1', 'results': {
                'pool-heavy': {'status': 'ok', 'models': [{'model_id': 'h-e1', 'capability_tier': 'tier_e1'}]},
                'pool-light': {'status': 'ok', 'models': [{'model_id': 'l-e1', 'capability_tier': 'tier_e1'}]},
            }}), encoding='utf-8')
            execs = [
                {'pool': p, 'modes': ['work'], 'argv_template': [sys.executable, '-m', '{model}'],
                 'skip_which_check': True}
                for p in ('pool-heavy', 'pool-light')
            ]
            cfg = {'pool_usage_weights': {'pool-heavy': 4.0, 'pool-light': 2.0}, 'default_pool_enabled': True}
            usage = {}
            for _ in range(6):
                picked = select_turn_executor(root, mode='work', effective_config=cfg, executors=execs,
                                              prior_usage=usage, exec_tier='tier_e1')
                usage[picked['pool']] = usage.get(picked['pool'], 0) + 1
            self.assertEqual(usage, {'pool-heavy': 4, 'pool-light': 2})

    def test_control_center_ui_targets_active_project_and_places_status_above_matrix(self):
        js = get_control_center_client_js()
        self.assertIn('withProject("/api/v1/discover/scan")', js)
        self.assertIn('{project_id: project}', js)
        self.assertIn('switcher.addEventListener("change"', js)
        self.assertIn('保存中…', js)
        html = render_control_center_panel_html()
        self.assertLess(html.index('id="cc-model-policy-output"'), html.index('id="cc-pool-model-matrix"'))


if __name__ == '__main__':
    unittest.main()
