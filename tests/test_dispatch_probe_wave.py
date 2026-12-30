"""WP-Q · dispatch 探测波次红测（隔离 executor stub + 真实分配器）。

受冻结基线约束，本文件独立编写：共享入口 prepare_dispatch_wave(args) -> (candidates, policy)
由 WP-P 实现，未合入时本文件为红。覆盖七个场景：单批预算、过期与不可用、写转只读拒绝、
已有缓存拒绝、拆行失败、身份变更不运行、旧单包兼容。P 复用原生成本/发现路径，
本测试因此用真实 select_seats / probe_one 与真实证据账本，仅把 executor 换成隔离 stub。
"""

import argparse
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.cli import dispatch_command as dc
from synodx.orchestration.dispatch import dispatch_probe
from synodx.interfaces.cli import dispatch_wave as dw
from synodx.runtime.evidence.capability_evidence_ledger import mark_stale, plan_retests, read_valid_evidence, record_evidence
from synodx.runtime.evidence.capability_evidence_store import load_evidence_records
from synodx.orchestration.dispatch.dispatch_executor_profile import compute_executor_fingerprint
from synodx.orchestration.dispatch.dispatch_probe import _readonly_reply_valid, probe_items, probe_one
from synodx.orchestration.dispatch.dispatch_seats import select_seats
from synodx.orchestration.mobile.mobile_task_executor_render import validate_executor_env
from synodx.runtime.execution.process_env_policy import fold_env_key, validate_blocked_env_keys
from synodx.policy.routing.user_selection_policy import validate_selection_policy
from tests._owner_auth_helper import clear_module_owner_key, set_module_owner_key
from tests.test_dispatch_command import make_project, seed_evidence, write_quota_evidence
from tests.test_dispatch_wave import _receipt, _wave_case


def setUpModule():
    set_module_owner_key(__name__)


def tearDownModule():
    clear_module_owner_key(__name__)

_NOW = 12345
_BUDGET = 4
_READ_TIER = 'verified_readonly_invocation'
_WRITE_TIER = 'verified_isolated_write'

# 隔离 executor stub：ask 回执严格为 PROBE-OK；work 真实写入探测文件；
# 拆行 stub 故意把 token 断开，验证不拼接、不签票。
_ASK_OK = 'import sys\nsys.stdout.write("PROBE-OK")\n'
_ASK_SPLIT = 'import sys\nsys.stdout.write("PROBE-\\nOK")\n'
_WRITE_OK = (
    'import re, sys\n'
    'p = sys.stdin.buffer.read().decode("utf-8")\n'
    'm = re.search(r"PROBE-ARTIFACT:(\\S+)", p)\n'
    'if m:\n'
    '    open(m.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
    'sys.stdout.write("PROBE-OK")\n'
)


def _prepare_fn():
    """惰性取共享入口：未实现时给出明确红测信号，不牵连其他测试模块导入。"""
    fn = getattr(dw, 'prepare_dispatch_wave', None)
    if fn is None:
        raise AssertionError('prepare_dispatch_wave 未实现（WP-P 待合入）')
    return fn


