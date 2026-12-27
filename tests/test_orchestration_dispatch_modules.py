"""WP-1: L4 orchestration dispatch extraction contract tests."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx import dispatch_command as dc
from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.dispatch_prompt import DispatchPromptError
from synodx.orchestration import (
    dispatch_title_resolver as dtr,
    escalation_handoff as eh,
    escalation_workspace as ew,
    plan_binding_verifier as pbv,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NEW_MODULES = {
    'plan_binding_verifier': (pbv, [
        '_plan_text', '_inside_root', '_plan_receipt_candidates', '_load_approved_receipt',
        '_resolve_approved_plan_binding', '_safe_read_bounded_head', '_safe_request_subdirs',
        '_ledger_has_plan', '_plan_request_dirs', '_request_ledger_paths',
        '_ledger_plan_digests', '_matching_plans_by_digest', '_unique_plan_by_digest',
        '_load_manifest', '_manifest_binding_for_dir', '_request_dirs_for_slice',
        '_plan_by_approved_manifest',
    ]),
    'dispatch_title_resolver': (dtr, [
        '_strip_file_count', '_extract_plan_titles', '_hit_request_dir',
        '_resolve_exact_plan_titles', '_dispatch_task_file_path',
        '_resolve_dispatch_semantic_titles', '_load_execution_anchor',
        '_RepoRelativeMaterial', '_is_forbidden_unc_or_nul', '_raise_local_target_error',
        '_verify_strict_parent_traversal', '_resolve_safe_local_target',
        '_resolve_actual_read_path', '_repo_rel_if_confined',
    ]),
    'escalation_workspace': (ew, [
        '_norm_escalation_path', '_is_ephemeral_bytecode_cache_path', '_git_capture_bytes',
        '_parse_index_blobs', '_parse_rename_endpoints', '_verify_git_head',
        '_capture_escalation_workspace_state', '_commit_changed_paths',
        '_dict_changed_paths', '_path_allowed_in_writeset', '_escalation_hold',
        '_check_escalation_workspace',
    ]),
    'escalation_handoff': (eh, [
        '_is_git_workspace', '_resolve_git_toplevel', '_maybe_capture_baseline_state',
        '_append_handoff_summary', '_escalation_diff_stat', '_rebuild_handoff_prompt',
        '_prepare_escalation_handoff',
    ]),
}
FORBIDDEN_IMPORTS = frozenset({
    'synodx.dispatch_command', 'synodx.trellis_dispatch_context',
    'synodx.dispatch_governance_gate', 'synodx.dispatch_audit_wave',
})


def _module_path(name: str) -> Path:
    return REPO_ROOT / 'synodx' / 'orchestration' / f'{name}.py'


def _import_targets(tree: ast.Module, package_parts: tuple[str, ...]) -> set[str]:
    from synodx.arch_layer_catalog import _import_targets as catalog_targets
    targets = set()
    for node in ast.walk(tree):
        targets.update(catalog_targets(node, package_parts))
    return targets


class OrchestrationDispatchModuleLayoutTests(unittest.TestCase):
    def test_file_and_function_size_limits(self):
        for name in NEW_MODULES:
            path = _module_path(name)
            src = path.read_text(encoding='utf-8')
            self.assertLessEqual(len(src.splitlines()), 380, name)
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertLessEqual(
                        node.end_lineno - node.lineno + 1, 100, f'{name}:{node.name}')
        dc_path = REPO_ROOT / 'synodx' / 'dispatch_command.py'
        self.assertLessEqual(len(dc_path.read_text(encoding='utf-8').splitlines()), 5550)
        dc_tree = ast.parse(dc_path.read_text(encoding='utf-8'))
        for node in ast.walk(dc_tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(node.end_lineno - node.lineno + 1, 100, node.name)

    def test_architecture_catalog_and_l4_membership(self):
        audit = audit_architecture_catalog_and_imports(REPO_ROOT)
        self.assertTrue(audit['aligned'])
        self.assertEqual(audit['unmapped_modules'], [])
        self.assertEqual(audit['dependency_violations'], [])
        l4 = next(layer for layer in audit['layers']
                  if layer['layer_id'] == '4_pipeline_dag_and_execution')
        for name in NEW_MODULES:
            self.assertIn(f'synodx/orchestration/{name}.py', l4['modules'])

    def test_ast_zero_backrefs_and_acyclic_same_layer(self):
        allowed = {
            'plan_binding_verifier': {'synodx.paths'},
            'dispatch_title_resolver': {
                'synodx.dispatch_analytics', 'synodx.dispatch_prompt',
                'synodx.paths', 'synodx.store_semantic_checkpoints',
                'synodx.orchestration.plan_binding_verifier',
            },
            'escalation_workspace': {
                'synodx.disjoint_writeset_claims',
                'synodx.dispatch_executor_profile',
            },
            'escalation_handoff': {
                'synodx.orchestration.escalation_workspace',
            },
        }
        graph = {}
        for name in NEW_MODULES:
            tree = ast.parse(_module_path(name).read_text(encoding='utf-8'))
            targets = _import_targets(tree, ('synodx', 'orchestration'))
            self.assertFalse(targets & FORBIDDEN_IMPORTS, name)
            prefixes = {'synodx.paths', 'synodx.dispatch_analytics',
                        'synodx.dispatch_prompt', 'synodx.store_semantic_checkpoints',
                        'synodx.disjoint_writeset_claims',
                        'synodx.dispatch_executor_profile'}
            unexpected = {
                t for t in targets
                if t.startswith('synodx.')
                and t not in allowed[name]
                and t not in prefixes
                and not any(t.startswith(f'{p}.') for p in prefixes | allowed[name])
            }
            self.assertEqual(unexpected, set(), name)
            graph[name] = {
                t.split('.')[-1] for t in targets
                if t.startswith('synodx.orchestration.') and t.split('.')[-1] in NEW_MODULES
            }
        visiting, visited = set(), set()

        def visit(node):
            self.assertNotIn(node, visiting, f'same-layer cycle at {node}')
            if node in visited:
                return
            visiting.add(node)
            for nxt in graph[node]:
                visit(nxt)
            visiting.remove(node)
            visited.add(node)

        for node in graph:
            visit(node)

    def test_independent_subprocess_bidirectional_imports(self):
        for order in (0, 1):
            code = (
                'import synodx.dispatch_command as dc\n'
                'from synodx.orchestration import plan_binding_verifier as pbv, '
                'dispatch_title_resolver as dtr, escalation_workspace as ew, '
                'escalation_handoff as eh\n'
                if order == 0 else
                'from synodx.orchestration import plan_binding_verifier as pbv, '
                'dispatch_title_resolver as dtr, escalation_workspace as ew, '
                'escalation_handoff as eh\n'
                'import synodx.dispatch_command as dc\n'
            )
            code += (
                'assert dc._plan_text is pbv._plan_text\n'
                'assert dc._RepoRelativeMaterial is dtr._RepoRelativeMaterial\n'
                'assert dc._norm_escalation_path is ew._norm_escalation_path\n'
                'assert dc._is_git_workspace is eh._is_git_workspace\n'
                'assert dc._capture_escalation_workspace_state.__module__ '
                '== "synodx.dispatch_command"\n'
            )
            proc = subprocess.run(
                [sys.executable, '-B', '-c', code], cwd=str(REPO_ROOT),
                capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_all_50_symbols_exported(self):
        total = 0
        for name, (mod, symbols) in NEW_MODULES.items():
            for symbol in symbols:
                self.assertTrue(hasattr(mod, symbol), f'{name}.{symbol}')
                self.assertTrue(hasattr(dc, symbol), f'dispatch_command.{symbol}')
                total += 1
        self.assertEqual(total, 50)


class OrchestrationDispatchPatchPenetrationTests(unittest.TestCase):
    def test_dispatch_command_subprocess_run_penetrates_git_snapshot_and_toplevel(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:3] == ['git', '-C', 'rev-parse'] or (
                    len(cmd) >= 4 and cmd[0] == 'git' and cmd[1] == '-C'
                    and cmd[3:] == ['rev-parse', '--show-toplevel']):
                return SimpleNamespace(returncode=0, stdout='  /fake/toplevel  \n')
            if cmd == ['git', 'rev-parse', 'HEAD']:
                return SimpleNamespace(returncode=0, stdout='deadbeef\n')
            if cmd[:3] == ['git', 'ls-files', '-s']:
                return SimpleNamespace(returncode=0, stdout=b'100644 abc123 0\tREADME.md\x00')
            if cmd[:3] == ['git', 'status', '--porcelain=v1']:
                return SimpleNamespace(returncode=0, stdout=b'')
            return SimpleNamespace(returncode=0, stdout='')

        snap = {'ok': True, 'entries': {'README.md': 'abc123'}, 'ignored_entries': {},
                'ignored_overflow_count': 0, 'staged_digest': 's1'}
        with mock.patch('synodx.dispatch_command.subprocess.run', side_effect=fake_run):
            with mock.patch.object(
                    dc, 'capture_git_workspace_snapshot', return_value=snap):
                state = dc._capture_escalation_workspace_state(Path('/fake/toplevel'))
                self.assertTrue(state['ok'])
                self.assertEqual(state['head'], 'deadbeef')
                self.assertEqual(state['staged_digest'], 's1')
                self.assertEqual(state['index_blobs'], {'README.md': ('100644', 'abc123')})
                toplevel = dc._resolve_git_toplevel(Path('/fake/toplevel'))
                self.assertEqual(toplevel, Path('/fake/toplevel'))
        self.assertIn(['git', 'rev-parse', 'HEAD'], calls)
        self.assertIn(['git', 'ls-files', '-s', '-z'], calls)
        self.assertIn(['git', 'status', '--porcelain=v1', '-z', '-uall'], calls)
        self.assertIn(
            ['git', '-C', str(Path('/fake/toplevel')), 'rev-parse', '--show-toplevel'],
            calls)

    def test_dispatch_command_capture_state_penetrates_baseline_and_handoff(self):
        root = Path('/fake/toplevel')
        baseline = {'ok': True, 'head': 'H', 'entries': {}, 'index_blobs': {},
                    'rename_endpoints': [], 'ignored_entries': {},
                    'staged_digest': 's1'}
        def fake_run(cmd, **kwargs):
            if cmd[:2] == ['git', '-C']:
                return SimpleNamespace(returncode=0, stdout=f'{root}\n')
            return SimpleNamespace(returncode=0, stdout=b'')

        with mock.patch('synodx.dispatch_command._capture_escalation_workspace_state',
                        return_value=baseline) as patched:
            with mock.patch('synodx.dispatch_command.subprocess.run',
                            side_effect=fake_run):
                state = {'exec_root': root}
                result = dc._maybe_capture_baseline_state(state, None, 2)
                self.assertIs(result, baseline)
                self.assertEqual(state['escalation_git_root'], root)
                self.assertEqual(patched.call_count, 1)

                handoff_state = dict(baseline, exec_root=root,
                                     baseline_workspace_state=baseline,
                                     base_prompt='base')
                trace = {}
                hold = dc._prepare_escalation_handoff(
                    {'verification': {}}, handoff_state, {}, trace, 1,
                    {'role': 'exec', 'pool': 'p', 'model': 'm'}, 'fail')
                self.assertIsNone(hold)
                self.assertTrue(trace['handoff_injected'])
                self.assertEqual(patched.call_count, 2)


class OrchestrationDispatchExceptionSemanticsTests(unittest.TestCase):
    def test_resolve_safe_local_target_default_raises_oserror(self):
        for func in (dc._resolve_safe_local_target, dtr._resolve_safe_local_target):
            with self.assertRaises(OSError) as ctx:
                func('//server/share/forbidden.md')
            self.assertIs(type(ctx.exception), OSError)

    def test_resolve_actual_read_path_raises_dispatch_prompt_error(self):
        for func in (dc._resolve_actual_read_path, dtr._resolve_actual_read_path):
            with self.assertRaises(DispatchPromptError) as ctx:
                func('//server/share/forbidden.md', REPO_ROOT)
            self.assertEqual(ctx.exception.code, 'inline_file_unreadable')

    def test_raise_local_target_error_keeps_dispatch_prompt_error_branch(self):
        with self.assertRaises(DispatchPromptError) as ctx:
            dtr._raise_local_target_error(
                DispatchPromptError, 'bad_path', 'detail', ValueError('cause'))
        self.assertEqual(ctx.exception.code, 'bad_path')
        self.assertIsInstance(ctx.exception.__cause__, ValueError)


if __name__ == '__main__':
    unittest.main()
