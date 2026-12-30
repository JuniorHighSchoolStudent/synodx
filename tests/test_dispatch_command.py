"""Behavior tests for the host-agnostic ``dispatch`` subcommand."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

from synodx.orchestration.dispatch import dispatch_probe
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, summarize_dispatch_analytics
from synodx.interfaces.cli.dispatch_command import _load_executors, _seat_credit_multiplier, _use_global_executor_fallbacks, _use_global_fallbacks, _use_global_probe_fallbacks
from synodx.orchestration.dispatch.dispatch_executor_profile import match_executor_profile
from synodx.policy.config.layered_config_manager import apply_config_patch

_ECHO_SHA = (
    'import hashlib, sys\n'
    'data = sys.stdin.buffer.read()\n'
    'sys.stdout.write("SHA256:" + hashlib.sha256(data).hexdigest())\n'
)
_APPROVAL_FAIL = 'import sys\nsys.stdout.write("approval request failed\\n")\n'
_SILENT = 'import sys\n'
_LONG_STDERR = (
    'import sys\n'
    'sys.stderr.write("quota exceeded" + "x" * 1200)\n'
    'sys.stdout.write("done")\n'
)
_NOW = 12345


def make_project(root: Path, *, audit_families=5, executor_script=None,
                 executor_extra=None, exec_tier='tier_e2', audit_tier='tier_s1',
                 project_config=None):
    base = root / '.git' / 'synodx'
    base.mkdir(parents=True, exist_ok=True)
    script = root / 'fake-executor.py'
    script.write_text(executor_script or _ECHO_SHA, encoding='utf-8')
    models = [{'pool': 'pool-exec', 'model_id': 'model-exec', 'runtime': 'pool-exec',
               'origin_family': 'fam-exec', 'capability_tier': exec_tier,
               'model_source': 'official'}]
    for index in range(audit_families):
        models.append({'pool': f'pool-r{index}', 'model_id': f'model-r{index}',
                       'runtime': f'pool-r{index}', 'origin_family': f'fam-r{index}',
                       'capability_tier': audit_tier, 'model_source': 'official'})
    (base / 'discovered-models.json').write_text(
        json.dumps({'models': models}), encoding='utf-8')
    executor = {'pool': 'pool-exec', 'model_id': 'model-exec', 'modes': ['ask', 'work'],
                'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}
    if executor_extra:
        executor.update(executor_extra)
    auditors = [{'pool': model['pool'], 'model_id': model['model_id'],
                 'argv_template': [sys.executable, str(script)],
                 'stdin_mode': 'prompt', 'modes': ['ask'],
                 'declared_readonly': True} for model in models[1:]]
    (base / 'turn-executors.json').write_text(
        json.dumps({'executors': [executor] + auditors}), encoding='utf-8')
    config = {'project_id': 'sample', 'quorum_min_reviewers': 3,
              'quorum_min_supervisors': 2}
    if project_config:
        config.update(project_config)
    payload = {'schema': 'project-coop-config/1', **config}
    if payload.get('mode') == 'observe':
        (base / 'project-config.json').write_text(
            json.dumps(payload), encoding='utf-8')
    else:
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(root, payload, config_path=base / 'project-config.json',
                                 project_id=str(config.get('project_id') or 'sample'))


def write_quota_evidence(root: Path, *, audit_families=5) -> str:
    """Explicit caller-declared quota/cost rows for every project model."""
    names = [('pool-exec', 'model-exec')] + [
        (f'pool-r{index}', f'model-r{index}') for index in range(audit_families)]
    rows = [{'pool': pool, 'model': model, 'quota_exhausted': False,
             'credit_multiplier': 0.8} for pool, model in names]
    path = root / 'quota.json'
    path.write_text(json.dumps(rows), encoding='utf-8')
    return str(path)


def seed_evidence(root: Path, *, audit_families=5, skip_audit=(), now=12000, ttl=3600):
    record_evidence(root, pool='pool-exec', model='model-exec',
                    evidence_tier='verified_isolated_write', now_ts=now, ttl_seconds=ttl)
    for index in range(audit_families):
        if index in skip_audit:
            continue
        record_evidence(root, pool=f'pool-r{index}', model=f'model-r{index}',
                        evidence_tier='verified_readonly_invocation', now_ts=now,
                        ttl_seconds=ttl)


class DispatchCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake_home = self.root / '_isolated_home'
        self.fake_home.mkdir(parents=True, exist_ok=True)
        env_patch = mock.patch.dict(
            os.environ,
            {'HOME': str(self.fake_home), 'USERPROFILE': str(self.fake_home)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        self.parser = argparse.ArgumentParser()
        register_product_subcommands(
            self.parser.add_subparsers(dest='command', required=True))

    def write_task(self, text='请实现功能并总结变更。'):
        path = self.root / 'task.md'
        path.write_text(text, encoding='utf-8')
        return str(path)

    def run_dispatch(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(
                self.parser.parse_args(('dispatch', *argv)))
        return code, json.loads(output.getvalue())

    def base_argv(self, *extra, audit_families=5, quota=None):
        path = (write_quota_evidence(self.root, audit_families=audit_families)
                if quota is None else self.write_json('quota.json', quota))
        return ('--task-file', self.write_task(), '--exec-roles', 'EXEC-E2',
                '--project-root', str(self.root), '--now-ts', str(_NOW),
                '--quota-evidence', path, *extra)

    def no_quota_argv(self):
        return ('--task-file', self.write_task(), '--exec-roles', 'EXEC-E2',
                '--project-root', str(self.root), '--now-ts', str(_NOW))

    def write_json(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding='utf-8')
        return str(path)

    def costless_quota_rows(self, audit_families=5):
        """Quota rows without cost so layered config multipliers drive pricing."""
        names = [('pool-exec', 'model-exec')] + [
            (f'pool-r{index}', f'model-r{index}') for index in range(audit_families)]
        return [{'pool': pool, 'model': model, 'quota_exhausted': False}
                for pool, model in names]

    def test_config_credit_multipliers_drive_selection_and_receipt(self):
        make_project(self.root, project_config={'model_credit_multipliers': {
            'model-exec': 0.4, 'tier_s1': 0.6}})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(
            *self.base_argv(quota=self.costless_quota_rows()))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertEqual(receipt['cost_routing'], {
            'max_credit_multiplier': {'value': 0.85, 'source': 'allocate_default'},
            'config_credit_entries': 2})
        exec_row = receipt['allocation']['exec_assignments']['EXEC-E2']
        self.assertEqual((exec_row['credit_multiplier'], exec_row['cost_source']),
                         (0.4, 'config_model'))
        audit_costs = {row['credit_multiplier']
                       for row in receipt['allocation']['audit_assignments'].values()}
        self.assertEqual(audit_costs, {0.6})

    def test_cli_max_credit_multiplier_caps_seats_and_receipt_holds(self):
        make_project(self.root, project_config={'model_credit_multipliers': {
            'model-exec': 0.4, 'tier_s1': 0.6}})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(
            *self.base_argv('--max-credit-multiplier', '0.5',
                            quota=self.costless_quota_rows()))
        self.assertEqual(code, 1)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'insufficient_distinct_audit_families')
        self.assertEqual(receipt['cost_routing'], {
            'max_credit_multiplier': {'value': 0.5, 'source': 'explicit'},
            'config_credit_entries': 2})

    def test_allocation_success_and_receipt(self):
        make_project(self.root)
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 0)
        self.assertEqual(receipt['status'], 'dispatched')
        seat = receipt['seats']['execution'][0]
        self.assertEqual((seat['pool'], seat['model'], seat['family']),
                         ('pool-exec', 'model-exec', 'fam-exec'))
        self.assertEqual(seat['evidence'], {
            'evidence_tier': 'verified_isolated_write', 'recorded_at': 12000,
            'expires_at': 15600, 'source': 'fresh'})
        self.assertEqual([row['role'] for row in receipt['seats']['audit']],
                         ['REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2'])
        families = {row['family'] for row in receipt['seats']['audit']}
        self.assertNotIn('fam-exec', families)
        self.assertEqual(len(families), 5)
        self.assertEqual(receipt['execution']['semantic_state'], 'ok')
        self.assertEqual(receipt['execution']['non_interactive']['status'], 'unknown')
        expected = hashlib.sha256(
            '请实现功能并总结变更。'.encode('utf-8')).hexdigest()
        self.assertEqual(receipt['prompt']['sha256'], expected)
        self.assertEqual(
            receipt['output']['sha256'],
            hashlib.sha256(('SHA256:' + expected).encode('utf-8')).hexdigest())

    def test_quorum_recorded_from_config_layer(self):
        make_project(self.root, audit_families=3,
                     project_config={'quorum_min_reviewers': 2,
                                     'quorum_min_supervisors': 1})
        seed_evidence(self.root, audit_families=3)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 0)
        self.assertEqual(receipt['quorum']['origin'], 'config')
        self.assertEqual(receipt['quorum']['reviewers'], 2)
        self.assertEqual(receipt['quorum']['supervisors'], 1)
        source = receipt['quorum']['config_source']['quorum_min_reviewers']
        self.assertEqual(source['layer'], 'project')
        self.assertEqual(source['sha256'], hashlib.sha256(
            (self.root / '.git' / 'synodx' / 'project-config.json').read_bytes()
        ).hexdigest())
        self.assertEqual([row['role'] for row in receipt['seats']['audit']],
                         ['REVIEW-1', 'REVIEW-2', 'SUP-1'])

    def test_hold_when_audit_families_insufficient(self):
        make_project(self.root, audit_families=2)
        seed_evidence(self.root, audit_families=2)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 1)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'insufficient_distinct_audit_families')
        gaps = receipt['hold']['gaps']
        self.assertEqual(gaps[0]['kind'], 'audit_family_shortfall')
        self.assertEqual(gaps[0]['required_seats'], 5)
        self.assertEqual(gaps[0]['available_families'], ['fam-r0', 'fam-r1'])

    def test_gated_pool_excluded_from_seats(self):
        make_project(self.root, project_config={
            'pool_gates': {'pool-r0': {'enabled': False, 'reason': 'paused'}}})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 1)
        self.assertEqual(receipt['hold']['code'], 'insufficient_distinct_audit_families')
        deselected = receipt['gate_summary']['deselected']
        self.assertEqual(deselected[0]['model_id'], 'model-r0')
        self.assertEqual(deselected[0]['deselection_reason'], 'disabled_by_pool_gate')
        self.assertEqual(receipt['gate_summary']['disabled_pools'], ['pool-r0'])
        self.assertEqual(gap_families(receipt), ['fam-r1', 'fam-r2', 'fam-r3', 'fam-r4'])

    def test_author_family_excluded_from_audit_seats(self):
        make_project(self.root, audit_families=6)
        seed_evidence(self.root, audit_families=6)
        code, receipt = self.run_dispatch(
            *self.base_argv('--author-family', 'fam-r2', audit_families=6))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['author_families'], ['fam-r2'])
        families = {row['family'] for row in receipt['seats']['audit']}
        self.assertNotIn('fam-r2', families)
        self.assertEqual(len(families), 5)

    def test_effective_tainted_families_without_author_family(self):
        make_project(self.root)
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 0)
        self.assertEqual(receipt['author_families'], [])
        exec_families = {seat['family'] for seat in receipt['seats']['execution']}
        effective = receipt['effective_tainted_families']
        self.assertEqual(set(effective), exec_families)
        self.assertEqual(set(effective), set(receipt['allocation']['tainted_families']))
        self.assertEqual(effective, sorted(effective))

    def test_effective_tainted_families_includes_author_family(self):
        make_project(self.root, audit_families=6)
        seed_evidence(self.root, audit_families=6)
        code, receipt = self.run_dispatch(
            *self.base_argv('--author-family', 'fam-r2', audit_families=6))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['author_families'], ['fam-r2'])
        exec_families = {seat['family'] for seat in receipt['seats']['execution']}
        expected = sorted(exec_families | {'fam-r2'})
        self.assertEqual(receipt['effective_tainted_families'], expected)

    def test_non_interactive_supported_appends_declared_argv(self):
        make_project(self.root,
                     executor_extra={'non_interactive': {'argv': ['--yes']}})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 0)
        capability = receipt['execution']['non_interactive']
        self.assertEqual(capability['status'], 'supported')
        self.assertEqual(list(capability['argv']), ['--yes'])
        self.assertEqual(receipt['execution']['semantic_state'], 'ok')

    def test_non_interactive_unsupported_refuses_run(self):
        make_project(self.root, executor_extra={'non_interactive': 'unsupported'})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 2)
        self.assertEqual(receipt['status'], 'non_interactive_unsupported')
        self.assertEqual(receipt['execution']['non_interactive']['status'],
                         'unsupported')
        self.assertIsNone(receipt['execution']['exit_code'])
        self.assertEqual(len(receipt['seats']['execution']), 1)

    def test_semantic_false_positive_not_success(self):
        make_project(self.root, executor_script=_APPROVAL_FAIL,
                     executor_extra={'semantic_failure_patterns':
                                     ['approval request failed']})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 2)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertEqual(receipt['execution']['semantic_state'], 'semantic_error')
        self.assertEqual(receipt['execution']['exit_code'], 0)

    def test_empty_reply_is_semantic_error(self):
        make_project(self.root, executor_script=_SILENT)
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 2)
        self.assertEqual(receipt['execution']['semantic_state'], 'semantic_error')
        self.assertEqual(receipt['execution']['error_code'], 'empty_reply')

    def test_inline_materials_and_utf8_prompt_bytes(self):
        make_project(self.root)
        seed_evidence(self.root)
        material = self.root / 'material.md'
        material.write_text('内联材料：中文内容 123', encoding='utf-8')
        task = self.write_task('任务：审阅以下材料。')
        argv = ('--task-file', task, '--inline-file', str(material),
                '--exec-roles', 'EXEC-E2', '--project-root', str(self.root),
                '--now-ts', str(_NOW),
                '--quota-evidence', write_quota_evidence(self.root))
        code, receipt = self.run_dispatch(*argv)
        self.assertEqual(code, 0)
        material_bytes = '内联材料：中文内容 123'.encode('utf-8')
        digest = hashlib.sha256(material_bytes).hexdigest()
        self.assertEqual(receipt['materials'],
                         [{'path': 'material.md', 'sha256': digest,
                           'bytes': len(material_bytes)}])
        composed = ('任务：审阅以下材料。\n'
                    f'===== FILE material.md (sha256 {digest}) =====\n'
                    '内联材料：中文内容 123\n').encode('utf-8')
        self.assertEqual(receipt['prompt']['sha256'],
                         hashlib.sha256(composed).hexdigest())
        self.assertEqual(
            receipt['output']['sha256'],
            hashlib.sha256(('SHA256:' + receipt['prompt']['sha256'])
                           .encode('utf-8')).hexdigest())

    def test_retests_only_expired_evidence(self):
        make_project(self.root, audit_families=6)
        seed_evidence(self.root, audit_families=6)
        record_evidence(self.root, pool='pool-r0', model='model-r0',
                        evidence_tier='verified_readonly_invocation', now_ts=1,
                        ttl_seconds=100)
        # 负例：仅 r0 在探测阶段丢失 ask 执行器，其余匹配委托真实实现。
        real_match = dispatch_probe.match_executor_profile

        def match_without_r0(executors, pool, model, **kwargs):
            if pool == 'pool-r0' and model == 'model-r0':
                return None
            return real_match(executors, pool, model, **kwargs)

        with mock.patch.object(dispatch_probe, 'match_executor_profile',
                               side_effect=match_without_r0):
            code, receipt = self.run_dispatch(*self.base_argv(audit_families=6))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['retests'], [{
            'pool': 'pool-r0', 'model': 'model-r0',
            'evidence_tier': 'verified_readonly_invocation', 'reason': 'expired',
            'probed': True,
            'probe': {'ok': False, 'failure_reason': 'executor_profile_missing'}}])
        self.assertEqual(len(receipt['seats']['audit']), 5)

    def test_explicit_empty_audit_roles(self):
        make_project(self.root)
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv('--audit-roles', ''))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['seats']['audit'], [])
        self.assertEqual(receipt['quorum'], {'origin': 'explicit', 'roles': []})

    def test_missing_task_file_is_invalid_request(self):
        make_project(self.root)
        code, receipt = self.run_dispatch(
            '--task-file', str(self.root / 'nope.md'), '--exec-roles', 'EXEC-E2',
            '--project-root', str(self.root))
        self.assertEqual(code, 2)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')

    def test_missing_quota_evidence_holds_with_visible_skip(self):
        make_project(self.root)
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.no_quota_argv())
        self.assertEqual(code, 1)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['quota_evidence']['declared_entries'], 0)
        skips = receipt['skipped']['quota_or_cost']
        self.assertEqual({row['reason'] for row in skips}, {'quota_evidence_missing'})
        self.assertEqual(len(skips), 6)

    def test_quota_entries_without_cost_or_invalid_fail_closed(self):
        make_project(self.root)
        seed_evidence(self.root)
        partial = [{'pool': 'pool-exec', 'model': 'model-exec',
                    'quota_exhausted': False}]
        code, receipt = self.run_dispatch(*self.base_argv(quota=partial))
        self.assertEqual(code, 1)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual({row['reason'] for row in receipt['skipped']['quota_or_cost']},
                         {'quota_evidence_missing', 'cost_evidence_missing'})
        malformed = [{'pool': 'pool-exec', 'model': 'model-exec'}]
        code, receipt = self.run_dispatch(*self.base_argv(quota=malformed))
        self.assertEqual(code, 2)
        self.assertEqual(receipt['status'], 'invalid_dispatch_request')
        self.assertEqual(receipt['code'], 'quota_evidence_invalid')

    def test_enforce_exec_le_audit_default_then_config_disable(self):
        make_project(self.root, exec_tier='tier_e1', audit_tier='tier_s',
                     project_config={'audit_role_min_tiers': {
                         'REVIEW': 'tier_s', 'SUP': 'tier_s'}})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 1)
        self.assertEqual(receipt['status'], 'hold')
        self.assertEqual(receipt['hold']['code'], 'exec_exceeds_audit')
        self.assertIsNone(receipt['enforce_exec_le_audit_declared'])
        self.assertTrue(receipt['enforce_exec_le_audit_effective'])
        self.assertEqual(receipt['enforce_exec_le_audit_source'], 'dispatch_default')
        apply_config_patch(self.root, {'capability_evidence_policy': {
            'enforce_exec_le_audit': False}}, require_cas=False)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 0)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertFalse(receipt['enforce_exec_le_audit_declared'])
        self.assertFalse(receipt['enforce_exec_le_audit_effective'])
        self.assertEqual(receipt['enforce_exec_le_audit_source'], 'config')

    def test_enforce_exec_le_audit_declared_true_reports_config_source(self):
        make_project(self.root, exec_tier='tier_e1', audit_tier='tier_s1',
                     project_config={'capability_evidence_policy': {
                         'enforce_exec_le_audit': True}})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 0)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertTrue(receipt['enforce_exec_le_audit_declared'])
        self.assertTrue(receipt['enforce_exec_le_audit_effective'])
        self.assertEqual(receipt['enforce_exec_le_audit_source'], 'config')

    def test_enforce_exec_le_audit_false_keeps_floor_and_flagship_sup_gates(self):
        task = self.write_task()

        def run(root, project_config):
            make_project(root, exec_tier='tier_e1', audit_tier='tier_s',
                         project_config=project_config)
            seed_evidence(root)
            return self.run_dispatch(
                '--task-file', task, '--exec-roles', 'EXEC-E2',
                '--project-root', str(root), '--now-ts', str(_NOW),
                '--quota-evidence', write_quota_evidence(root))

        relax_root = self.root / 'relax_relative'
        code, receipt = run(relax_root, {
            'tier_taxonomy_version': 2,
            'audit_role_min_tiers': {'REVIEW': 'tier_s2', 'SUP': 'tier_s2'},
            'capability_evidence_policy': {'enforce_exec_le_audit': False},
        })
        self.assertEqual((code, receipt['status']), (0, 'dispatched'))
        self.assertFalse(receipt['enforce_exec_le_audit_effective'])
        self.assertEqual(receipt['seats']['execution'][0]['tier'], 'tier_e1')
        self.assertEqual({row['tier'] for row in receipt['seats']['audit']},
                         {'tier_s2'})

        floor_root = self.root / 'min_tiers'
        code, receipt = run(floor_root, {
            'tier_taxonomy_version': 2,
            'audit_role_min_tiers': {'REVIEW': 'tier_s1', 'SUP': 'tier_s2'},
            'capability_evidence_policy': {'enforce_exec_le_audit': False},
        })
        self.assertEqual((code, receipt['status'], receipt['hold']['code']),
                         (1, 'hold', 'insufficient_distinct_audit_families'))
        self.assertFalse(receipt['enforce_exec_le_audit_effective'])

        sup_root = self.root / 'flagship_sup'
        make_project(sup_root, exec_tier='tier_e1', audit_tier='tier_s',
                     project_config={
                         'tier_taxonomy_version': 2,
                         'audit_role_min_tiers': {'REVIEW': 'tier_s2', 'SUP': 'tier_s2'},
                         'capability_evidence_policy': {'enforce_exec_le_audit': False},
                         'audit_quorum_shortage_strategy': 'advisory_plus_2r1s_degraded',
                         'advisory_seats_enabled': True, 'advisory_seat_count': 1,
                         'degraded_audit_fallback_tiers': ['tier_s2'],
                     })
        seed_evidence(sup_root)
        code, receipt = self.run_dispatch(
            '--task-file', task, '--project-root', str(sup_root),
            '--quota-evidence', write_quota_evidence(sup_root),
            '--audit-exec-seat', 'SUP-1',
            '--audit-seat-pool', 'pool-r0', '--audit-seat-model', 'model-r0',
            '--author-family', 'fam-author',
            '--raw-output', str(sup_root / 'raw.txt'),
            '--wp-audit-receipt', str(sup_root / 'wp.json'),
            '--wp-id', 'WP-1', '--slice-id', 's1',
            '--code-anchor', 'a' * 40,
            '--receipt', str(sup_root / 'dispatch.json'),
            '--now-ts', str(_NOW), '--no-record-usage')
        self.assertEqual(
            (code, receipt['status'], receipt['code']),
            (2, 'invalid_dispatch_request', 'audit_seat_tier_not_s1'))
        self.assertFalse((sup_root / 'raw.txt').exists())

    def test_semantic_failure_pattern_early_in_long_stderr(self):
        make_project(self.root, executor_script=_LONG_STDERR,
                     executor_extra={'semantic_failure_patterns': ['quota exceeded']})
        seed_evidence(self.root)
        code, receipt = self.run_dispatch(*self.base_argv())
        self.assertEqual(code, 2)
        self.assertEqual(receipt['execution']['semantic_state'], 'semantic_error')
        self.assertEqual(receipt['execution']['exit_code'], 0)

    def test_dispatch_telemetry_records_seat_and_zero_credit(self):
        make_project(self.root)
        seed_evidence(self.root)
        e3_quota = [{'pool': 'pool-exec', 'model': 'model-exec',
                     'quota_exhausted': False, 'credit_multiplier': 0.0}] + [
            {'pool': f'pool-r{i}', 'model': f'model-r{i}',
             'quota_exhausted': False, 'credit_multiplier': 0.8} for i in range(5)]
        code, _ = self.run_dispatch(
            *self.base_argv('--exec-roles', 'EXEC-E3', quota=e3_quota))
        self.assertEqual(code, 0)
        e2_quota = [{'pool': 'pool-exec', 'model': 'model-exec',
                     'quota_exhausted': False, 'credit_multiplier': 0.1}] + [
            {'pool': f'pool-r{i}', 'model': f'model-r{i}',
             'quota_exhausted': False, 'credit_multiplier': 0.8} for i in range(5)]
        code, _ = self.run_dispatch(
            *self.base_argv('--exec-roles', 'EXEC-E2', quota=e2_quota))
        self.assertEqual(code, 0)
        records, corrupt = load_dispatch_telemetry(self.root)
        self.assertEqual(corrupt, 0)
        self.assertEqual([row['credit_multiplier'] for row in records], [0.0, 0.1])
        summary = summarize_dispatch_analytics(self.root, now_ts=_NOW)
        overall = summary['overall']
        self.assertEqual(overall['total_credit_units'], 0.1)
        self.assertEqual(overall['avg_credit_multiplier'], 0.05)
        self.assertEqual(overall['zero_credit_attempts'], 1)
        self.assertEqual(overall['zero_credit_share'], 0.5)
        self.assertEqual(
            summary['recommendations']['e3_routing_summary']['zero_credit_attempts'], 1)

    def test_second_dispatch_does_not_leak_global_probes_after_matrix_created(self):
        fake_synodx = self.fake_home / '.synodx'
        fake_synodx.mkdir(parents=True, exist_ok=True)
        (fake_synodx / 'model-probes.json').write_text(
            json.dumps({'probes': {'host-leaked': {'ok': True}}}),
            encoding='utf-8',
        )
        make_project(self.root)
        seed_evidence(self.root)
        self.assertFalse(_use_global_fallbacks(self.root))
        recorded = []

        def fake_probe_all_pools(*args, **kwargs):
            recorded.append(tuple(kwargs.get('fallback_paths') or ()))
            return {}

        e3_quota = [{'pool': 'pool-exec', 'model': 'model-exec',
                     'quota_exhausted': False, 'credit_multiplier': 0.0}] + [
            {'pool': f'pool-r{i}', 'model': f'model-r{i}',
             'quota_exhausted': False, 'credit_multiplier': 0.8} for i in range(5)]
        e2_quota = [{'pool': 'pool-exec', 'model': 'model-exec',
                     'quota_exhausted': False, 'credit_multiplier': 0.1}] + [
            {'pool': f'pool-r{i}', 'model': f'model-r{i}',
             'quota_exhausted': False, 'credit_multiplier': 0.8} for i in range(5)]
        with mock.patch(
            'synodx.interfaces.dashboard.dashboard_control_center_routes.probe_all_pools',
            side_effect=fake_probe_all_pools,
        ):
            code1, _ = self.run_dispatch(
                *self.base_argv('--exec-roles', 'EXEC-E3', quota=e3_quota))
            code2, _ = self.run_dispatch(
                *self.base_argv('--exec-roles', 'EXEC-E2', quota=e2_quota))
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        self.assertTrue(
            (self.root / '.git' / 'synodx' / 'project-capability-matrix.json').is_file()
        )
        self.assertFalse(_use_global_fallbacks(self.root))
        for paths in recorded:
            self.assertEqual(paths, ())
        fresh = self.root / 'fresh_onboarded'
        fresh.mkdir()
        self.assertTrue(_use_global_fallbacks(fresh))

    def test_local_discovered_models_does_not_block_global_executor_fallback(self):
        project = self.root / 'proj_no_local_exec'
        make_project(project)
        seed_evidence(project)
        local_executors = project / '.git' / 'synodx' / 'turn-executors.json'
        executor_payload = local_executors.read_text(encoding='utf-8')
        local_executors.unlink()
        fake_synodx = self.fake_home / '.synodx'
        fake_synodx.mkdir(parents=True, exist_ok=True)
        (fake_synodx / 'turn-executors.json').write_text(
            executor_payload, encoding='utf-8')
        (fake_synodx / 'model-probes.json').write_text(
            json.dumps({'probes': {'host-leaked': {'ok': True}}}),
            encoding='utf-8',
        )
        self.assertFalse(_use_global_probe_fallbacks(project))
        self.assertFalse(_use_global_fallbacks(project))
        self.assertTrue(_use_global_executor_fallbacks(project))
        loaded = _load_executors(
            argparse.Namespace(executors=None), project,
            _use_global_executor_fallbacks(project))
        self.assertIsNotNone(
            match_executor_profile(loaded, 'pool-exec', 'model-exec', mode='work'))
        recorded = []

        def fake_probe_all_pools(*args, **kwargs):
            recorded.append(tuple(kwargs.get('fallback_paths') or ()))
            return {}

        with mock.patch(
            'synodx.interfaces.dashboard.dashboard_control_center_routes.probe_all_pools',
            side_effect=fake_probe_all_pools,
        ):
            code, receipt = self.run_dispatch(
                '--task-file', self.write_task(), '--exec-roles', 'EXEC-E2',
                '--project-root', str(project), '--now-ts', str(_NOW),
                '--quota-evidence', write_quota_evidence(project))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['status'], 'dispatched')
        self.assertEqual(receipt['execution']['semantic_state'], 'ok')
        for paths in recorded:
            self.assertEqual(paths, ())


class SeatCreditMultiplierTests(unittest.TestCase):
    def test_seat_value_wins_including_zero(self):
        allocation = {'exec_assignments': {'EXEC-E3': {'credit_multiplier': 0.9}}}
        self.assertEqual(
            _seat_credit_multiplier({'credit_multiplier': 0.0}, allocation, 'EXEC-E3'),
            0.0)
        self.assertEqual(
            _seat_credit_multiplier({'credit_multiplier': 0.4}, allocation, 'EXEC-E3'),
            0.4)

    def test_falls_back_to_allocation_including_zero(self):
        allocation = {'exec_assignments': {'EXEC-E3': {'credit_multiplier': 0.0}}}
        self.assertEqual(
            _seat_credit_multiplier({'credit_multiplier': None}, allocation, 'EXEC-E3'),
            0.0)
        self.assertEqual(_seat_credit_multiplier({}, allocation, 'EXEC-E3'), 0.0)
        self.assertIsNone(_seat_credit_multiplier({}, allocation, 'EXEC-E2'))
        self.assertIsNone(_seat_credit_multiplier(None, None, 'EXEC-E2'))

    def test_bool_returns_none(self):
        self.assertIsNone(
            _seat_credit_multiplier({'credit_multiplier': True}, None, 'EXEC-E2'))
        allocation = {'exec_assignments': {'EXEC-E2': {'credit_multiplier': False}}}
        self.assertIsNone(_seat_credit_multiplier({}, allocation, 'EXEC-E2'))


def gap_families(receipt):
    gaps = receipt['hold']['gaps']
    return next(row['available_families'] for row in gaps
                if row['kind'] == 'audit_family_shortfall')


if __name__ == '__main__':
    unittest.main()
