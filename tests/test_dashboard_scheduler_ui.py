"""S5-B2 验收：配置中心调度卡片、手机端路由控件、配置路径一致性与六层导入规则。"""
from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.governance.arch_layer_catalog import ARCHITECTURE_LAYERS, OUTER_INTERFACE_MODULES, audit_architecture_catalog_and_imports, classify_module_name
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.interfaces.dashboard.dashboard_snapshot_service import build_dashboard_snapshot, preview_dashboard_config
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.telemetry.watchdog.scheduler_executor_inspector import inspect_project_executors
from synodx.orchestration.scheduler.unified_scheduler_hub import UnifiedSchedulerHub

ROOT = Path(__file__).resolve().parent.parent
RANK = {layer['layer_id']: layer['rank'] for layer in ARCHITECTURE_LAYERS}
L4_MODULES = ('mobile_task_executor_render', 'mobile_task_failover', 'mobile_task_turn_isolation',
              'mobile_task_turn_approval', 'scheduler_hub_capacity', 'unified_scheduler_hub')
L6_MODULES = ('dashboard_scheduler_routes',)


def _rank(stem: str):
    return RANK.get(classify_module_name(stem))


def _sibling_imports(stem: str) -> set[str]:
    path = next((ROOT / 'synodx').rglob(f'{stem}.py'))
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.level == 1:
                found.add(node.module.split('.')[0])
            elif node.level == 0 and node.module.startswith('synodx.'):
                found.add(node.module.rsplit('.', 1)[-1])
    return found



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
