"""Regression tests for project matrix dispatch balancing and restart history."""
import argparse
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from synodx.interfaces.cli import dispatch_command
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn
from synodx.orchestration.projects.project_capability_matrix import sync_project_capability_matrix
from synodx.storage.ledgers.store_project_capability_matrix import ProjectCapabilityMatrixCorruptError, load_project_capability_matrix, load_project_audit_reservations, load_project_pool_usage, record_project_pool_dispatch, resolve_project_matrix_path
from synodx.policy.routing.user_selection_policy import validate_selection_policy

_NOW, _EVIDENCE_NOW, _EVIDENCE_TTL = 12345, 10000, 10000
_OUTCOME = {'ok': True, 'exit_code': 0, 'error_code': None, 'duration_ms': 1,
            'stderr_excerpt': '', 'reply_text': 'done', 'stdout': 'done', 'stderr': ''}
_POOLS = (('codebuddy-pool', 'code-model', 'codebuddy', 'fam-code'),
          ('doubao-pool', 'doubao-model', 'doubao', 'fam-doubao'),
          ('kimi-code-pool', 'kimi-model', 'kimi-code', 'fam-kimi'))
_GLOBAL_PATCH = mock.patch('synodx.policy.config.layered_config_manager.default_global_config_path',
                           lambda home_dir=None: Path(tempfile.gettempdir()) / 'missing-global-config.json')
def setUpModule():
    _GLOBAL_PATCH.start()
def tearDownModule():
    _GLOBAL_PATCH.stop()


def _models(*pools):
    return [{'pool': p, 'model_id': m, 'runtime': r, 'origin_family': f,
             'capability_tier': 'tier_e2'} for p, m, r, f in _POOLS if not pools or p in pools]


def _seed_models(root):
    for pool, model, _, _ in _POOLS:
        record_evidence(root, pool=pool, model=model, evidence_tier='verified_isolated_write',
                        now_ts=_EVIDENCE_NOW, ttl_seconds=_EVIDENCE_TTL)


def _executor_row(pool, model, tier='tier_e2'):
    audit = tier in ('tier_s', 'tier_s1')
    row = {'pool': pool, 'model_id': model,
           'modes': ['ask'] if audit else ['ask', 'work'],
           'argv_template': [sys.executable, '-c', 'pass'], 'stdin_mode': 'prompt'}
    if audit:
        row['declared_readonly'] = True
    return row


def _executors(models):
    return [_executor_row(r['pool'], r['model_id'], r.get('capability_tier', 'tier_e2'))
            for r in models]


class MatrixStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
    def test_role_counts_roundtrip_and_sync_keeps_history(self):
        path = resolve_project_matrix_path(self.root)
        self.assertEqual(path, self.root / '.synodx' / 'project-capability-matrix.json')
        self.assertIsNone(load_project_capability_matrix(self.root))
        self.assertEqual(load_project_pool_usage(self.root), {})
        record_project_pool_dispatch(self.root, exec_pools=('codebuddy-pool',),
                                     audit_pools=('doubao-pool',), turn_pool='kimi-code-pool',
                                     role='EXEC-E2', model='code-model', now_ts=_NOW)
        document = load_project_capability_matrix(self.root)
        counts = {pool: row['dispatches'] for pool, row in document['pools'].items()}
        self.assertEqual(counts, {
            'codebuddy-pool': {'exec': 1, 'audit': 0, 'turn': 0, 'total': 1},
            'doubao-pool': {'exec': 0, 'audit': 1, 'turn': 0, 'total': 1},
            'kimi-code-pool': {'exec': 0, 'audit': 0, 'turn': 1, 'total': 1}})
        self.assertEqual(load_project_pool_usage(self.root),
                         {'codebuddy-pool': 1, 'doubao-pool': 0, 'kimi-code-pool': 1})
        self.assertEqual(load_project_pool_usage(self.root, kind='audit'),
                         {'codebuddy-pool': 0, 'doubao-pool': 1, 'kimi-code-pool': 0})
        synced = sync_project_capability_matrix(
            self.root, effective_config={'project_id': 'reports', 'pool_usage_weights': {
                'codebuddy-pool': 4.0, 'doubao-pool': 2.0, 'kimi-code-pool': 1.0}},
            use_global_fallbacks=False, now_ts=_NOW + 1)
        self.assertEqual((synced['project_id'], synced['pools']['codebuddy-pool']['usage_weight']),
                         ('reports', 4.0))
        self.assertEqual(synced['pools']['codebuddy-pool']['dispatches'], counts['codebuddy-pool'])
    def test_corrupt_matrix_fails_closed(self):
        path = resolve_project_matrix_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        schema = 'project-capability-matrix/1'
        bad = ['{broken', '[]', json.dumps({'schema': 'other/1', 'pools': {}, 'models': {}}),
               json.dumps({'schema': schema, 'pools': {'p': {'dispatches': {
                   'exec': True, 'audit': 0, 'turn': 0, 'total': 1}}}, 'models': {}}),
               json.dumps({'schema': schema, 'pools': {'p': {'dispatches': {
                   'exec': -1, 'audit': 0, 'turn': 0, 'total': 0}}}, 'models': {}})]
        for payload in bad:
            path.write_text(payload, encoding='utf-8')
            for call in (lambda: load_project_capability_matrix(self.root),
                         lambda: load_project_pool_usage(self.root),
                         lambda: record_project_pool_dispatch(self.root, exec_pools=('p',))):
                with self.assertRaises(ProjectCapabilityMatrixCorruptError) as caught:
                    call()
                self.assertEqual(caught.exception.code, 'project_capability_matrix_corrupt')


class WeightedSeatSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        _seed_models(self.root)
    def _run_seats(self, weights, count, models):
        picks = []
        for _ in range(count):
            result = select_seats(
                self.root, models=models, selection_policy=validate_selection_policy(
                    {'pool_usage_weights': weights}), executors=_executors(models),
                exec_roles=('EXEC-E2',), audit_roles=(), now_ts=_NOW,
                quota_evidence={(r['pool'], r['model_id']): {
                    'quota_exhausted': False, 'credit_multiplier': 0.8} for r in models},
                prior_pool_usage=load_project_pool_usage(self.root))
            self.assertTrue(result['ok'], result.get('hold'))
            pick = result['exec_seats'][0]['pool']
            picks.append(pick)
            record_project_pool_dispatch(self.root, exec_pools=[pick], now_ts=_NOW)
        return picks
    def test_persisted_matrix_splits_three_pools_by_weight(self):
        picks = self._run_seats({'codebuddy-pool': 4.0, 'doubao-pool': 2.0,
                                 'kimi-code-pool': 1.0}, 14, _models())
        counts = {pool: picks.count(pool) for pool in ('codebuddy-pool', 'doubao-pool', 'kimi-code-pool')}
        self.assertEqual(counts, {'codebuddy-pool': 8, 'doubao-pool': 4, 'kimi-code-pool': 2})
        self.assertEqual(load_project_pool_usage(self.root), counts)
    def test_equal_weight_pair_alternates_each_round(self):
        picks = self._run_seats({'codebuddy-pool': 1.0, 'doubao-pool': 1.0}, 4,
                                _models('codebuddy-pool', 'doubao-pool'))
        self.assertEqual(picks, ['codebuddy-pool', 'doubao-pool'] * 2)


class DispatchCliMatrixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        from tests._owner_auth_helper import bind_testcase_owner_key
        bind_testcase_owner_key(self, self.root)
        patcher = mock.patch('synodx.runtime.evidence.capability_evidence_store.global_evidence_store_path',
                             return_value=self.root / 'global-evidence' / 'evidence.json')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.parser = argparse.ArgumentParser()
        register_product_subcommands(self.parser.add_subparsers(dest='command', required=True))
    def _prepare(self, weights, project_id='sample'):
        base = self.root / '.git' / 'synodx'
        base.mkdir(parents=True, exist_ok=True)
        _seed_models(self.root)
        (base / 'discovered-models.json').write_text(json.dumps({'models': _models()}), encoding='utf-8')
        (base / 'turn-executors.json').write_text(
            json.dumps({'executors': _executors(_models())}), encoding='utf-8')
        config = {'project_id': project_id, 'quorum_min_reviewers': 3,
                  'quorum_min_supervisors': 2, 'pool_usage_weights': weights,
                  'model_credit_multipliers': {'tier_e2': 0.8}}
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root, {'schema': 'project-coop-config/1', **config},
                                 config_path=base / 'project-config.json', project_id=project_id)
        self.task = self.root / 'task.md'
        self.task.write_text('请实现功能。', encoding='utf-8')
        sync_project_capability_matrix(self.root, now_ts=_NOW, use_global_fallbacks=False)
    def _run_cli(self, *extra, audit_roles='', scan_models=None):
        with mock.patch.object(dispatch_command, 'run_control_center_scan',
                               return_value={'models': scan_models or _models()}), mock.patch.object(
                dispatch_command, 'run_declarative_executor', return_value=_OUTCOME):
            output = io.StringIO()
            argv = ('dispatch', '--task-file', str(self.task), '--exec-roles', 'EXEC-E2',
                    '--project-root', str(self.root), '--now-ts', str(_NOW), *extra)
            if audit_roles is not None:
                argv += ('--audit-roles', audit_roles)
            with contextlib.redirect_stdout(output):
                code = execute_product_subcommand(self.parser.parse_args(argv))
        return code, json.loads(output.getvalue())
    def test_weighted_dispatch_flows_through_persisted_matrix(self):
        self._prepare({'codebuddy-pool': 4.0, 'doubao-pool': 2.0, 'kimi-code-pool': 1.0})
        picks = []
        for _ in range(7):
            code, receipt = self._run_cli()
            self.assertEqual(code, 0, receipt)
            picks.append(receipt['seats']['execution'][0]['pool'])
        self.assertEqual({pool: picks.count(pool) for pool in set(picks)},
                         {'codebuddy-pool': 4, 'doubao-pool': 2, 'kimi-code-pool': 1})
        self.assertEqual(load_project_pool_usage(self.root),
                         {'codebuddy-pool': 4, 'doubao-pool': 2, 'kimi-code-pool': 1})
    def _prepare_live_audit(self, specs):
        models = [{'pool': p, 'model_id': m, 'runtime': r, 'origin_family': f, 'capability_tier': t} for p, m, r, f, t in specs]
        (base := self.root / '.git' / 'synodx').mkdir(parents=True, exist_ok=True)
        for p, m, _, _, t in specs:
            record_evidence(self.root, pool=p, model=m, now_ts=_EVIDENCE_NOW, ttl_seconds=_EVIDENCE_TTL,
                            evidence_tier='verified_isolated_write' if t == 'tier_e2' else 'verified_readonly_invocation')
        (base / 'discovered-models.json').write_text(json.dumps({'models': models}), encoding='utf-8')
        executors = [_executor_row(p, m, t) for p, m, _, _, t in specs]
        (base / 'turn-executors.json').write_text(json.dumps({'executors': executors}), encoding='utf-8')
        global_cfg = self.root / 'global-config.json'
        global_cfg.write_text(json.dumps({
            'schema': 'user-global-config/1',
            'pool_concurrency_limits': {'codebuddy-pool': 4, 'doubao-pool': 3, 'codex-chatgpt-pool': 4},
        }), encoding='utf-8')
        patcher = mock.patch('synodx.policy.config.layered_config_manager.default_global_config_path',
                             lambda home_dir=None, path=global_cfg: path)
        patcher.start()
        self.addCleanup(patcher.stop)
        config = {'project_id': 'live-audit', 'quorum_min_reviewers': 2, 'quorum_min_supervisors': 2,
                  'advisory_seats_enabled': True,
                  'pool_usage_weights': {'codebuddy-pool': 4.0, 'doubao-pool': 2.0, 'codex-chatgpt-pool': 2.0},
                  'model_credit_multipliers': {'tier_e2': 0.2, 'tier_s1': 0.8}}
        from tests._owner_auth_helper import write_active_test_config
        cfg_path = self.root / '.git' / 'synodx' / 'project-config.json'
        write_active_test_config(self.root, {'schema': 'project-coop-config/1', **config},
                                 config_path=cfg_path, project_id='live-audit')
        self.task = self.root / 'task.md'
        self.task.write_text('请实现功能。', encoding='utf-8')
        sync_project_capability_matrix(self.root, now_ts=_NOW, use_global_fallbacks=False)
        return models
    def test_weighted_exec_dispatch_stays_proportional_with_live_audit_seats(self):
        specs = [('codebuddy-pool', 'deepseek-v4.1-flash', 'codebuddy', 'deepseek', 'tier_e2'),
                 ('doubao-pool', 'DeepSeek V4.1 Flash', 'doubao', 'deepseek', 'tier_e2'),
                 ('codex-chatgpt-pool', 'gpt-6.3-astra', 'codex', 'openai-gpt', 'tier_s1'),
                 ('doubao-pool', 'Doubao 2.1 Pro', 'doubao', 'bytedance-doubao', 'tier_s1'),
                 ('doubao-pool', 'GLM 5.4', 'doubao', 'zhipu-glm', 'tier_s1'),
                 ('doubao-pool', 'Step 5', 'doubao', 'stepfun-step', 'tier_s1')]
        models = self._prepare_live_audit(specs)
        picks = []
        for _ in range(6):
            code, receipt = self._run_cli(audit_roles=None, scan_models=models)
            self.assertEqual(code, 0, receipt)
            audit_pools = [seat['pool'] for seat in receipt['seats']['audit']]
            self.assertEqual((len(audit_pools), audit_pools.count('codex-chatgpt-pool'), audit_pools.count('doubao-pool')), (4, 1, 3))
            picks.append(receipt['seats']['execution'][0]['pool'])
        self.assertEqual({pool: picks.count(pool) for pool in set(picks)},
                         {'codebuddy-pool': 4, 'doubao-pool': 2})
        usage = (load_project_pool_usage(self.root, kind='exec'), load_project_pool_usage(self.root, kind='audit'))
        self.assertEqual((usage[0]['codebuddy-pool'], usage[0]['doubao-pool']), (4, 2))
        self.assertEqual((usage[1]['codex-chatgpt-pool'], usage[1]['doubao-pool']), (0, 0))
        reservations = load_project_audit_reservations(self.root, now_ts=_NOW)
        self.assertEqual((reservations['codex-chatgpt-pool'], reservations['doubao-pool']), (6, 18))
        self.assertEqual(load_project_audit_reservations(self.root, now_ts=_NOW + 900), {})
    def test_reports_equal_weight_alternates_without_quota_file(self):
        self._prepare({'codebuddy-pool': 1.0, 'doubao-pool': 1.0, 'kimi-code-pool': 1.0}, 'reports')
        picks = []
        for _ in range(6):
            code, receipt = self._run_cli()
            self.assertEqual(code, 0, receipt)
            self.assertEqual(receipt['quota_evidence'], {
                'file': str(resolve_project_matrix_path(self.root)), 'declared_entries': 3})
            picks.append(receipt['seats']['execution'][0]['pool'])
        self.assertEqual(picks, ['codebuddy-pool', 'doubao-pool', 'kimi-code-pool'] * 2)
    def test_prior_override_and_no_record_leave_matrix_untouched(self):
        self._prepare({'codebuddy-pool': 4.0, 'doubao-pool': 2.0, 'kimi-code-pool': 1.0})
        path = resolve_project_matrix_path(self.root)
        before = path.read_bytes()
        code, receipt = self._run_cli('--no-record-usage')
        self.assertEqual((code, receipt['pool_usage_recorded']), (0, {'recorded': False}))
        self.assertEqual(path.read_bytes(), before)
        code, _ = self._run_cli()
        self.assertEqual(code, 0)
        after_first = path.read_bytes()
        self.assertEqual(load_project_pool_usage(self.root),
                         {'codebuddy-pool': 1, 'doubao-pool': 0, 'kimi-code-pool': 0})
        explicit = self.root / 'explicit-usage.json'
        explicit.write_text(json.dumps({'doubao-pool': 5}), encoding='utf-8')
        code, receipt = self._run_cli('--prior-pool-usage', str(explicit))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['prior_pool_usage'],
                         {'source': 'explicit', 'counts': {'doubao-pool': 5}})
        self.assertEqual(receipt['pool_usage_recorded'], {'recorded': False})
        self.assertEqual(receipt['seats']['execution'][0]['pool'], 'codebuddy-pool')
        self.assertEqual(path.read_bytes(), after_first)


class MobileBridgeMatrixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root, self.state = Path(self.temp.name), Path(self.temp.name) / 'state'
        from tests._owner_auth_helper import bind_testcase_owner_key, write_active_test_config
        bind_testcase_owner_key(self, self.root)
        write_active_test_config(self.root, {
            'schema': 'project-coop-config/1', 'project_id': 'mobile', 'enforce_pool_gates': False,
            'default_pool_enabled': True,
            'pool_usage_weights': {'codebuddy-pool': 1.0, 'doubao-pool': 1.0}},
            config_path=self.root / 'coordination' / 'project-config.json', project_id='mobile')
        self.executors = self.root / 'executors.json'
        self.executors.write_text(json.dumps([
            {'pool': pool, 'model_id': model, 'modes': ['ask', 'work'],
             'argv_template': ['run'], 'skip_which_check': True}
            for pool, model in (('codebuddy-pool', 'code-model'), ('doubao-pool', 'doubao-model'))]),
            encoding='utf-8')

    def _bridge(self, calls):
        def fake(spec, prompt, root, **kwargs):
            calls.append(spec['pool'])
            return {**_OUTCOME, 'process_spawned': True, 'qualified_stop_proven': True}
        return MobileTaskBridge(self.root, state_dir=self.state,
                                executors_path=self.executors, executor_fn=fake,
                                global_config_path=self.root / 'missing-global.json')

    def test_restart_continues_persisted_matrix_load(self):
        first = []
        bridge = self._bridge(first)
        create_task_turn(self.root, prompt='one', state_dir=self.state)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(first, ['codebuddy-pool'])
        self.assertEqual(load_project_pool_usage(self.root, state_dir=self.state), {'codebuddy-pool': 1})
        restarted = []
        bridge = self._bridge(restarted)
        create_task_turn(self.root, prompt='two', state_dir=self.state)
        self.assertTrue(bridge.run_next_turn_once())
        self.assertEqual(restarted, ['doubao-pool'])
        self.assertEqual(load_project_pool_usage(self.root, state_dir=self.state),
                         {'codebuddy-pool': 1, 'doubao-pool': 1})


if __name__ == '__main__':
    unittest.main()
