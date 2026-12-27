"""S5-B2 验收：配置中心调度卡片、手机端路由控件、配置路径一致性与六层导入规则。"""
from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path

from synodx.arch_layer_catalog import (
    ARCHITECTURE_LAYERS, OUTER_INTERFACE_MODULES, audit_architecture_catalog_and_imports, classify_module_name)
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js
from synodx.dashboard_mobile_voice_ui import get_mobile_voice_and_autopair_js
from synodx.dashboard_scheduler_routing_ui import (
    get_scheduler_routing_client_js, render_scheduler_routing_card_html)
from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_snapshot_service import build_dashboard_snapshot, preview_dashboard_config
from synodx.dashboard_ui_assets import render_dashboard_html
from synodx.layered_config_manager import load_effective_config
from synodx.scheduler_executor_inspector import inspect_project_executors
from synodx.unified_scheduler_hub import UnifiedSchedulerHub

ROOT = Path(__file__).resolve().parent.parent
RANK = {layer['layer_id']: layer['rank'] for layer in ARCHITECTURE_LAYERS}
L4_MODULES = ('mobile_task_executor_render', 'mobile_task_failover', 'mobile_task_turn_isolation',
              'mobile_task_turn_approval', 'scheduler_hub_capacity', 'unified_scheduler_hub')
L6_MODULES = ('dashboard_scheduler_routes', 'dashboard_scheduler_routing_ui',
              'dashboard_mobile_routing_ui', 'dashboard_mobile_routing_recovery_js')


def _rank(stem: str):
    return RANK.get(classify_module_name(stem))


def _sibling_imports(stem: str) -> set[str]:
    tree = ast.parse((ROOT / 'synodx' / f'{stem}.py').read_text(encoding='utf-8'))
    return {node.module.split('.')[0] for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module}


class DashboardSchedulerUiTests(unittest.TestCase):
    def test_dashboard_markup_carries_card_and_mobile_controls(self):
        html = render_dashboard_html('tok', 'demo')
        card = html.index('id="sched-routing-card"')
        view_cfg = html.index('<section id="view-config"')
        self.assertLess(view_cfg, card)
        self.assertIn('data-panel-id="config_center_matrix"',
                      html[view_cfg:html.index('>', view_cfg) + 1])
        tag_start = html.rfind('<details', 0, card)
        tag = html[tag_start:html.index('>', card) + 1]
        self.assertIn('id="sched-routing-card"', tag)
        self.assertNotIn('data-expert-only', tag)
        self.assertNotIn('data-panel-id', tag)
        for marker in ('id="sched-default-route"', 'id="sched-default-pool"', 'id="sched-auto-failover"',
                       'id="sched-max-projects"', 'id="sched-executor-table"', 'id="mobile-routing-controls"'):
            self.assertIn(marker, html)

    def test_idempotency_lifecycle_and_recovery_tokens_shipped(self):
        html = render_dashboard_html('tok', 'demo')
        for marker in ('__coopMobileRoutingHook', 'crypto.randomUUID', 'idempotency_key', '"mob-" + Date.now()',
                       'revision_conflict', '重新发起审批', 'approval_binding_drifted', 'approval_expired', 'requested_pool',
                       'expected_revision', '/api/v1/scheduler/dispatch', '/api/v1/scheduler/routing'):
            self.assertIn(marker, html)

    def test_card_writes_only_through_cas_apis_and_flags_readonly_gaps(self):
        card, script = render_scheduler_routing_card_html(), get_scheduler_routing_client_js()
        self.assertIn('<details id="sched-routing-card"', card)
        self.assertNotIn('data-expert-only="1"', card)
        self.assertNotIn('data-panel-id="config_center_matrix"', card)
        for marker in ('id="sched-default-route"', 'id="sched-default-pool"',
                       'id="sched-auto-failover"', 'id="sched-max-projects"',
                       'id="sched-executor-table"', 'colspan="6"'):
            self.assertIn(marker, card)
        self.assertIn('hub_primary', card)
        for route in ('direct_turn', 'approval_gated'):
            self.assertIn(route, card)
        for marker in ('/api/v1/config/preview', '/api/v1/config/apply', 'expected_sha256',
                       'declared_readonly', 'executor_readonly_not_declared', 'turn-executors.json'):
            self.assertIn(marker, script)
        self.assertNotIn('/api/v1/turns', script)
        mobile = get_mobile_routing_client_js()
        for marker in ('__follow_default__', 'revision_status', 'live_revision',
                       'button.disabled = !row || live == null', 'ensureKey', 'resetKey'):
            self.assertIn(marker, mobile)

    def test_mobile_static_contracts_and_voice_no_fallback(self):
        routing_js, voice_js = get_mobile_routing_client_js(), get_mobile_voice_and_autopair_js()
        self.assertIn('option.value = String(row.project_id);', routing_js)
        self.assertNotIn('option.value = option.textContent', routing_js)
        self.assertIn('当前项目不可提交（实时版本 unknown 或工作树已隔离）', routing_js)
        self.assertIn('/api/v1/scheduler/routing?project=', routing_js)
        self.assertIn('addEventListener("coop:turns-updated"', routing_js)
        self.assertNotIn('typeof routeHook.submit === "function" && routeHook.submit(', voice_js)
        self.assertIn('if (submitting && routeHook && typeof routeHook.submit === "function") {', voice_js)
        self.assertIn('routeHook.submit({prompt: blurtText(), mode: modeValue()})', voice_js)
        self.assertNotIn('if (routeHook.submit({prompt: blurtText(), mode: modeValue()})) input.value = "";', voice_js)

class ConfigPathConsistencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base, self.root = Path(tmp.name), Path(tmp.name) / 'proj'
        (self.root / '.synodx').mkdir(parents=True)
        (self.root / '.synodx' / 'turn-executors.json').write_text(json.dumps([
            {'pool': 'pool-a', 'model_id': 'model-a', 'modes': ['ask'], 'declared_readonly': True,
             'argv_template': ['python', '-c', 'pass'], 'skip_which_check': True}]), encoding='utf-8')
        self.global_path, self.project_path = base / 'global.json', base / 'project.json'
        self.global_path.write_text(json.dumps({
            'schema': 'user-global-config/1', 'dashboard_port': 8765,
            'enforce_pool_gates': False}), encoding='utf-8')
        self.project_path.write_text(json.dumps({
            'schema': 'project-coop-config/1', 'mode': 'active',
            'enforce_pool_gates': False, 'default_pool_enabled': True,
            'scheduler_routing': {'default_route': 'approval_gated', 'default_preferred_pool': 'pool-a',
                'allow_auto_failover': False, 'max_concurrent_projects': 5}}), encoding='utf-8')

    def _effective(self) -> dict:
        return load_effective_config(self.root, global_config_path=self.global_path,
                                     project_config_path=self.project_path)['effective']

    def test_preview_inspector_and_hub_share_custom_paths(self):
        effective = self._effective()
        self.assertEqual(effective['scheduler_routing']['default_route'], 'approval_gated')
        preview = preview_dashboard_config(self.root, {'scheduler_routing': {'max_concurrent_projects': 3}},
            global_config_path=self.global_path, project_config_path=self.project_path)
        self.assertEqual(preview['next_effective']['scheduler_routing']['max_concurrent_projects'], 3)
        report = inspect_project_executors(self.root, effective)
        self.assertEqual((report['ready_count'], report['executors'][0]['declared_readonly']), (1, True))
        hub = UnifiedSchedulerHub(self.root, project_entries=[{'project_id': 'proj', 'target_root': str(self.root)}],
            config_paths={'global_config_path': self.global_path, 'project_config_path': self.project_path})
        self.assertEqual(hub._effective()['scheduler_routing']['max_concurrent_projects'], 5)
        bridge = hub._projects['proj'].bridge
        self.assertEqual(Path(bridge._config_paths['global_config_path']), self.global_path)
        self.assertEqual(Path(bridge._config_paths['project_config_path']), self.project_path)
        self.assertEqual(build_dashboard_snapshot(self.root, global_config_path=self.global_path,
            project_config_path=self.project_path)['config_view']['effective']['scheduler_routing']['default_route'], 'approval_gated')

    def test_dashboard_server_wires_config_paths_into_hub(self):
        server, _token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path, project_config_path=self.project_path,
            registry_path=self.root.parent / 'registry.json')
        self.addCleanup(server.server_close)
        hub = server.coop_state['scheduler_hub']
        self.assertEqual(hub._effective()['scheduler_routing']['default_route'], 'approval_gated')


class LayerImportRuleTests(unittest.TestCase):
    def test_new_modules_respect_their_layer(self):
        self.assertEqual(_rank('scheduler_routing_policy'), 2)
        self.assertEqual({name for name in _sibling_imports('scheduler_routing_policy') if (_rank(name) or 0) > 2}, set())
        self.assertTrue(all((_rank(name) or 0) <= 3 for name in _sibling_imports('layered_config_persistence')))
        for stem in L4_MODULES:
            self.assertEqual(_rank(stem), 4, stem)
            self.assertEqual({name for name in _sibling_imports(stem) if (_rank(name) or 0) > 4}, set(), stem)
        self.assertTrue(all((_rank(name) or 0) <= 5 for name in _sibling_imports('scheduler_executor_inspector')))

    def test_approval_module_never_imports_executor_or_turn_store(self):
        imports = _sibling_imports('mobile_task_turn_approval')
        self.assertNotIn('mobile_task_executor', imports)
        self.assertNotIn('mobile_task_turn_store', imports)

    def test_layer_six_interfaces_and_catalog_alignment(self):
        for stem in L6_MODULES:
            self.assertIn(stem, OUTER_INTERFACE_MODULES)
            self.assertEqual(_rank(stem), 6)
        result = audit_architecture_catalog_and_imports(ROOT)
        pkg = ROOT / "synodx"
        expected_count = len([p for p in pkg.rglob("*.py") if not any(
            part.startswith(".") or part in {"__pycache__", "dashboard_static"}
            for part in p.relative_to(pkg).parts[:-1])])
        self.assertTrue(result['aligned'], result)
        self.assertEqual((result['total_modules'], result['unmapped_modules']), (expected_count, []))
        self.assertEqual(sum(layer['module_count'] for layer in result['layers']), expected_count)


if __name__ == '__main__':
    unittest.main()