class ProbeBoundaryTests(unittest.TestCase):
    """真实 probe 边界：拆行失败、写/只读模式拒绝、过期与缓存拒绝。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.script = self.root / 'executor.py'

    def _entry(self, *, modes, readonly=False, text=_ASK_OK):
        self.script.write_text(text, encoding='utf-8')
        return {'pool': 'pool-exec', 'model_id': 'model-exec',
                'modes': list(modes), 'declared_readonly': readonly,
                'argv_template': [sys.executable, str(self.script)],
                'stdin_mode': 'prompt'}

    def _item(self, tier):
        return {'pool': 'pool-exec', 'model': 'model-exec',
                'evidence_tier': tier, 'now_ts': _NOW}

    def _logging_probe_script(self):
        """真实启动时落盘标记；同时满足只读回执与写探测产物。

        这样 probe 一旦启动必然成功且留下标记，判定「未启动」不受回执/产物
        失败干扰，避免假阳性。
        """
        marker = self.root / 'probe-started.marker'
        script = (
            'import re, sys\n'
            'open(%r, "a", encoding="utf-8").write("started\\n")\n'
            'prompt = sys.stdin.buffer.read().decode("utf-8")\n'
            'm = re.search(r"PROBE-ARTIFACT:(\\S+)", prompt)\n'
            'if m:\n'
            '    open(m.group(1), "w", encoding="utf-8").write("PROBE-OK")\n'
            'sys.stdout.write("PROBE-OK")\n' % str(marker))
        return marker, script

    def test_readonly_probe_does_not_start_or_record_on_work_only_declared_readonly(self):
        # 显式只声明 work 的执行器即使 declared_readonly=true，也不得回退启动 ask
        # 探测，且不得写入任何只读证据。
        marker, script = self._logging_probe_script()
        entry = self._entry(modes=['work'], readonly=True, text=script)
        result = probe_one(self._item(_READ_TIER), executors=[entry],
                           project_root=self.root)
        self.assertFalse(result['ok'])
        self.assertFalse(marker.exists(), '仅 work 模式不得启动 ask 探测')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW), {},
                         '被拒绝的 ask 探测不得写只读证据')

    def test_ask_seat_selection_rejects_work_only_declared_readonly_without_probe(self):
        # 真实选席同样不得把显式 work + declared_readonly 的执行器选成 ask 席。
        marker, script = self._logging_probe_script()
        executors = [{'pool': 'pool-r0', 'model_id': 'model-r0',
                      'modes': ['work'], 'declared_readonly': True,
                      'argv_template': [sys.executable, str(script)],
                      'stdin_mode': 'prompt'}]
        result = self._skipped_audit_seats(
            evidence=False, executors=executors, prober=probe_items)
        self.assertEqual(result.get('audit_seats', []), [])
        self.assertFalse(marker.exists(), '仅 work 模式不得启动 ask 探测')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW), {},
                         '被拒绝的 ask 探测不得写只读证据')

    def test_readonly_probe_does_not_start_on_dual_mode_non_readonly_executor(self):
        # 只读探测要求 ask 且显式只读：ask+work 但未声明只读是真实工作执行器，
        # 不得据其产出只读证据，probe 不得启动。
        marker, script = self._logging_probe_script()
        entry = self._entry(modes=['ask', 'work'], readonly=False, text=script)
        result = probe_one(self._item(_READ_TIER), executors=[entry],
                           project_root=self.root)
        self.assertFalse(result['ok'])
        self.assertFalse(marker.exists(), 'ask+work 未声明只读的执行器不得启动探测')

    def test_write_probe_does_not_start_on_declared_readonly_executor(self):
        # 写探测要求真实 work 且非只读：声明只读的 work executor 不得越权启动。
        marker, script = self._logging_probe_script()
        entry = self._entry(modes=['work'], readonly=True, text=script)
        result = probe_one(self._item(_WRITE_TIER), executors=[entry],
                           project_root=self.root)
        self.assertFalse(result['ok'])
        self.assertFalse(marker.exists(), '声明只读的执行器不得启动写探测')

    def test_readonly_ok_boundary_rejects_split_and_stitched_tokens(self):
        self.assertTrue(_readonly_reply_valid('PROBE-OK'))
        for reply in ('PROBE-\nOK', 'PROBE OK', '请回复PROBE-OK',
                      'PROBE-OK但失败', 'PROBE-OK but failed',
                      'Connectivity check: PROBE-OK'):
            with self.subTest(reply=reply):
                self.assertFalse(_readonly_reply_valid(reply))

    def test_readonly_probe_split_line_reply_fails(self):
        result = probe_one(
            self._item(_READ_TIER),
            executors=[self._entry(modes=['ask'], readonly=True, text=_ASK_SPLIT)],
            project_root=self.root)
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_reason'], 'probe_reply_invalid')

    def test_write_probe_rejects_declared_readonly_executor(self):
        # 写探测要求真实 work 且非只读：声明只读的 work executor 不得越权。
        self.script.write_text(_WRITE_OK, encoding='utf-8')
        executors = [{'pool': 'pool-e0', 'model_id': 'model-e0',
                      'modes': ['work'], 'declared_readonly': True,
                      'argv_template': [sys.executable, str(self.script)],
                      'stdin_mode': 'prompt'}]
        result = select_seats(
            self.root, models=[{'pool': 'pool-e0', 'model_id': 'model-e0',
                                'origin_family': 'fam-e0', 'capability_tier': 'tier_e2'}],
            selection_policy=validate_selection_policy(None), executors=executors,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=_NOW,
            quota_evidence={('pool-e0', 'model-e0'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8}},
            prober=lambda items, **kw: [
                {'pool': i['pool'], 'model': i['model'],
                 'evidence_tier': i['evidence_tier'], 'ok': True,
                 'failure_reason': None} for i in items],
            pool_coverage_probe=True, probe_budget=_BUDGET,
            probe_budget_state={'remaining': _BUDGET, 'probed_keys': set(),
                                'failed_pools': set(), 'p1_used': 0, 'p23_used': 0})
        self.assertEqual(result.get('exec_seats', []), [])

    def test_ask_mode_never_falls_back_to_write_only_executor(self):
        # 审监候选须满足 ask 模式且显式 declared_readonly，禁止从写模式回退。
        self.script.write_text(_ASK_OK, encoding='utf-8')
        executors = [{'pool': 'pool-r0', 'model_id': 'model-r0',
                      'modes': ['work'], 'declared_readonly': False,
                      'argv_template': [sys.executable, str(self.script)],
                      'stdin_mode': 'prompt'}]
        result = self._skipped_audit_seats(
            evidence=False, executors=executors,
            prober=lambda items, **kw: [
                {'pool': i['pool'], 'model': i['model'],
                 'evidence_tier': i['evidence_tier'], 'ok': True,
                 'failure_reason': None} for i in items])
        self.assertEqual(result.get('audit_seats', []), [])

    def test_identity_change_blocks_probe(self):
        # 身份变更：profile 解析模型与请求模型不一致时探测不得记账、不得运行成功。
        entry = self._entry(modes=['ask'], readonly=True)
        entry['resolved_model'] = 'model-drifted'
        result = probe_one(self._item(_READ_TIER), executors=[entry],
                           project_root=self.root)
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_reason'], 'executor_resolved_model_mismatch')

    def _skipped_audit_seats(self, *, evidence, prober, executors, fingerprint=None):
        models = [{'pool': 'pool-r0', 'model_id': 'model-r0',
                   'origin_family': 'fam-r0', 'capability_tier': 'tier_s1'}]
        if evidence:
            record_evidence(self.root, pool='pool-r0', model='model-r0',
                            evidence_tier=_READ_TIER, now_ts=_NOW - 100,
                            ttl_seconds=10)
            mark_stale(self.root, pool='pool-r0', model='model-r0',
                       reason='failure:probe', now_ts=_NOW - 50)
        elif fingerprint is not None:
            # 新鲜证据但 fingerprint 已失效：不得命中旧缓存。
            record_evidence(self.root, pool='pool-r0', model='model-r0',
                            evidence_tier=_READ_TIER, now_ts=_NOW - 10,
                            ttl_seconds=3600, executor_fingerprint=fingerprint)
        state = {'remaining': _BUDGET, 'probed_keys': set(), 'failed_pools': set(),
                 'p1_used': 0, 'p23_used': 0}
        return select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=executors, exec_roles=(), audit_roles=('REVIEW-1',),
            now_ts=_NOW, quota_evidence={('pool-r0', 'model-r0'): {
                'quota_exhausted': False, 'credit_multiplier': 0.8}},
            prober=prober, pool_coverage_probe=True, probe_budget=_BUDGET,
            probe_budget_state=state)

    def test_expired_evidence_not_reused_and_unavailable_probe_skipped(self):
        # 反例：无执行器时本就不可能有席，单独保留不足以证明过期重探真的发生。
        def failing(items, **_kwargs):
            return [{'pool': i['pool'], 'model': i['model'],
                     'evidence_tier': i['evidence_tier'], 'ok': False,
                     'failure_reason': 'probe_failed'} for i in items]

        result = self._skipped_audit_seats(evidence=True, prober=failing, executors=[])
        self.assertEqual(result.get('audit_seats', []), [])

    def test_expired_evidence_reprobe_runs_with_real_readonly_executor(self):
        # 提供真实 ask + declared_readonly 执行器：过期证据须触发重探、prober 被实际
        # 调用；探测失败仍不得产出审监席。避免只用 executors=[] 造成断言恒真。
        self.script.write_text(_ASK_OK, encoding='utf-8')
        executors = [{'pool': 'pool-r0', 'model_id': 'model-r0',
                      'modes': ['ask'], 'declared_readonly': True,
                      'argv_template': [sys.executable, str(self.script)],
                      'stdin_mode': 'prompt'}]
        calls = []

        def failing(items, **_kwargs):
            calls.extend(items)
            return [{'pool': i['pool'], 'model': i['model'],
                     'evidence_tier': i['evidence_tier'], 'ok': False,
                     'failure_reason': 'probe_failed'} for i in items]

        result = self._skipped_audit_seats(
            evidence=True, prober=failing, executors=executors)
        self.assertEqual(
            {(row['pool'], row['model'], row['evidence_tier']) for row in calls},
            {('pool-r0', 'model-r0', _READ_TIER)}, '过期证据须触发真实重探')
        self.assertEqual(result.get('audit_seats', []), [], '探测失败不得产出审监席')

    def test_cached_evidence_rejected_on_fingerprint_change(self):
        # 已有缓存命中也不能越权：fingerprint 变化后旧证据不得放行。
        self.script.write_text(_ASK_OK, encoding='utf-8')
        executors = [{'pool': 'pool-r0', 'model_id': 'model-r0',
                      'modes': ['ask'], 'declared_readonly': True,
                      'argv_template': [sys.executable, str(self.script)],
                      'stdin_mode': 'prompt'}]
        result = self._skipped_audit_seats(
            evidence=False, executors=executors, fingerprint='stale-fingerprint',
            prober=lambda items, **kw: [
                {'pool': i['pool'], 'model': i['model'],
                 'evidence_tier': i['evidence_tier'], 'ok': False,
                 'failure_reason': 'probe_failed'} for i in items])
        self.assertEqual(result.get('audit_seats', []), [])


class PrepareDispatchWaveTests(unittest.TestCase):
    """共享入口契约：单批预算、受信快照不重探、身份变更保持 hold、旧单包兼容。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        home = self.root / '_home'
        home.mkdir(exist_ok=True)
        patch = mock.patch.dict(
            os.environ, {'HOME': str(home), 'USERPROFILE': str(home)})
        patch.start()
        self.addCleanup(patch.stop)
        digest = mock.patch.object(
            dc, 'compute_effective_governance_policy_digest', return_value='d' * 64)
        digest.start()
        self.addCleanup(digest.stop)
        gate = mock.patch(
            'synodx.orchestration.plan_review.plan_cross_review_engine.check_plan_approval_gate',
            return_value={'ok': True})
        gate.start()
        self.addCleanup(gate.stop)

    def _logging_script(self):
        """ask stub：每次真实调用追加日志并落唯一标记，核对单批探测次数。"""
        script = self.root / 'ask-executor.py'
        script.write_text(
            'import os, sys, time\n'
            'open(%r, "a", encoding="utf-8").write("ask\\n")\n'
            'os.makedirs(%r, exist_ok=True)\n'
            'name = "call-%%d-%%d" %% (os.getpid(), time.time_ns())\n'
            'open(os.path.join(%r, name), "w", encoding="utf-8").write("ask")\n'
            'sys.stdout.write("PROBE-OK")\n'
            % (str(self._log), str(self._call_dir), str(self._call_dir)),
            encoding='utf-8')
        return script

    def _args(self, *, budget=_BUDGET, now_ts=_NOW):
        parser = argparse.ArgumentParser()
        dc.register_dispatch_subcommand(parser.add_subparsers(dest='command'))
        task = self.root / 'task.md'
        task.write_text('# Work package\n\n## Exclusive Write Set\n\n- `src/a.py`\n',
                        encoding='utf-8')
        argv = ['dispatch', '--task-file', str(task), '--project-root',
                str(self.root), '--now-ts', str(now_ts), '--probe-budget',
                str(budget), '--audit-roles', 'REVIEW-1,SUP-1']
        args = parser.parse_args(argv)
        args.wp_id = 'wp-probe-wave'
        args.quota_evidence = self.root / 'quota.json'
        args.work_workspace = str(self.root)
        args.output = str(self.root / 'out.json')
        args.receipt = str(self.root / 'receipt.json')
        return args

    def _project(self, *, seed=True):
        """真实项目配置 + 隔离 ask stub（写日志），供预算/快照场景复用。

        seed=False 留全部身份待探，用于验证真实探测预算；seed=True 为全缓存快照。
        """
        make_project(self.root, exec_tier='tier_e2', audit_families=5)
        if seed:
            seed_evidence(self.root, audit_families=5)
        write_quota_evidence(self.root)
        self._log = self.root / 'probe-calls.log'
        self._log.write_text('', encoding='utf-8')
        self._call_dir = self.root / 'probe-calls.d'
        self._call_dir.mkdir(exist_ok=True)
        for stale in self._call_dir.glob('call-*'):
            stale.unlink()
        script = self._logging_script()
        base = self.root / '.git' / 'synodx'
        models = json.loads((base / 'discovered-models.json').read_text(encoding='utf-8'))
        executors = [{
            'pool': model['pool'], 'model_id': model['model_id'],
            'modes': ['ask'] if model['capability_tier'] == 'tier_s1' else ['work'],
            'declared_readonly': model['capability_tier'] == 'tier_s1',
            'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}
            for model in models['models']]
        (base / 'turn-executors.json').write_text(
            json.dumps({'executors': executors}), encoding='utf-8')
        return executors

    def test_prepare_returns_full_candidate_snapshot_with_budget_four(self):
        self._project()
        candidates, policy = _prepare_fn()(self._args())
        self.assertIsInstance(candidates, list)
        self.assertTrue(candidates)
        self.assertIsInstance(policy, dict)
        # 全缓存（真实 _NOW + quota）须覆盖全部候选身份，而非仅「非空」。
        base = self.root / '.git' / 'synodx'
        models = json.loads((base / 'discovered-models.json').read_text(
            encoding='utf-8'))['models']
        expected = {(model['pool'], model['model_id']) for model in models}
        actual = {(c['backend_pool_id'], c['model_id']) for c in candidates}
        self.assertEqual(actual, expected, '全缓存场景须返回全部候选身份')

    def test_single_batch_probe_budget_is_respected(self):
        # 6 个待探身份（>预算4）走真实 select_seats：预算非零且不超 4。
        executors = self._project(seed=False)
        base = self.root / '.git' / 'synodx'
        models = json.loads((base / 'discovered-models.json').read_text(
            encoding='utf-8'))['models']
        quota_rows = json.loads((self.root / 'quota.json').read_text(
            encoding='utf-8'))
        quota_evidence = {
            (row['pool'], row['model']): {
                'quota_exhausted': row['quota_exhausted'],
                'credit_multiplier': row['credit_multiplier']}
            for row in quota_rows}
        self.assertGreater(len(models), _BUDGET, '须构造超过预算的待探身份')
        state = {'remaining': _BUDGET, 'probed_keys': set(), 'failed_pools': set(),
                 'p1_used': 0, 'p23_used': 0}
        result = select_seats(
            self.root, models=models,
            selection_policy=validate_selection_policy(None),
            executors=executors, exec_roles=(), audit_roles=('REVIEW-1',),
            now_ts=_NOW, quota_evidence=quota_evidence, prober=probe_items,
            pool_coverage_probe=True, probe_budget=_BUDGET,
            probe_budget_state=state)
        used = result['probe_budget']['p1_used'] + result['probe_budget']['p23_used']
        self.assertGreater(used, 0, '真实待探身份须触发非零预算')
        self.assertLessEqual(used, _BUDGET, '单批探测数不得超预算')
        self.assertEqual(result['probe_budget']['probed_count'], used)
        self.assertLessEqual(
            len(self._log.read_text(encoding='utf-8').splitlines()), _BUDGET)

    def test_cold_cache_prepare_real_probe_count_bounded_and_unique(self):
        # 冷缓存走完整 prepare 路径：真实 select_seats + 真实 probe_one/子进程，
        # 以实际探测计数核对 <=4 且同一身份/证据层不重复。
        from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest as real_digest
        executors = self._project(seed=False)
        self.assertGreater(len(executors), _BUDGET, '须构造超过预算的待探身份')
        with mock.patch.object(dc, 'compute_effective_governance_policy_digest',
                               side_effect=real_digest), \
             mock.patch('synodx.orchestration.dispatch.dispatch_seats.select_seats',
                        wraps=select_seats) as seats_spy, \
             mock.patch('synodx.orchestration.dispatch.dispatch_probe.probe_one',
                        wraps=probe_one) as probe_spy:
            candidates, policy = _prepare_fn()(self._args())
        self.assertGreaterEqual(seats_spy.call_count, 1,
                                'prepare 必须复用真实 select_seats')
        self.assertIsInstance(candidates, list)
        self.assertIsInstance(policy, dict)
        probed_keys = []
        for call in probe_spy.call_args_list:
            item = call.args[0] if call.args else call.kwargs.get('item')
            probed_keys.append((item['pool'], item['model'],
                                item['evidence_tier']))
        self.assertGreater(len(probed_keys), 0, '冷缓存须实际触发探测')
        self.assertLessEqual(len(probed_keys), _BUDGET,
                             'prepare 单批实际探测数不得超预算')
        self.assertEqual(len(probed_keys), len(set(probed_keys)),
                         '同一身份/证据层不得重复探测')
        calls = list(self._call_dir.glob('call-*'))
        self.assertEqual(len(calls), len(probed_keys),
                         '实际子进程探测次数须等于探测调用数')
        self.assertLessEqual(len(calls), _BUDGET)
        log_lines = self._log.read_text(encoding='utf-8').splitlines()
        self.assertLessEqual(len(log_lines), _BUDGET)

    def test_config_digest_drift_during_seat_selection_rejects_wave(self):
        # 选席过程中有效治理配置漂移：prepare 必须在给出候选前拒绝，零派发。
        from synodx.policy.config.layered_config_manager import compute_effective_governance_policy_digest as real_digest
        self._project()
        config_path = self.root / '.git' / 'synodx' / 'project-config.json'

        def drifting_select(*args, **kwargs):
            result = select_seats(*args, **kwargs)
            data = json.loads(config_path.read_text(encoding='utf-8'))
            data['quorum_min_reviewers'] = int(
                data.get('quorum_min_reviewers', 3)) + 1
            config_path.write_text(json.dumps(data), encoding='utf-8')
            return result

        with mock.patch.object(dc, 'compute_effective_governance_policy_digest',
                               side_effect=real_digest), \
             mock.patch('synodx.orchestration.dispatch.dispatch_seats.select_seats',
                        side_effect=drifting_select), \
             mock.patch.object(dc, '_dispatch',
                               side_effect=AssertionError('漂移不得派发')) as dispatch:
            with self.assertRaises(ValueError):
                _prepare_fn()(self._args())
        dispatch.assert_not_called()

    def test_executor_digest_drift_during_seat_selection_rejects_wave(self):
        # 选席过程中执行器配置漂移同样必须拒绝，零派发。
        self._project()
        executors_path = self.root / '.git' / 'synodx' / 'turn-executors.json'

        def drifting_select(*args, **kwargs):
            result = select_seats(*args, **kwargs)
            data = json.loads(executors_path.read_text(encoding='utf-8'))
            data['executors'] = list(data.get('executors') or [])[:-1]
            executors_path.write_text(json.dumps(data), encoding='utf-8')
            return result

        with mock.patch('synodx.orchestration.dispatch.dispatch_seats.select_seats',
                        side_effect=drifting_select), \
             mock.patch.object(dc, '_dispatch',
                               side_effect=AssertionError('漂移不得派发')) as dispatch:
            with self.assertRaises(ValueError):
                _prepare_fn()(self._args())
        dispatch.assert_not_called()

    def test_same_root_default_and_explicit_empty_executors_both_orders_zero_dispatch(self):
        # 同根：默认执行器与显式空执行器文件混用；无论哪一项先遍历，快照都必须
        # 判定执行器漂移并零派发。
        self._project()
        empty = self.root / 'empty-executors.json'
        empty.write_text(json.dumps({'executors': []}), encoding='utf-8')
        candidates, policy = _prepare_fn()(self._args())
        self.assertTrue(candidates)
        orders = (
            (('s1', 's2'), 's1'),
            (('s3', 's4'), 's4'),
        )
        for ids, explicit_sid in orders:
            with self.subTest(order=ids, explicit=explicit_sid):
                orch, _wc, _specs, requests = _wave_case(self.root, ids=ids)
                for sid, ns in requests.items():
                    ns.executors = empty if sid == explicit_sid else None
                with mock.patch('time.time', return_value=_NOW), \
                     mock.patch.object(
                         dc, '_dispatch',
                         side_effect=AssertionError('执行器漂移不得派发')) as dispatch:
                    result = dw.run_dispatch_wave(
                        orch, candidates, requests, policy=policy)
                dispatch.assert_not_called()
                self.assertEqual(result['stages'], {})
                self.assertEqual(set(result['deferred']), set(ids))
                for sid in ids:
                    self.assertEqual(
                        result['deferred'][sid], 'executor_identity_drift',
                        '执行器漂移须明确 deferred 原因')

    def test_trusted_snapshot_does_not_reprobe_in_wave(self):
        self._project()
        candidates, policy = _prepare_fn()(self._args())
        self.assertTrue(candidates)
        before = len(self._log.read_text(encoding='utf-8').splitlines())
        orch, wave_candidates, _specs, requests = _wave_case(self.root, ids=('s1',))
        for ns in requests.values():
            ns.executors = None
        with mock.patch("time.time", return_value=_NOW), \
             mock.patch.object(dc, '_dispatch', side_effect=lambda a: _receipt(a)):
            result = dw.run_dispatch_wave(orch, candidates, requests, policy=policy)
        after = len(self._log.read_text(encoding='utf-8').splitlines())
        self.assertEqual(after, before, '受信快照不得在波次复核中重复探测')
        self.assertEqual(set(result['stages']), {'s1'})

    def test_identity_change_keeps_hold(self):
        # 快照发现后身份变更：复核必须保持 hold，不产出可派发结果。
        self._project()
        candidates, policy = _prepare_fn()(self._args())
        self.assertTrue(candidates)
        base = self.root / '.git' / 'synodx'
        executors = json.loads((base / 'turn-executors.json').read_text(encoding='utf-8'))
        for entry in executors['executors']:
            entry['observed_model_id'] = 'model-drifted'
            entry['resolved_model'] = 'model-drifted'
        (base / 'turn-executors.json').write_text(json.dumps(executors), encoding='utf-8')
        orch, _wave_candidates, _specs, requests = _wave_case(self.root, ids=('s1',))
        for ns in requests.values():
            ns.executors = None
        with mock.patch("time.time", return_value=_NOW), \
             mock.patch.object(dc, '_dispatch', side_effect=lambda a: _receipt(a)):
            result = dw.run_dispatch_wave(orch, candidates, requests, policy=policy)
        self.assertNotIn('s1', result['stages'], '身份变更须保持 hold，不运行派发')
        self.assertEqual(
            result.get('deferred', {}).get('s1'), 'executor_identity_drift',
            '身份变更须明确 deferred 原因为 executor_identity_drift')

    def test_old_direct_candidates_call_still_compatible(self):
        # 旧直接传候选调用继续兼容：无 prepare 也能跑单包波次。
        orch, candidates, _specs, requests = _wave_case(self.root, ids=('s1',))
        with mock.patch.object(dc, '_dispatch', side_effect=lambda a: _receipt(a)):
            result = dw.run_dispatch_wave(orch, candidates, requests)
        self.assertEqual(result['stages']['s1']['status'], 'verified_awaiting_audit')


class DispatchProbeWp1RegressionTests(unittest.TestCase):
    """锁定 WP1 对 dispatch_probe 的 TTL SSOT 与 argv/env 严格识别修复。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    @staticmethod
    def _item(now_ts=_NOW):
        return {'pool': 'pool-exec', 'model': 'model-exec',
                'evidence_tier': _READ_TIER, 'now_ts': now_ts}

    @staticmethod
    def _entry(argv=None, **extra):
        entry = {
            'pool': 'pool-exec', 'model_id': 'model-exec',
            'modes': ['ask'], 'declared_readonly': True,
            'argv_template': list(argv or [sys.executable, '-m', 'synodx', 'acp-exec']),
            'stdin_mode': 'prompt',
        }
        entry.update(extra)
        return entry

    @staticmethod
    def _probe_ok(*args, **kwargs):
        return {'ok': True, 'reply_text': 'PROBE-OK', 'error_code': None,
                'observed_model_id': None}

    @staticmethod
    def _raw_evidence_row(root):
        return load_evidence_records(root).get('pool-exec', {}).get(
            'model-exec', {}).get(_READ_TIER)

    def _probe_ttl(self, root, *, evidence_policy=None, ttl_seconds=None,
                   use_dispatch_default_ttl=False):
        with mock.patch.object(dispatch_probe, '_run', side_effect=self._probe_ok):
            result = probe_one(
                self._item(), executors=[self._entry()], project_root=root,
                evidence_policy=evidence_policy, ttl_seconds=ttl_seconds,
                use_dispatch_default_ttl=use_dispatch_default_ttl)
        self.assertTrue(result['ok'])
        return read_valid_evidence(root, now_ts=_NOW)

    def test_probe_one_default_ttl_and_override_precedence(self):
        # REV1-V13-01：默认路径不套用 dispatch TTL；opt-in 才写 604800。
        key = ('pool-exec', 'model-exec', _READ_TIER)
        default_root = self.root / 'default'
        with mock.patch.object(dispatch_probe, '_run', side_effect=self._probe_ok):
            result = probe_one(self._item(), executors=[self._entry()],
                               project_root=default_root, evidence_policy=None,
                               ttl_seconds=None)
        self.assertTrue(result['ok'])
        self.assertIsNone(self._raw_evidence_row(default_root)['expires_at'])
        self.assertEqual(read_valid_evidence(default_root, now_ts=_NOW), {})
        self.assertEqual(plan_retests(default_root, [key], now_ts=_NOW)[0]['reason'],
                         'expiry_unknown')

        opt_root = self.root / 'optin'
        with mock.patch.object(dispatch_probe, '_run', side_effect=self._probe_ok):
            result = probe_one(self._item(), executors=[self._entry()],
                               project_root=opt_root, evidence_policy=None,
                               ttl_seconds=None, use_dispatch_default_ttl=True)
        self.assertTrue(result['ok'])
        opt_rows = read_valid_evidence(opt_root, now_ts=_NOW)
        self.assertEqual(opt_rows[key]['expires_at'], _NOW + 604800)
        self.assertEqual(plan_retests(opt_root, [key], now_ts=_NOW), [])

        policy = {'ttl_seconds': {'verified_readonly_invocation': 1800}}
        for label, use_default in (('config', False), ('config-opt', True)):
            with self.subTest(tier='config', use_default=use_default):
                rows = self._probe_ttl(self.root / label, evidence_policy=policy,
                                       use_dispatch_default_ttl=use_default)
                self.assertEqual(rows[key]['expires_at'], _NOW + 1800)
                self.assertEqual(
                    plan_retests(self.root / label, [key], now_ts=_NOW), [])
        for label, use_default in (('cli', False), ('cli-opt', True)):
            with self.subTest(tier='cli', use_default=use_default):
                rows = self._probe_ttl(self.root / label, evidence_policy=policy,
                                       ttl_seconds=900,
                                       use_dispatch_default_ttl=use_default)
                self.assertEqual(rows[key]['expires_at'], _NOW + 900)
                self.assertEqual(
                    plan_retests(self.root / label, [key], now_ts=_NOW), [])

    def test_probe_items_opt_in_dispatch_default_ttl_sequential_and_threaded(self):
        # REV1-V13-01：probe_items 顺序与多线程路径均须透传 opt-in 默认 TTL。
        key = ('pool-exec', 'model-exec', _READ_TIER)
        for label, max_workers, count in (('seq', 1, 1), ('threaded', 2, 2)):
            with self.subTest(label=label):
                root = self.root / label
                items = [self._item() for _ in range(count)]
                with mock.patch.object(dispatch_probe, '_run',
                                       side_effect=self._probe_ok):
                    rows = probe_items(
                        items, executors=[self._entry()], project_root=root,
                        evidence_policy=None, ttl_seconds=None,
                        max_workers=max_workers, use_dispatch_default_ttl=True)
                self.assertTrue(all(row['ok'] for row in rows))
                valid = read_valid_evidence(root, now_ts=_NOW)
                self.assertEqual(valid[key]['expires_at'], _NOW + 604800)
                self.assertEqual(plan_retests(root, [key], now_ts=_NOW), [])

    def test_invalid_ttl_seconds_raises_value_error(self):
        for use_default in (False, True):
            for bad in (0, -1, True, '60'):
                with self.subTest(use_default=use_default, bad=bad):
                    with mock.patch.object(dispatch_probe, '_run',
                                           side_effect=self._probe_ok):
                        with self.assertRaises(ValueError) as ctx:
                            probe_one(
                                self._item(), executors=[self._entry()],
                                project_root=self.root, ttl_seconds=bad,
                                use_dispatch_default_ttl=use_default)
                    self.assertEqual(str(ctx.exception),
                                     'evidence_ttl_seconds_invalid')

    def test_is_synodx_module_argv_positive_cases(self):
        argv = (
            [sys.executable, '-m', 'synodx', 'acp-exec'],
            ['python', '-B', '-X', 'utf8', '-m', 'synodx'],
            ['python3.12', '-W', 'ignore', '-m', 'synodx.interfaces.cli.cli'],
            ['py', '-3.12', '-msynodx'],
            ['python', '-m', 'synodx', '--help'],
        )
        for case in argv:
            with self.subTest(argv=case):
                self.assertTrue(
                    dispatch_probe._is_synodx_module_argv(case))

    def test_is_synodx_module_argv_negative_cases(self):
        argv = (
            ['python', '-m', 'pytest', '-m', 'synodx'],
            ['python', 'script.py', '-m', 'synodx'],
            ['node', '-m', 'synodx'],
            ['python', '-h', '-m', 'synodx'],
            ['python', '-V', '-m', 'synodx'],
            ['python', '--help', '-m', 'synodx'],
            ['python', '--version', '-m', 'synodx'],
            ['python', '-?', '-m', 'synodx'],
            ['python', '-c', '-m synodx'],
            ['python', '--', '-m', 'synodx'],
        )
        for case in argv:
            with self.subTest(argv=case):
                self.assertFalse(
                    dispatch_probe._is_synodx_module_argv(case))

    def test_with_probe_pythonpath_injects_and_deduplicates(self):
        from synodx import REPO_ROOT
        pkg_root = str(REPO_ROOT)
        pp_key = 'PythonPath' if os.name == 'nt' else 'PYTHONPATH'
        raw_env = {
            pp_key: f'{os.pathsep}{pkg_root}{os.pathsep}/tmp/other{os.pathsep}/tmp/other',
        }
        entry = self._entry(env=raw_env)
        original = copy.deepcopy(entry)
        before_fp = compute_executor_fingerprint(entry, mode='ask')
        with mock.patch.dict(os.environ, {}, clear=True):
            result = dispatch_probe._with_probe_pythonpath(entry)
        self.assertEqual(compute_executor_fingerprint(entry, mode='ask'), before_fp)
        self.assertIsNot(result, entry)
        self.assertIsNot(result['env'], entry['env'])
        self.assertEqual(entry, original)
        pp_values = [(k, v) for k, v in result['env'].items()
                     if fold_env_key(k) == fold_env_key('PYTHONPATH')]
        self.assertEqual(len(pp_values), 1)
        remaining_key, pp_value = pp_values[0]
        self.assertEqual(remaining_key, pp_key)
        parts = pp_value.split(os.pathsep)
        expected_parts = [pkg_root, '/tmp/other']
        self.assertEqual(parts, expected_parts)
        self.assertEqual(result['env']['PYTHONDONTWRITEBYTECODE'], '1')

    def test_with_probe_pythonpath_preserves_invalid_env_fail_closed(self):
        # SUP1-V14-01：严格 validate_executor_env 失效即 fail-closed，禁止注入覆盖。
        entry = self._entry(env=None)
        original = copy.deepcopy(entry)
        with mock.patch.dict(os.environ, {}, clear=True):
            result = dispatch_probe._with_probe_pythonpath(entry)
        self.assertIsNot(result, entry)
        self.assertIsNone(result['env'])
        self.assertEqual(entry, original)
        with self.assertRaises(ValueError) as ctx:
            validate_executor_env(result['env'])
        self.assertEqual(str(ctx.exception), 'invalid_executor_env')
        with self.assertRaises(ValueError) as ctx:
            probe_one(self._item(), executors=[entry], project_root=self.root)
        self.assertEqual(str(ctx.exception), 'invalid_executor_env')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW), {})

        override_entry = self._entry(
            modes=['ask', 'work'],
            mode_overrides={'ask': {'declared_readonly': True, 'env': None}})
        with self.assertRaises(ValueError) as ctx:
            probe_one(self._item(), executors=[override_entry],
                      project_root=self.root)
        self.assertEqual(str(ctx.exception), 'invalid_executor_env')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW), {})

        dup_env = {'PythonPath': '/tmp/a', 'PYTHONPATH': '/tmp/b'}
        dup_entry = self._entry(env=dup_env)
        dup_original = copy.deepcopy(dup_entry)
        fold_case = lambda k, *, case_insensitive=None: (
            k.casefold()
            if (True if case_insensitive is None else bool(case_insensitive))
            else k)
        with mock.patch('synodx.runtime.execution.process_env_policy._folds_keys',
                        return_value=True), \
             mock.patch('synodx.runtime.execution.process_env_policy.fold_env_key',
                        side_effect=fold_case), \
             mock.patch('synodx.orchestration.dispatch.dispatch_probe.fold_env_key',
                        side_effect=fold_case), \
             mock.patch.dict(os.environ, {}, clear=True):
            dup_result = dispatch_probe._with_probe_pythonpath(dup_entry)
            self.assertIsNot(dup_result, dup_entry)
            self.assertEqual(dup_result['env'], dup_env)
            self.assertEqual(dup_entry, dup_original)
            with self.assertRaises(ValueError) as ctx:
                validate_executor_env(dup_result['env'])
            self.assertEqual(str(ctx.exception), 'invalid_executor_env')
            with self.assertRaises(ValueError) as ctx:
                probe_one(self._item(), executors=[dup_entry],
                          project_root=self.root)
        self.assertEqual(str(ctx.exception), 'invalid_executor_env')
        self.assertEqual(read_valid_evidence(self.root, now_ts=_NOW), {})

    def test_with_probe_pythonpath_preserves_explicit_bytecode_flag(self):
        entry = self._entry(env={'PYTHONDONTWRITEBYTECODE': '0'})
        with mock.patch.dict(os.environ, {}, clear=True):
            result = dispatch_probe._with_probe_pythonpath(entry)
        self.assertEqual(result['env']['PYTHONDONTWRITEBYTECODE'], '0')
        self.assertEqual(entry['env'], {'PYTHONDONTWRITEBYTECODE': '0'})

    def test_with_probe_pythonpath_respects_blocked_env_keys(self):
        for blocked in (['pythonpath'], ['PYTHONPATH']):
            with self.subTest(blocked=blocked):
                entry = self._entry(blocked_env_keys=blocked)
                with mock.patch.dict(os.environ, {}, clear=True):
                    result = dispatch_probe._with_probe_pythonpath(entry)
                self.assertFalse(any(
                    fold_env_key(k) == fold_env_key('PYTHONPATH')
                    for k in result['env']))

        entry = self._entry(blocked_env_keys=['PYTHONDONTWRITEBYTECODE'])
        with mock.patch.dict(os.environ, {}, clear=True):
            result = dispatch_probe._with_probe_pythonpath(entry)
        self.assertNotIn('PYTHONDONTWRITEBYTECODE', result['env'])

    def test_with_probe_pythonpath_preserves_invalid_env_and_blocked_keys(self):
        for bad_env in ('bad', 123):
            with self.subTest(env=bad_env):
                entry = self._entry(env=bad_env)
                with mock.patch.dict(os.environ, {}, clear=True):
                    result = dispatch_probe._with_probe_pythonpath(entry)
                self.assertEqual(result['env'], bad_env)
                with self.assertRaises(ValueError) as ctx:
                    validate_executor_env(result['env'])
                self.assertEqual(str(ctx.exception), 'invalid_executor_env')

        for bad_keys in ('PYTHONPATH', [123]):
            with self.subTest(blocked_env_keys=bad_keys):
                entry = self._entry(blocked_env_keys=bad_keys)
                with mock.patch.dict(os.environ, {}, clear=True):
                    result = dispatch_probe._with_probe_pythonpath(entry)
                self.assertEqual(result['blocked_env_keys'], bad_keys)
                with self.assertRaises(ValueError) as ctx:
                    validate_blocked_env_keys(result['blocked_env_keys'])
                self.assertEqual(str(ctx.exception),
                                 'invalid_blocked_env_keys')

    def test_with_probe_pythonpath_ignores_non_synodx_argv(self):
        argv = (
            ['python', '-m', 'pytest', '-m', 'synodx'],
            ['python', '-V', '-m', 'synodx'],
            ['node', '-m', 'synodx'],
        )
        for case in argv:
            with self.subTest(argv=case):
                entry = self._entry(argv=case)
                original = copy.deepcopy(entry)
                before_fp = compute_executor_fingerprint(entry, mode='ask')
                with mock.patch.dict(os.environ, {}, clear=True):
                    result = dispatch_probe._with_probe_pythonpath(entry)
                self.assertIsNot(result, entry)
                self.assertEqual(entry, original)
                self.assertEqual(result, original)
                self.assertEqual(compute_executor_fingerprint(entry, mode='ask'),
                                 before_fp)

    def test_is_synodx_module_argv_attached_x_and_w_flags(self):
        # REV2-WP1-01：黏连形式的 -X/-W 参数合法；但含终止字符的短旗标组合须拒绝。
        for case in (
            ['python', '-B', '-Xfaulthandler', '-m', 'synodx', 'acp-exec'],
            ['python', '-Wignore::Warning:shutil', '-m', 'synodx', 'acp-exec'],
        ):
            with self.subTest(argv=case):
                self.assertTrue(
                    dispatch_probe._is_synodx_module_argv(case))
        for case in (
            ['python', '-Bh', '-m', 'synodx'],
            ['python', '-BV', '-m', 'synodx'],
        ):
            with self.subTest(argv=case):
                self.assertFalse(
                    dispatch_probe._is_synodx_module_argv(case))

    def test_mode_overrides_ask_and_work_end_to_end_preservation(self):
        # REV2-WP1-02：_run 的 mode_overrides 合并值须穿透到最终 executor，
        # 且不得残留 mode_overrides 在运行时二次覆盖注入的 env。
        from synodx.orchestration.mobile import mobile_task_executor
        from synodx.orchestration.dispatch.dispatch_executor_profile import resolve_entry_for_mode

        entry = self._entry(
            argv=[sys.executable, '-m', 'synodx', 'acp-exec'],
            modes=['ask', 'work'],
            mode_overrides={
                'ask': {'declared_readonly': True, 'env': {'FOO': 'ask_bar'}},
                'work': {'declared_readonly': False, 'env': {'FOO': 'work_bar'}},
            })
        original = copy.deepcopy(entry)
        fp_ask = compute_executor_fingerprint(entry, mode='ask')
        fp_work = compute_executor_fingerprint(entry, mode='work')
        from synodx import REPO_ROOT
        pkg_root = str(REPO_ROOT)
        captured = []

        def fake_run(runnable, *_args, **_kwargs):
            captured.append(runnable)
            return {'ok': True}

        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(dispatch_probe, 'run_declarative_executor',
                               side_effect=fake_run):
            dispatch_probe._run(
                resolve_entry_for_mode(entry, 'ask'), 'hi', self.root, None,
                invalidation_tier='verified_readonly_invocation')
            dispatch_probe._run(
                resolve_entry_for_mode(entry, 'work'), 'hi', self.root, None,
                invalidation_tier='verified_isolated_write')

        self.assertEqual(len(captured), 2)
        for runnable, mode, foo in zip(captured, ('ask', 'work'),
                                       ('ask_bar', 'work_bar')):
            self.assertNotIn('mode_overrides', runnable,
                             'mode_overrides 不得流入 runnable 覆盖注入的 env')
            resolved = mobile_task_executor._resolve_runtime_executor(runnable)
            self.assertEqual(resolved['mode'], mode)
            self.assertEqual(resolved['env']['FOO'], foo)
            self.assertTrue(resolved['env']['PYTHONPATH'].startswith(pkg_root))
            self.assertEqual(resolved['env']['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertEqual(entry, original)
        self.assertEqual(compute_executor_fingerprint(entry, mode='ask'), fp_ask)
        self.assertEqual(compute_executor_fingerprint(entry, mode='work'), fp_work)

    def test_with_probe_pythonpath_non_string_env_fails_closed(self):
        # ADV-INT-02：非字符串 PYTHONPATH 或非字符串 env 键须原样保留，绝不静默替换。
        for bad_env in ({'PYTHONPATH': 123}, {123: 'bad'}):
            with self.subTest(env=bad_env):
                entry = self._entry(env=bad_env)
                original = copy.deepcopy(entry)
                with mock.patch.dict(os.environ, {}, clear=True):
                    result = dispatch_probe._with_probe_pythonpath(entry)
                self.assertEqual(result['env'], bad_env)
                self.assertEqual(entry, original)
        with self.assertRaises(ValueError) as ctx:
            validate_executor_env({'PYTHONPATH': 123})
        self.assertEqual(str(ctx.exception), 'invalid_executor_env')

    def test_with_probe_pythonpath_prepends_pkg_root_from_end_and_inherited(self):
        # ADVISORY-WP2-02：pkg_root 在末尾须前移到首位；缺失 env 时取 os.environ 并前置。
        from synodx import REPO_ROOT
        pkg_root = str(REPO_ROOT)
        entry = self._entry(env={'PYTHONPATH': f'/tmp/first{os.pathsep}{pkg_root}'})
        with mock.patch.dict(os.environ, {}, clear=True):
            result = dispatch_probe._with_probe_pythonpath(entry)
        self.assertEqual(result['env']['PYTHONPATH'].split(os.pathsep),
                         [pkg_root, '/tmp/first'])

        entry = self._entry()
        with mock.patch.dict(os.environ, {'PYTHONPATH': '/tmp/host_dir'}, clear=True):
            result = dispatch_probe._with_probe_pythonpath(entry)
        self.assertEqual(result['env']['PYTHONPATH'].split(os.pathsep),
                         [pkg_root, '/tmp/host_dir'])
        self.assertEqual(result['env']['PYTHONDONTWRITEBYTECODE'], '1')


if __name__ == '__main__':
    unittest.main()
