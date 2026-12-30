"""Full regression suite for cascade free-first scheduling (WP-CF-TESTS)."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from synodx.interfaces.cli import dispatch_command, dispatch_wave
from synodx.orchestration.dispatch import dispatch_seats
from synodx.orchestration.dispatch.business_dag_orchestrator import BusinessDagOrchestrator, OrchestrationError, TRAIT_TO_MIN_RANK
from synodx.policy.allocator.capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology, allocate_package_topology
from synodx.runtime.evidence.capability_evidence_ledger import record_evidence
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry, record_dispatch_telemetry, resolve_telemetry_project_id
from synodx.policy.quorum.dispatch_roster_audit import audit_preferred_roster_skips
from synodx.orchestration.dispatch.dispatch_seats import _extract_fingerprint_str, encode_model_key, select_seats
from synodx.policy.config.layered_config_manager import LayeredConfigError, apply_config_patch, load_effective_config
from synodx.telemetry.watchdog.mobile_task_executor_process import register_attempt_launch
from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns
from synodx.policy.routing.user_selection_policy import DEFAULT_TRAIT_MIN_EXEC_RANKS, HARD_FLOOR_TRAITS, SelectionPolicyError, apply_user_selection_policy, default_cascade_routing_policy, evaluate_free_trial_circuit, normalize_cascade_routing_policy, resolve_cascade_floor_plan
from tests.test_business_dag_and_parallel_claims import (
    _StubPoolTracker,
    _candidates as _dag_candidates,
    _new_dag,
    _roles as _dag_roles,
    _specs as _dag_specs,
    _workflow as _dag_workflow,
)
from tests.test_capability_discovery_allocator import (
    audit_rows,
    sample_record,
    work_row,
)
from tests.test_dispatch_auto_complexity_and_session_cli import (
    _NOW,
    _dead_pid,
    _outcome,
    _probe_script,
    _strict_package,
    _task_with_write_set,
    _write_trellis_task,
)
from tests.test_dispatch_command import make_project


def setUpModule():
    from tests._owner_auth_helper import set_module_owner_key
    set_module_owner_key(__name__)


def tearDownModule():
    from tests._owner_auth_helper import clear_module_owner_key
    clear_module_owner_key(__name__)

_AUDIT_FAMILIES = ('fam-a1', 'fam-a2', 'fam-a3', 'fam-a4')


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', *args], cwd=str(repo), capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, 'init')
    _git(repo, 'config', 'user.email', 'test@example.com')
    _git(repo, 'config', 'user.name', 'Test User')
    (repo / 'README.md').write_text('init\n', encoding='utf-8')
    (repo / 'outside.py').write_text('x = 1\n', encoding='utf-8')
    (repo / 'inside.py').write_text('y = 1\n', encoding='utf-8')
    (repo / 'inside_a.py').write_text('a = 1\n', encoding='utf-8')
    (repo / 'inside_b.py').write_text('b = 1\n', encoding='utf-8')
    _git(repo, 'add', 'README.md', 'outside.py', 'inside.py', 'inside_a.py', 'inside_b.py')
    _git(repo, 'commit', '-m', 'init')


def _write_cascade_catalog_and_evidence(
    root: Path, base: Path, *, e3_cost: float, e2_cost: float, e1_cost: float,
    include_e1: bool, e3_evidence: bool, e2_evidence: bool, e1_evidence: bool,
) -> tuple[str, list[dict]]:
    script = root / 'fake-executor.py'
    script.write_text(_probe_script(root / 'probe-calls.log'), encoding='utf-8')
    models = [
        {'pool': 'pool-e3', 'model_id': 'model-e3', 'runtime': 'pool-e3',
         'origin_family': 'fam-e3', 'capability_tier': 'tier_e3',
         'model_source': 'official'},
        {'pool': 'pool-e2', 'model_id': 'model-e2', 'runtime': 'pool-e2',
         'origin_family': 'fam-e2', 'capability_tier': 'tier_e2',
         'model_source': 'official'},
    ]
    exec_pairs = [('pool-e3', 'model-e3'), ('pool-e2', 'model-e2')]
    ev_pairs = [(e3_evidence, 'pool-e3', 'model-e3'),
                (e2_evidence, 'pool-e2', 'model-e2')]
    quota_rows = [
        {'pool': 'pool-e3', 'model': 'model-e3',
         'quota_exhausted': False, 'credit_multiplier': e3_cost},
        {'pool': 'pool-e2', 'model': 'model-e2',
         'quota_exhausted': False, 'credit_multiplier': e2_cost},
    ]
    if include_e1:
        models.append({
            'pool': 'pool-e1', 'model_id': 'model-e1', 'runtime': 'pool-e1',
            'origin_family': 'fam-e1', 'capability_tier': 'tier_e1',
            'model_source': 'official',
        })
        exec_pairs.append(('pool-e1', 'model-e1'))
        ev_pairs.append((e1_evidence, 'pool-e1', 'model-e1'))
        quota_rows.append({
            'pool': 'pool-e1', 'model': 'model-e1',
            'quota_exhausted': False, 'credit_multiplier': e1_cost,
        })
    for idx in range(4):
        models.append({
            'pool': f'pool-r{idx}', 'model_id': f'model-r{idx}',
            'runtime': f'pool-r{idx}', 'origin_family': f'fam-r{idx}',
            'capability_tier': 'tier_s1', 'model_source': 'official',
        })
        quota_rows.append({
            'pool': f'pool-r{idx}', 'model': 'model-r' + str(idx),
            'quota_exhausted': False, 'credit_multiplier': 0.5,
        })
    (base / 'discovered-models.json').write_text(
        json.dumps({'models': models}), encoding='utf-8'
    )
    executors = [
        {'pool': p, 'model_id': m, 'modes': ['work'],
         'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}
        for p, m in exec_pairs
    ] + [
        {'pool': f'pool-r{i}', 'model_id': f'model-r{i}', 'modes': ['ask'],
         'declared_readonly': True,
         'argv_template': [sys.executable, str(script)], 'stdin_mode': 'prompt'}
        for i in range(4)
    ]
    (base / 'turn-executors.json').write_text(
        json.dumps({'executors': executors}), encoding='utf-8'
    )
    for ok, pool, model in ev_pairs:
        if ok:
            record_evidence(
                root, pool=pool, model=model,
                evidence_tier='verified_isolated_write',
                now_ts=12000, ttl_seconds=3600,
            )
    for idx in range(4):
        record_evidence(
            root, pool=f'pool-r{idx}', model=f'model-r{idx}',
            evidence_tier='verified_readonly_invocation',
            now_ts=12000, ttl_seconds=3600,
        )
    quota_path = root / 'quota.json'
    quota_path.write_text(json.dumps(quota_rows), encoding='utf-8')
    return str(quota_path), models


def _setup_cascade_project(
    root: Path,
    *,
    e3_cost: float = 0.0,
    e2_cost: float = 0.5,
    e1_cost: float = 0.7,
    include_e1: bool = True,
    e3_evidence: bool = True,
    e2_evidence: bool = True,
    e1_evidence: bool = True,
    extra_config: dict | None = None,
    project_id: str | None = 'proj-cf',
) -> tuple[str, list[dict]]:
    cfg = {
        'cost_balance_mode': 'free_first_weighted',
        'enabled_plugins': ['project_spec.trellis'],
    }
    if project_id is not None:
        cfg['project_id'] = project_id
    cfg.update(extra_config or {})
    make_project(root, exec_tier='tier_e3', project_config=cfg)
    base = root / '.git' / 'synodx'
    return _write_cascade_catalog_and_evidence(
        root, base, e3_cost=e3_cost, e2_cost=e2_cost, e1_cost=e1_cost,
        include_e1=include_e1, e3_evidence=e3_evidence,
        e2_evidence=e2_evidence, e1_evidence=e1_evidence,
    )


def _run_dispatch(
    root: Path,
    models: list[dict],
    extra_argv: list[str],
    *,
    run_effect,
    select_effect=None,
):
    parser = argparse.ArgumentParser()
    dispatch_command.register_dispatch_subcommand(
        parser.add_subparsers(dest='command', required=True)
    )
    argv = [
        'dispatch', '--task-file', str(root / 'task.md'),
        '--project-root', str(root), '--now-ts', str(_NOW),
        '--audit-roles', '', *extra_argv,
    ]
    args = parser.parse_args(argv)
    buf = io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(
            dispatch_command, 'run_control_center_scan',
            return_value={'models': models},
        ))
        if select_effect is not None:
            stack.enter_context(mock.patch.object(
                dispatch_command, 'select_seats', side_effect=select_effect,
            ))
        run_mock = stack.enter_context(mock.patch.object(
            dispatch_command, 'run_declarative_executor', side_effect=run_effect,
        ))
        with contextlib.redirect_stdout(buf):
            code = dispatch_command.execute_dispatch_subcommand(args)
    return code, json.loads(buf.getvalue()), run_mock


def _bound_launch_runner(root: Path, handler):
    def _run(runnable, prompt, exec_root, **kwargs):
        binding = kwargs.get('attempt_launch_record') or {}
        if binding.get('attempt_id'):
            register_attempt_launch(
                root, attempt_id=binding['attempt_id'],
                owner_pid=_dead_pid(), create_time_ns=123456,
                worktree_path=binding['worktree_path'],
            )
        return handler(runnable, prompt, exec_root, **kwargs)
    return _run


def _claim_parity_orch(root: Path, claim: dict, *, free_trial_closed: bool = False):
    """Build an orchestrator view satisfying dispatch_wave.guard_launch contract."""
    task_path = root / 'task.md'
    effective = dispatch_command.load_effective_config(root)['effective']
    stage_meta = {
        'free_trial_closed': free_trial_closed,
        'free_trials_used': 0,
        'active_claim': claim,
        'task_trait': 'domain_module',
        'task_path': str(task_path),
        'input_digest': hashlib.sha256(task_path.read_bytes()).hexdigest(),
        'worktree_root': str(root),
        'write_set': ['inside.py'],
        'policy_digest': dispatch_command.compute_effective_governance_policy_digest(
            effective),
    }
    fencing = types.SimpleNamespace(
        active_token=lambda sid: (claim['claim_id'], claim['epoch']))
    orch = types.SimpleNamespace(
        _stages={'WP-DOM': stage_meta},
        fencing=fencing,
        _merged_in_flight=lambda: (set(), {}),
        pool_tracker=_StubPoolTracker(),
    )
    return orch, stage_meta


class CascadePolicySsotAndLayeredConfigTests(unittest.TestCase):
    """Group 1: Config SSOT, validation, and layered config merging."""

    def test_trait_ssot_and_normalize_fail_closed(self):
        self.assertIs(TRAIT_TO_MIN_RANK, DEFAULT_TRAIT_MIN_EXEC_RANKS)
        self.assertEqual(
            TRAIT_TO_MIN_RANK,
            {
                'test_scaffold': 1, 'fixture_generation': 1,
                'domain_module': 2, 'adapter_integration': 2,
                'core_architecture': 3, 'high_risk_contract': 3,
            },
        )
        for bad in (
            {'unknown_key': 1},
            {'trait_min_exec_ranks': {'unknown_trait': 2}},
            {'trait_min_exec_ranks': {'domain_module': True}},
            {'trait_min_exec_ranks': {'domain_module': 4}},
            {'free_first_try_traits': ['unknown_trait']},
            {'max_free_trials_per_dispatch': 2},
            {'max_free_trials_per_dispatch': -1},
            {'max_free_trials_per_dispatch': True},
            {'circuit_breaker_enabled': 'yes'},
            {'escalate_on_verify_failure': 1},
            {'circuit_min_samples': 0},
            {'circuit_min_pass_rate': 1.5},
            {'circuit_min_pass_rate': -0.1},
            {'circuit_half_open_cooldown_sec': -1},
            {'handoff_max_chars': 10},
            {'handoff_max_chars': 50000},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(SelectionPolicyError):
                    normalize_cascade_routing_policy(bad)
        for hard in HARD_FLOOR_TRAITS:
            with self.assertRaises(SelectionPolicyError):
                normalize_cascade_routing_policy({'trait_min_exec_ranks': {hard: 2}})
            with self.assertRaises(SelectionPolicyError):
                normalize_cascade_routing_policy({'free_first_try_traits': [hard]})

    def test_floor_plan_and_selection_policy_digest_equivalence(self):
        p_zero = normalize_cascade_routing_policy({'max_free_trials_per_dispatch': 0})
        plan_dom = resolve_cascade_floor_plan(
            task_trait='domain_module', cost_balance_mode='free_first_weighted',
            auto_escalate=True, explicit_complexity='auto',
            prompt_declared_complexity=None, explicit_exec_roles='auto',
            policy=p_zero,
        )
        self.assertEqual(plan_dom['free_trial_reason'], 'max_free_trials_zero')
        self.assertIsNone(plan_dom['free_trial_min_rank'])
        plan_scaf = resolve_cascade_floor_plan(
            task_trait='test_scaffold', cost_balance_mode='free_first_weighted',
            auto_escalate=True, explicit_complexity='auto',
            prompt_declared_complexity=None, explicit_exec_roles='auto',
            policy=p_zero,
        )
        self.assertEqual(plan_scaf['free_trial_reason'], 'natural_e3_floor')
        p_admin = normalize_cascade_routing_policy(
            {'trait_min_exec_ranks': {'domain_module': 3}}
        )
        plan_admin = resolve_cascade_floor_plan(
            task_trait='domain_module', cost_balance_mode='free_first_weighted',
            auto_escalate=True, explicit_complexity='auto',
            prompt_declared_complexity=None, explicit_exec_roles='auto',
            policy=p_admin,
        )
        self.assertEqual(plan_admin['free_trial_reason'], 'hard_floor_trait')
        self.assertIsNone(plan_admin['free_trial_min_rank'])

        res_omit = apply_user_selection_policy([], {})
        res_exp = apply_user_selection_policy(
            [], {'cascade_routing_policy': default_cascade_routing_policy()}
        )
        self.assertEqual(
            res_omit['selection_policy_digest'],
            res_exp['selection_policy_digest'],
        )
        self.assertFalse(res_omit['explicit_cascade_routing_policy'])
        self.assertTrue(res_exp['explicit_cascade_routing_policy'])

    def test_layered_config_scope_and_partial_reset(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gpath, ppath = root / 'global.json', root / 'project.json'
            with self.assertRaises(LayeredConfigError):
                apply_config_patch(
                    root,
                    {'cascade_routing_policy': {'max_free_trials_per_dispatch': 0}},
                    target_scope='global', require_cas=False,
                    global_config_path=gpath, project_config_path=ppath,
                )
            apply_config_patch(
                root,
                {'cascade_routing_policy': {'trait_min_exec_ranks': {'domain_module': 3}}},
                target_scope='project', require_cas=False,
                global_config_path=gpath, project_config_path=ppath,
            )
            apply_config_patch(
                root,
                {'cascade_routing_policy': {'trait_min_exec_ranks': {'adapter_integration': 3}}},
                target_scope='project', require_cas=False,
                global_config_path=gpath, project_config_path=ppath,
            )
            eff = load_effective_config(
                root, global_config_path=gpath, project_config_path=ppath
            )['effective']['cascade_routing_policy']
            self.assertEqual(eff['trait_min_exec_ranks']['domain_module'], 3)
            self.assertEqual(eff['trait_min_exec_ranks']['adapter_integration'], 3)
            apply_config_patch(
                root,
                {'cascade_routing_policy': {'trait_min_exec_ranks': {'domain_module': None}}},
                target_scope='project', require_cas=False,
                global_config_path=gpath, project_config_path=ppath,
            )
            eff2 = load_effective_config(
                root, global_config_path=gpath, project_config_path=ppath
            )['effective']['cascade_routing_policy']
            self.assertEqual(eff2['trait_min_exec_ranks']['domain_module'], 2)
            self.assertEqual(eff2['trait_min_exec_ranks']['adapter_integration'], 3)


class DualFloorPaidLowTierIsolationTests(unittest.TestCase):
    """Group 2: Dual floor isolation of paid low-tier (E3) models."""

    def _alloc(self, exec_rows, **extra):
        rows = [*exec_rows, *audit_rows(_AUDIT_FAMILIES)]
        return allocate_package_topology(
            rows,
            eligible_exec_roles=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
            min_exec_rank=2,
            free_trial_min_rank=1,
            task_trait='domain_module',
            cost_balance_mode='free_first_weighted',
            project_id='proj-cf',
            now_ts=1500,
            max_credit_multiplier=2.0,
            **extra,
        )

    def test_six_dual_floor_isolation_scenarios(self):
        e3_free = work_row('e3_free', 'fam-e3', tier='tier_e3', pool='pool-free', cost=0.0, model='m-e3f')
        e3_paid = work_row('e3_paid', 'fam-e3p', tier='tier_e3', pool='pool-e3p', cost=0.1, model='m-e3p')
        e2_paid = work_row('e2_paid', 'fam-e2', tier='tier_e2', pool='pool-e2', cost=0.6, model='m-e2')

        # 1. Free candidate missing -> selects paid E2, never paid E3
        r1 = self._alloc([e3_paid, e2_paid])
        self.assertEqual(r1['package_routing']['selected_role'], 'EXEC-E2')
        self.assertEqual(r1['exec_assignments']['EXEC-E2']['profile_id'], 'e2_paid')

        # 2. Free pool disabled via pool_gates -> selects paid E2
        gated = apply_user_selection_policy(
            [e3_free, e3_paid, e2_paid],
            {'pool_gates': {'pool-free': {'enabled': False}}},
        )['selected_profiles']
        r2 = self._alloc(gated)
        self.assertEqual(r2['package_routing']['selected_role'], 'EXEC-E2')

        # 3. Free quota exhausted -> selects paid E2
        e3_exhausted = dict(e3_free, quota_exhausted=True)
        r3 = self._alloc([e3_exhausted, e3_paid, e2_paid])
        self.assertEqual(r3['package_routing']['selected_role'], 'EXEC-E2')

        # 4. Free candidate circuit open -> selects paid E2
        fails = [
            sample_record(
                'proj-cf', 'pool-free', 'm-e3f', False, ts=1400 + i,
                dispatch_id=f'd{i}', role='EXEC-E3', task_trait='domain_module',
                verification_ok=False,
            )
            for i in range(5)
        ]
        r4 = self._alloc([e3_free, e3_paid, e2_paid], recent_records=fails)
        self.assertEqual(r4['package_routing']['selected_role'], 'EXEC-E2')

        # 5. Only paid E3 (0.1) available, no E2/E1 -> must Hold
        with self.assertRaises(AllocationHoldError):
            self._alloc([e3_paid])

        # 6. Paid E3 (0.1) cheaper than paid E2 (0.6) -> must select E2
        r6 = self._alloc([e3_paid, e2_paid])
        self.assertEqual(r6['exec_assignments']['EXEC-E2']['profile_id'], 'e2_paid')


class MonotonicCascadeAndDagTests(unittest.TestCase):
    """Group 3: Monotonic 6-state escalation, word-count immunity, and DAG."""

    def test_long_spec_3_step_chain_and_word_count_immunity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root)
            long_spec = ('Detailed domain contract specification.\n' * 200)
            self.assertGreater(len(long_spec), 6500)
            body = long_spec + '\n## Exclusive Write Set\n- `inside_a.py`\n- `inside_b.py`\n'
            pkgs = [_strict_package('WP-P1-COST-CONTRACT', trait='domain_module',
                                    write_set=['inside_a.py', 'inside_b.py'])]
            _write_trellis_task(root, 'cost-task', pkgs, body)
            seen_pools = []

            def handler(runnable, prompt, exec_root, **kwargs):
                pool = runnable['pool']
                seen_pools.append(pool)
                if pool == 'pool-e1':
                    return _outcome(ok=True, reply_text='fixed by e1')
                return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')

            code, receipt, run_mock = _run_dispatch(
                root, models,
                ['--trellis-task', 'cost-task', '--wp-id', 'WP-P1-COST-CONTRACT',
                 '--quota-evidence', quota],
                run_effect=_bound_launch_runner(root, handler),
            )
            self.assertEqual(code, 0, receipt)
            self.assertEqual(run_mock.call_count, 3)
            self.assertEqual(seen_pools, ['pool-e3', 'pool-e2', 'pool-e1'])
            roles = [t['role'] for t in receipt['escalation_trace']]
            self.assertEqual(roles, ['EXEC-E3', 'EXEC-E2', 'EXEC-E1'])
            self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E1')

    def test_budget_zero_vs_one_and_monotonic_no_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            # Budget 0: starts directly at E2
            quota0, models0 = _setup_cascade_project(
                root, extra_config={'cascade_routing_policy': {'max_free_trials_per_dispatch': 0}}
            )
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            seen0 = []
            code0, rec0, _ = _run_dispatch(
                root, models0,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM', '--quota-evidence', quota0],
                run_effect=_bound_launch_runner(
                    root, lambda r, p, er, **k: (seen0.append(r['pool']), _outcome())[1]
                ),
            )
            self.assertEqual(code0, 0, rec0)
            self.assertEqual(seen0, ['pool-e2'])

        with tempfile.TemporaryDirectory() as td:
            # Attempt 1 runs paid E2 (E3 unavailable initially) and fails;
            # Attempt 2 has E3 restored, yet state machine must NOT fall back to E3.
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root, e3_evidence=False)
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            seen = []

            def handler(runnable, prompt, exec_root, **kwargs):
                seen.append(runnable['pool'])
                if runnable['pool'] == 'pool-e2':
                    record_evidence(
                        root, pool='pool-e3', model='model-e3',
                        evidence_tier='verified_isolated_write',
                        now_ts=12000, ttl_seconds=3600,
                    )
                    return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')
                return _outcome(ok=True)

            code, receipt, _ = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                 '--quota-evidence', quota, '--probe-budget', '0'],
                run_effect=_bound_launch_runner(root, handler),
            )
            self.assertEqual(code, 0, receipt)
            self.assertEqual(seen, ['pool-e2', 'pool-e1'])

        with tempfile.TemporaryDirectory() as td:
            # Attempt 1 runs E1 and fails -> immediate terminal, no downgrade.
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root)
            pkgs = [_strict_package('WP-CORE', trait='core_architecture', write_set=['inside.py'])]
            _write_trellis_task(root, 'core-task', pkgs, _task_with_write_set('inside.py'))
            seen_e1 = []
            code, receipt, run_mock = _run_dispatch(
                root, models,
                ['--trellis-task', 'core-task', '--wp-id', 'WP-CORE', '--quota-evidence', quota],
                run_effect=_bound_launch_runner(
                    root, lambda r, p, er, **k: (
                        seen_e1.append(r['pool']),
                        _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text=''),
                    )[1]
                ),
            )
            self.assertEqual(code, 2, receipt)
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(seen_e1, ['pool-e1'])

    def test_not_started_preserves_free_trial_budget_and_families(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root)
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            calls = [0]
            observed_author_families = []
            real_select = dispatch_command.select_seats

            def spy_select(*a, **kw):
                observed_author_families.append(tuple(kw.get('author_families') or ()))
                return real_select(*a, **kw)

            def handler(runnable, prompt, exec_root, **kwargs):
                calls[0] += 1
                if calls[0] == 1:
                    return _outcome(ok=False, error_code='spawn_failed', exit_code=1,
                                    reply_text='', process_spawned=False)
                return _outcome(ok=True, reply_text='ok on second try')

            code, receipt, run_mock = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM', '--quota-evidence', quota],
                run_effect=_bound_launch_runner(root, handler),
                select_effect=spy_select,
            )
            self.assertEqual(code, 0, receipt)
            self.assertEqual(run_mock.call_count, 2)
            # Attempt 1 was not_started: free_trials_used not consumed -> Attempt 2 still gets E3,
            # and cumulative_exec_families was not polluted by Attempt 1.
            self.assertEqual(receipt['escalation_trace'][0]['stop_proof_status'], 'not_started')
            self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E3')
            self.assertEqual(observed_author_families, [(), ()])

    def test_business_dag_orchestrator_cascade_and_claim_immutability(self):
        with tempfile.TemporaryDirectory() as td:
            writes, audits = _dag_candidates()
            writes = [dict(w, credit_multiplier=0.0 if w['tier'] == 'tier_e3' else 0.5)
                      for w in writes]
            cands = writes + audits
            # Without cascade_routing_policy: legacy behavior (stage_util=domain_module -> E2)
            orch_legacy, _ = _new_dag(td)
            w_leg = orch_legacy.dispatch_ready_wave(
                cands, now_ts=1000, max_credit_multiplier=2.0,
                cost_balance_mode='free_first_weighted',
            )
            util_leg = [i for i in w_leg['dispatched'] if i['stage_id'] == 'stage_util'][0]
            self.assertEqual(util_leg['exec_role'], 'EXEC-E2')

        with tempfile.TemporaryDirectory() as td:
            writes, audits = _dag_candidates()
            writes = [dict(w, credit_multiplier=0.0 if w['tier'] == 'tier_e3' else 0.5)
                      for w in writes]
            cands = writes + audits
            orch, _ = _new_dag(td)
            policy_kw = {
                'cost_balance_mode': 'free_first_weighted',
                'cascade_routing_policy': default_cascade_routing_policy(),
            }
            w1 = orch.dispatch_ready_wave(cands, now_ts=1000, max_credit_multiplier=2.0, **policy_kw)
            util1 = [i for i in w1['dispatched'] if i['stage_id'] == 'stage_util'][0]
            self.assertEqual(util1['exec_role'], 'EXEC-E3')
            # Never switches seat inside an active bound claim
            w_mid = orch.dispatch_ready_wave(cands, now_ts=1010, max_credit_multiplier=2.0, **policy_kw)
            self.assertEqual(w_mid['dispatched'], [])
            self.assertEqual(orch._stages['stage_util']['active_role'], 'EXEC-E3')
            # Fail and requeue: free_trials_used is monotonically recorded -> next wave picks E2
            orch.finish_execution_and_verify(
                'stage_util', verification_passed=False, qualified_stop_proven=True, now_ts=1020
            )
            self.assertEqual(orch._stages['stage_util']['free_trials_used'], 1)
            orch.requeue_stage_for_remediation('stage_util')
            w2 = orch.dispatch_ready_wave(cands, now_ts=1030, max_credit_multiplier=2.0, **policy_kw)
            util2 = [i for i in w2['dispatched'] if i['stage_id'] == 'stage_util'][0]
            self.assertEqual(util2['exec_role'], 'EXEC-E2')


class WritesetPollutionAndHandoffTests(unittest.TestCase):
    """Group 4: All 9 real Git repo writeset pollution & handoff scenarios."""

    def _check_scenario(self, pre_fn, attempt_fn, *, resolved_ws=('inside.py',)):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            if pre_fn is not None:
                pre_fn(repo)
            base = dispatch_command._capture_escalation_workspace_state(repo)
            self.assertTrue(base['ok'])
            attempt_fn(repo)
            after = dispatch_command._capture_escalation_workspace_state(repo)
            self.assertTrue(after['ok'])
            return dispatch_command._check_escalation_workspace(
                repo, base, after, list(resolved_ws)
            )

    def test_writeset_pollution_scenarios_1_to_7(self):
        # 1. Committed outside file (worktree clean, HEAD changed)
        hold1, _ = self._check_scenario(
            None,
            lambda r: (
                (r / 'outside.py').write_text('x = 2\n', encoding='utf-8'),
                _git(r, 'add', 'outside.py'),
                _git(r, 'commit', '-m', 'outside commit'),
            ),
        )
        self.assertEqual(hold1['code'], 'escalation_writeset_polluted')

        # 2. Pre-dirty outside file modified again in Attempt 1
        hold2, _ = self._check_scenario(
            lambda r: (r / 'outside.py').write_text('x = dirty1\n', encoding='utf-8'),
            lambda r: (r / 'outside.py').write_text('x = dirty2\n', encoding='utf-8'),
        )
        self.assertEqual(hold2['code'], 'escalation_writeset_polluted')

        # 3. Pre-MM outside file: Attempt 1 only changes index blob (MM + worktree unchanged)
        def _pre_mm(r):
            (r / 'outside.py').write_text('staged_v1\n', encoding='utf-8')
            _git(r, 'add', 'outside.py')
            (r / 'outside.py').write_text('worktree_same\n', encoding='utf-8')

        def _mut_index_only(r):
            (r / 'outside.py').write_text('staged_v2\n', encoding='utf-8')
            _git(r, 'add', 'outside.py')
            (r / 'outside.py').write_text('worktree_same\n', encoding='utf-8')

        hold3, _ = self._check_scenario(_pre_mm, _mut_index_only)
        self.assertEqual(hold3['code'], 'escalation_writeset_polluted')

        # 4. Uncommitted git mv outside.py inside.py (cross-writeset rename)
        hold4, _ = self._check_scenario(
            None, lambda r: _git(r, 'mv', '-f', 'outside.py', 'inside.py')
        )
        self.assertEqual(hold4['code'], 'escalation_writeset_polluted')

        # 5. Write to .gitignore-ignored file outside writeset
        def _pre_ign(r):
            (r / '.gitignore').write_text('ignored_out.log\n', encoding='utf-8')
            _git(r, 'add', '.gitignore')
            _git(r, 'commit', '-m', 'ignore')

        hold5, _ = self._check_scenario(
            _pre_ign,
            lambda r: (r / 'ignored_out.log').write_text('secret\n', encoding='utf-8'),
        )
        self.assertEqual(hold5['code'], 'escalation_writeset_polluted')

        # 6. Persistent ignored_overflow before & after in real Git repo -> escalation_snapshot_unverifiable
        with tempfile.TemporaryDirectory() as ov_tmp:
            ov_repo = Path(ov_tmp)
            _init_git_repo(ov_repo)
            (ov_repo / '.gitignore').write_text('ign_dir/\n', encoding='utf-8')
            _git(ov_repo, 'add', '.gitignore')
            _git(ov_repo, 'commit', '-m', 'add gitignore')
            ign_dir = ov_repo / 'ign_dir'
            ign_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(5):
                (ign_dir / f'f{idx}.log').write_text(f'v1-{idx}\n', encoding='utf-8')
            with mock.patch('synodx.orchestration.dispatch.dispatch_executor_profile._IGNORED_SNAPSHOT_CAP', 3):
                base_ov = dispatch_command._capture_escalation_workspace_state(ov_repo)
                self.assertTrue(base_ov['ok'])
                self.assertTrue(base_ov['has_ignored_overflow'])
                (ign_dir / 'f4.log').write_text('v2-4-modified\n', encoding='utf-8')
                after_ov = dispatch_command._capture_escalation_workspace_state(ov_repo)
                self.assertTrue(after_ov['ok'])
                self.assertTrue(after_ov['has_ignored_overflow'])
            hold6, _ = dispatch_command._check_escalation_workspace(
                ov_repo, base_ov, after_ov, ['inside.py']
            )
            self.assertEqual(hold6['code'], 'escalation_snapshot_unverifiable')

        # 7. Nested untracked file outside writeset
        def _nested(r):
            p = r / 'sub' / 'nested' / 'extra.py'
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('z = 9\n', encoding='utf-8')

        hold7, _ = self._check_scenario(None, _nested)
        self.assertEqual(hold7['code'], 'escalation_writeset_polluted')

    def test_untouched_pre_dirty_allowed_and_bounded_two_step_handoff(self):
        # 8. Pre-existing unrelated dirty file untouched -> allowed, excluded from diff stat
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            (repo / 'outside.py').write_text('preexisting_dirty\n', encoding='utf-8')
            base = dispatch_command._capture_escalation_workspace_state(repo)
            (repo / 'inside.py').write_text('y = 2\n', encoding='utf-8')
            after = dispatch_command._capture_escalation_workspace_state(repo)
            hold, changed = dispatch_command._check_escalation_workspace(
                repo, base, after, ['inside.py']
            )
            self.assertIsNone(hold)
            self.assertEqual(changed, {'inside.py'})
            stat = dispatch_command._escalation_diff_stat(repo, base['head'], sorted(changed))
            self.assertIn('inside.py', stat)
            self.assertNotIn('outside.py', stat)

        # 9. E3 -> E2 -> E1 two consecutive failure handoffs: bounded <= handoff_max_chars
        #    and zero git reset destruction of inside.py edits.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(
                root, extra_config={'cascade_routing_policy': {'handoff_max_chars': 400}}
            )
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            prompts = []

            def handler(runnable, prompt, exec_root, **kwargs):
                prompts.append(prompt)
                pool = runnable['pool']
                if pool == 'pool-e3':
                    (root / 'inside.py').write_text('y = "from_e3"\n', encoding='utf-8')
                    return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')
                if pool == 'pool-e2':
                    self.assertIn('from_e3', (root / 'inside.py').read_text(encoding='utf-8'))
                    (root / 'inside.py').write_text('y = "from_e2"\n', encoding='utf-8')
                    return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')
                self.assertIn('from_e2', (root / 'inside.py').read_text(encoding='utf-8'))
                return _outcome(ok=True, reply_text='done')

            code, receipt, _ = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM', '--quota-evidence', quota],
                run_effect=_bound_launch_runner(root, handler),
            )
            self.assertEqual(code, 0, receipt)
            self.assertEqual(len(prompts), 3)
            for p in prompts[1:]:
                marker = '## Prior Attempt Handoff (Escalated)'
                self.assertIn(marker, p)
                handoff_block = p[p.index(marker):]
                self.assertLessEqual(len(handoff_block), 400)


class VerificationTruthTableAndStopProofTests(unittest.TestCase):
    """Group 5: Verification truth table, cooldown isolation, and stop proof."""

    def test_invocation_failed_skips_verify_and_never_counts_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root)
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            marker = root / 'verify_ran.txt'
            vcmd = f'"{sys.executable}" -c "open(r\'{marker}\', \'w\').write(\'1\')"'
            code, receipt, _ = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                 '--quota-evidence', quota, '--no-auto-escalate',
                 '--verify-cmd', vcmd],
                run_effect=_bound_launch_runner(
                    root, lambda r, p, er, **k: _outcome(
                        ok=False, error_code='crash', exit_code=1, reply_text=''
                    )
                ),
            )
            self.assertEqual(code, 2, receipt)
            self.assertFalse(marker.exists())
            self.assertNotIn('verification', receipt)
            recs, _ = load_dispatch_telemetry(root)
            self.assertTrue(recs)
            self.assertIs(recs[-1]['ok'], False)
            self.assertIs(recs[-1]['scheduling_decision']['invocation_ok'], False)

    def test_verify_failure_escalates_without_infra_cooldown_and_preserves_exit_code(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root)
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            flag = root / 'pass_flag.txt'
            vcmd = (f'"{sys.executable}" -c "import os, sys; '
                    f'sys.exit(0 if os.path.exists(r\'{flag}\') else 7)"')

            def handler(runnable, prompt, exec_root, **kwargs):
                if runnable['pool'] == 'pool-e2':
                    flag.write_text('ok', encoding='utf-8')
                return _outcome(ok=True, reply_text='done')

            code, receipt, run_mock = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                 '--quota-evidence', quota, '--verify-cmd', vcmd],
                run_effect=_bound_launch_runner(root, handler),
            )
            self.assertEqual(code, 0, receipt)
            self.assertEqual(run_mock.call_count, 2)
            self.assertEqual(receipt['escalation_trace'][0]['role'], 'EXEC-E3')
            self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
            cooldowns = load_project_active_cooldowns(root, now_ts=_NOW + 5)
            self.assertNotIn(('pool-e3', 'model-e3'), cooldowns)
            recs, _ = load_dispatch_telemetry(root)
            e3_rec = [r for r in recs if r['pool'] == 'pool-e3'][-1]
            self.assertIs(e3_rec['ok'], False)
            self.assertIs(e3_rec['scheduling_decision']['invocation_ok'], True)
            self.assertIs(e3_rec['scheduling_decision']['verification_ok'], False)
            self.assertEqual(e3_rec['scheduling_decision']['task_trait'], 'domain_module')

        # Also check exit_code == 7 preserved when verify fails on terminal attempt
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(
                root, extra_config={'cascade_routing_policy': {'escalate_on_verify_failure': False}}
            )
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            vcmd = f'"{sys.executable}" -c "import sys; sys.exit(7)"'
            code, receipt, run_mock = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                 '--quota-evidence', quota, '--verify-cmd', vcmd],
                run_effect=_bound_launch_runner(root, lambda r, p, er, **k: _outcome()),
            )
            self.assertEqual(code, 0, receipt)
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(receipt['verification']['status'], 'failed')
            self.assertEqual(receipt['verification']['exit_code'], 7)

    def test_verify_timeout_unproven_stop_blocks_all_paths(self):
        fake_verify = (1, 100.0, 101.0, 'timed out', True, False)
        for label, extra_args in (
            ('auto_escalate', []),
            ('no_auto_escalate', ['--no-auto-escalate']),
        ):
            with self.subTest(path=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                _init_git_repo(root)
                quota, models = _setup_cascade_project(root)
                pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
                _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
                with mock.patch.object(
                    dispatch_command, '_run_explicit_verify', return_value=fake_verify
                ):
                    code, receipt, run_mock = _run_dispatch(
                        root, models,
                        ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                         '--quota-evidence', quota, '--verify-cmd', 'echo check',
                         *extra_args],
                        run_effect=_bound_launch_runner(
                            root, lambda r, p, er, **k: {**_outcome(), 'qualified_stop_proven': True}
                        ),
                    )
                self.assertEqual(code, 2, receipt)
                self.assertEqual(run_mock.call_count, 1)
                self.assertIs(receipt['execution']['qualified_stop_proven'], False)
                self.assertIs(receipt['execution']['executor_qualified_stop_proven'], True)
                self.assertIs(receipt['verification']['timed_out'], True)
                self.assertIs(receipt['verification']['stop_proven'], False)

    def test_cross_attempt_verification_cleanup_prevents_stale_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root, include_e1=True)
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            vcmd = f'"{sys.executable}" -c "import sys; sys.exit(7)"'

            def handler(runnable, prompt, exec_root, **kwargs):
                if runnable['pool'] == 'pool-e3':
                    return _outcome(ok=True)
                return _outcome(ok=False, error_code='crash', exit_code=1, reply_text='')

            code, receipt, run_mock = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                 '--quota-evidence', quota, '--verify-cmd', vcmd],
                run_effect=_bound_launch_runner(root, handler),
            )
            self.assertEqual(code, 2, receipt)
            self.assertEqual(run_mock.call_count, 3)
            self.assertNotIn('verification', receipt)


class LinkedWorktreeTelemetryAndCircuitTests(unittest.TestCase):
    """Group 6: Linked worktree telemetry, fingerprints, and P1/P2/P3 circuit."""

    def test_extract_fingerprint_str_variants(self):
        self.assertIsNone(_extract_fingerprint_str(None, 'k'))
        self.assertEqual(_extract_fingerprint_str({'k': 'fp-123'}, 'k'), 'fp-123')
        self.assertEqual(
            _extract_fingerprint_str({'k': {'fingerprint': 'fp-456'}}, 'k'),
            'fp-456',
        )
        self.assertIsNone(_extract_fingerprint_str({'k': {'fingerprint': ''}}, 'k'))

    def test_linked_worktree_project_id_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            main_repo = Path(td) / 'main'
            main_repo.mkdir()
            _init_git_repo(main_repo)
            quota, models = _setup_cascade_project(main_repo, project_id=None)
            wt_repo = Path(td) / 'wt1'
            _git(main_repo, 'worktree', 'add', '-b', 'wt-branch', str(wt_repo))
            try:
                self.assertTrue((wt_repo / '.git').is_file())
                cfg_src = main_repo / '.git' / 'synodx' / 'project-config.json'
                cfg_obj = json.loads(cfg_src.read_text(encoding='utf-8'))
                cfg_obj.pop('project_id', None)
                from tests._owner_auth_helper import test_mode_auth
                cfg_obj['mode'] = 'active'
                cfg_obj['mode_authorization'] = test_mode_auth(wt_repo, wt_repo.name)
                cfg_src.write_text(json.dumps(cfg_obj), encoding='utf-8')
                pid_write = resolve_telemetry_project_id(wt_repo)
                for idx in range(5):
                    record_dispatch_telemetry(
                        wt_repo, pool='pool-e3', model='model-e3', role='EXEC-E3',
                        ok=False, dispatch_id=f'wt-d{idx}', attempt_index=1,
                        now_ts=_NOW - 50 + idx, project_id=pid_write,
                        scheduling_decision={
                            'task_trait': 'domain_module',
                            'invocation_ok': True,
                            'verification_ok': False,
                        },
                    )
                recs, _ = load_dispatch_telemetry(wt_repo)
                self.assertEqual(len(recs), 5)
                self.assertTrue(all(r['project_id'] == pid_write for r in recs))
                pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
                _write_trellis_task(wt_repo, 'dom-task', pkgs, _task_with_write_set('inside.py'))
                code, receipt, _ = _run_dispatch(
                    wt_repo, models,
                    ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                     '--quota-evidence', quota],
                    run_effect=_bound_launch_runner(wt_repo, lambda r, p, er, **k: _outcome()),
                )
                self.assertEqual(code, 0, receipt)
                self.assertEqual(receipt['seats']['execution'][0]['role'], 'EXEC-E2')
            finally:
                _git(main_repo, 'worktree', 'remove', '--force', str(wt_repo))

    @staticmethod
    def _has_circuit_diag(sel) -> bool:
        diag_r = [
            r for item in (sel.get('selection_diagnostics') or {}).get('filtered_out', ())
            for r in item.get('reasons', ())
        ]
        skip_r = [
            item.get('reason')
            for bucket in (sel.get('skipped') or {}).values()
            if isinstance(bucket, list)
            for item in bucket if isinstance(item, dict)
        ]
        return 'free_trial_circuit_open' in diag_r or 'free_trial_circuit_open' in skip_r

    @staticmethod
    def _circuit_records() -> list[dict]:
        return [
            sample_record(
                'proj-cf', 'pool-e3', 'model-e3', True, ts=_NOW - 100 + i,
                dispatch_id=f'scaf-{i}', role='EXEC-E3',
                task_trait='test_scaffold', verification_ok=True,
            )
            for i in range(10)
        ] + [
            sample_record(
                'proj-cf', 'pool-e3', 'model-e3', False, ts=_NOW - 50 + i,
                dispatch_id=f'dom-{i}', role='EXEC-E3',
                task_trait='domain_module', verification_ok=False,
            )
            for i in range(5)
        ]

    def test_trait_isolated_circuit_and_p1_p2_p3_probe_filtering(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota_path, models = _setup_cascade_project(root, e3_evidence=False)
            quota_rows = json.loads(Path(quota_path).read_text(encoding='utf-8'))
            quota_map = {(r['pool'], r['model']): r for r in quota_rows}
            base = root / '.git' / 'synodx'
            executors = json.loads((base / 'turn-executors.json').read_text(encoding='utf-8'))['executors']
            records = self._circuit_records()
            probed_calls = []

            def _obs_prober(items, **_kw):
                probed_calls.extend((it['pool'], it['model']) for it in items)
                return [
                    {'pool': it['pool'], 'model': it['model'],
                     'evidence_tier': it['evidence_tier'], 'ok': True, 'checked_at': _NOW}
                    for it in items
                ]

            only_e3 = [m for m in models if m['pool'] == 'pool-e3']
            for q_flag in (False, True):
                q_map = {
                    **quota_map,
                    ('pool-e3', 'model-e3'): {
                        **quota_map[('pool-e3', 'model-e3')], 'quota_exhausted': q_flag,
                    },
                }
                for q_label, cand_models, expect_ok in (
                    ('p1_only_e3', only_e3, False),
                    ('p2_p3_zero_cov_and_preferred', models, True),
                ):
                    with self.subTest(queue=q_label, quota_exhausted=q_flag):
                        probed_calls.clear()
                        bstate = {'remaining': 2, 'p1_used': 0, 'p23_used': 0, 'probed_keys': set()}
                        sel = select_seats(
                            root, models=cand_models,
                            selection_policy={
                                'cost_balance_mode': 'free_first_weighted',
                                'pool_preferred_models': {'pool-e3': ['model-e3']},
                            },
                            executors=executors, exec_roles=('EXEC-E3',), audit_roles=(),
                            evidence_policy={}, quota_evidence=q_map, now_ts=_NOW,
                            eligible_exec_roles=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
                            min_exec_rank=2, free_trial_min_rank=1,
                            task_trait='domain_module', recent_records=records,
                            project_id='proj-cf', pool_coverage_probe=True,
                            probe_budget=2, probe_budget_state=bstate, prober=_obs_prober,
                        )
                        self.assertIs(sel['ok'], expect_ok, sel)
                        if expect_ok:
                            self.assertEqual(sel['exec_seats'][0]['role'], 'EXEC-E2')
                        self.assertNotIn(('pool-e3', 'model-e3'), probed_calls)
                        self.assertEqual(sel['probe_budget']['p1_used'], 0)
                        self.assertEqual(sel['probe_budget']['p23_used'], 0)
                        self.assertEqual(sel['probe_budget']['remaining'], 2)
                        self.assertFalse(any(k[:2] == ('pool-e3', 'model-e3') for k in bstate['probed_keys']))
                        self.assertTrue(self._has_circuit_diag(sel), sel)
                        if not expect_ok and not q_flag:
                            audit = audit_preferred_roster_skips(
                                sel['selection_diagnostics'],
                                {'pool_preferred_models': {'pool-e3': ['model-e3']}},
                                selected_profiles=[],
                            )
                            self.assertTrue(any(
                                'free_trial_circuit_open' in (s.get('reasons') or ())
                                for s in audit.get('skipped_preferred_models', [])
                            ), audit)

            # Control: test_scaffold stays closed (selects free E3 once evidence exists)
            record_evidence(
                root, pool='pool-e3', model='model-e3',
                evidence_tier='verified_isolated_write', now_ts=_NOW - 10, ttl_seconds=3600,
            )
            sel_scaf = select_seats(
                root, models=models,
                selection_policy={'cost_balance_mode': 'free_first_weighted'},
                executors=executors, exec_roles=('EXEC-E3',), audit_roles=(),
                evidence_policy={}, quota_evidence=quota_map, now_ts=_NOW,
                eligible_exec_roles=('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
                min_exec_rank=1, free_trial_min_rank=None,
                task_trait='test_scaffold', recent_records=records, project_id='proj-cf',
            )
            self.assertTrue(sel_scaf['ok'], sel_scaf)
            self.assertEqual(sel_scaf['exec_seats'][0]['role'], 'EXEC-E3')

    def test_circuit_half_open_recovery_by_cooldown_and_fingerprint(self):
        samples = [
            {'passed': False, 'ts': 1000 + i, 'fingerprint': 'fp-v1'}
            for i in range(5)
        ]
        pol = normalize_cascade_routing_policy({'circuit_half_open_cooldown_sec': 600})
        open_res = evaluate_free_trial_circuit(
            samples, policy=pol, now_ts=1200, current_fingerprint='fp-v1',
        )
        self.assertEqual(open_res['state'], 'open')
        self.assertTrue(open_res['skip_free_trial'])

        cd_res = evaluate_free_trial_circuit(
            samples, policy=pol, now_ts=1700, current_fingerprint='fp-v1',
        )
        self.assertEqual(cd_res['state'], 'half_open')
        self.assertEqual(cd_res['reason'], 'cooldown_elapsed')
        self.assertFalse(cd_res['skip_free_trial'])

        fp_res = evaluate_free_trial_circuit(
            samples, policy=pol, now_ts=1200, current_fingerprint='fp-v2',
        )
        self.assertEqual(fp_res['state'], 'half_open')
        self.assertEqual(fp_res['reason'], 'fingerprint_changed')
        self.assertFalse(fp_res['skip_free_trial'])


class TestR1AuditRegressions(unittest.TestCase):
    """Group 7: Round-1 audit blocker regressions across WP1/WP2/WP3."""

    def test_stop_verify_process_tree_nt_taskkill_fail_and_communicate_timeout(self):
        proc = mock.MagicMock()
        proc.pid = 42424
        proc.poll.return_value = 0
        proc.wait.return_value = 0
        with mock.patch('synodx.interfaces.cli.dispatch_command.os.name', 'nt'):
            with mock.patch('synodx.interfaces.cli.dispatch_command.subprocess.run',
                            return_value=subprocess.CompletedProcess(['taskkill'], 1)):
                self.assertFalse(dispatch_command._stop_verify_process_tree(proc))
            with mock.patch('synodx.interfaces.cli.dispatch_command.subprocess.run',
                            side_effect=OSError('access denied')):
                self.assertFalse(dispatch_command._stop_verify_process_tree(proc))
            with mock.patch('synodx.interfaces.cli.dispatch_command.subprocess.run',
                            return_value=subprocess.CompletedProcess(['taskkill'], 0)):
                self.assertTrue(dispatch_command._stop_verify_process_tree(proc))

        fake_proc = mock.MagicMock()
        fake_proc.pid = 42425
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired('echo hi', 1),
            subprocess.TimeoutExpired('echo hi', 5),
        ]
        with mock.patch('synodx.interfaces.cli.dispatch_command.subprocess.Popen', return_value=fake_proc):
            with mock.patch('synodx.interfaces.cli.dispatch_command._stop_verify_process_tree',
                            return_value=True):
                rc, _st, _en, _out, timed_out, stop_proven = (
                    dispatch_command._run_explicit_verify('echo hi', Path('.'))
                )
        self.assertNotEqual(rc, 0)
        self.assertTrue(timed_out)
        self.assertFalse(stop_proven)

    def test_final_attempt_verify_timeout_unproven_stop_and_claim_retained(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root, include_e1=False)
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))

            def handler(runnable, prompt, exec_root, **kwargs):
                if runnable['pool'] == 'pool-e3':
                    return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')
                return {**_outcome(ok=True, reply_text='done'), 'qualified_stop_proven': True}

            fake_proc = mock.MagicMock()
            fake_proc.pid = 51515
            fake_proc.communicate.side_effect = [
                subprocess.TimeoutExpired('verify', 1),
                ('partial', 'stderr'),
            ]
            real_popen = subprocess.Popen

            def _selective_popen(*a, **kw):
                if kw.get('shell'):
                    return fake_proc
                return real_popen(*a, **kw)

            with mock.patch('synodx.interfaces.cli.dispatch_command.subprocess.Popen',
                            side_effect=_selective_popen):
                with mock.patch.object(dispatch_command, '_stop_verify_process_tree',
                                       return_value=False):
                    code, receipt, run_mock = _run_dispatch(
                        root, models,
                        ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                         '--quota-evidence', quota, '--verify-cmd', 'echo check'],
                        run_effect=_bound_launch_runner(root, handler),
                    )
            self.assertNotEqual(code, 0)
            self.assertEqual(run_mock.call_count, 2)
            self.assertIs(receipt['execution']['qualified_stop_proven'], False)
            self.assertIs(receipt['verification']['timed_out'], True)
            self.assertIs(receipt['verification']['stop_proven'], False)

            prof_e2 = encode_model_key('pool-e2', 'model-e2')
            claim = {'role': 'EXEC-E2', 'profile': prof_e2}
            self.assertFalse(
                dispatch_wave._receipt_matches_claim(receipt, code, claim, 'EXEC-E2', prof_e2)
            )
            self.assertFalse(dispatch_wave._can_release(receipt, 'EXEC-E2', prof_e2))
            # Even if status & claim_check matched, unproven stop still blocks release
            patched = {
                **receipt,
                'status': 'dispatched',
                'execution_claim_check': {
                    'enabled': True, 'matched': True,
                    'selected_role': 'EXEC-E2', 'selected_profile': prof_e2,
                },
            }
            self.assertFalse(
                dispatch_wave._receipt_matches_claim(patched, 0, claim, 'EXEC-E2', prof_e2)
            )
            self.assertFalse(dispatch_wave._can_release(patched, 'EXEC-E2', prof_e2))

    def test_cf_ssot_r1_001_rejects_engine_controlled_kwargs_and_holds_hard_floor(self):
        with tempfile.TemporaryDirectory() as td:
            writes, audits = _dag_candidates()
            free_e3 = [dict(w, credit_multiplier=0.0) for w in writes if w['tier'] == 'tier_e3']
            cands = free_e3 + audits
            orch, _ = _new_dag(td)
            for bad_kw in (
                {'free_trial_min_rank': 1},
                {'task_trait': 'test_scaffold'},
                {'free_trial_min_rank': 1, 'cascade_routing_policy': default_cascade_routing_policy()},
                {'task_trait': 'test_scaffold', 'cascade_routing_policy': default_cascade_routing_policy()},
            ):
                with self.assertRaises(OrchestrationError) as ctx:
                    orch.dispatch_ready_wave(
                        cands, now_ts=1000, max_credit_multiplier=2.0, **bad_kw,
                    )
                self.assertEqual(ctx.exception.code, 'engine_controlled_kwarg_rejected')

            # Hard-floor traits (core_architecture, high_risk_contract) strictly Hold with only free E3
            for trait in ('core_architecture', 'high_risk_contract'):
                specs = _dag_specs(td)
                specs['stage_core']['task_trait'] = trait
                orch_hf = BusinessDagOrchestrator(
                    _dag_workflow(), _dag_roles(), specs,
                    pool_tracker=_StubPoolTracker(), global_max_parallel=4,
                )
                wave = orch_hf.dispatch_ready_wave(
                    cands, now_ts=1000, max_credit_multiplier=2.0,
                    cost_balance_mode='free_first_weighted',
                    cascade_routing_policy=default_cascade_routing_policy(),
                )
                dispatched_ids = [item['stage_id'] for item in wave['dispatched']]
                self.assertNotIn('stage_core', dispatched_ids)
                self.assertIn('stage_core', wave['deferred'])

    def test_cf_ssot_r1_002_explicit_exec_role_no_free_downgrade(self):
        with tempfile.TemporaryDirectory() as td:
            writes, audits = _dag_candidates()
            free_e3 = [dict(w, credit_multiplier=0.0) for w in writes if w['tier'] == 'tier_e3']
            cands = free_e3 + audits
            base_kw = {
                'now_ts': 1000, 'max_credit_multiplier': 2.0,
                'cost_balance_mode': 'free_first_weighted',
                'cascade_routing_policy': default_cascade_routing_policy(),
            }
            # 1. Stage descriptor explicit exec_role='EXEC-E3' -> Hold (no free downgrade)
            specs_explicit = _dag_specs(td)
            specs_explicit['stage_util']['exec_role'] = 'EXEC-E3'
            orch_exp = BusinessDagOrchestrator(
                _dag_workflow(), _dag_roles(), specs_explicit,
                pool_tracker=_StubPoolTracker(), global_max_parallel=4,
            )
            w_exp = orch_exp.dispatch_ready_wave(cands, **base_kw)
            self.assertNotIn('stage_util', [i['stage_id'] for i in w_exp['dispatched']])

            # 2. External explicit_exec_roles='EXEC-E3' -> identical Hold
            orch_ext, _ = _new_dag(td)
            w_ext = orch_ext.dispatch_ready_wave(cands, explicit_exec_roles='EXEC-E3', **base_kw)
            self.assertNotIn('stage_util', [i['stage_id'] for i in w_ext['dispatched']])

            # 2b. explicit_exec_roles='auto' must not override stage exec_role
            specs_auto_bound = _dag_specs(td)
            specs_auto_bound['stage_util']['exec_role'] = 'EXEC-E3'
            orch_auto_bound = BusinessDagOrchestrator(
                _dag_workflow(), _dag_roles(), specs_auto_bound,
                pool_tracker=_StubPoolTracker(), global_max_parallel=4,
            )
            w_auto_bound = orch_auto_bound.dispatch_ready_wave(
                cands, explicit_exec_roles='auto', **base_kw,
            )
            self.assertNotIn('stage_util', [i['stage_id'] for i in w_auto_bound['dispatched']])
            self.assertIn('stage_util', w_auto_bound['deferred'])
            self.assertEqual(orch_auto_bound.stage_status('stage_util'), 'pending')
            self.assertIsNone(specs_auto_bound['stage_util'].get('active_claim'))

            # 3. Control: auto seat selection (no exec_role) dispatches free EXEC-E3
            orch_auto, _ = _new_dag(td)
            w_auto = orch_auto.dispatch_ready_wave(cands, **base_kw)
            util = [i for i in w_auto['dispatched'] if i['stage_id'] == 'stage_util']
            self.assertEqual(len(util), 1)
            self.assertEqual(util[0]['exec_role'], 'EXEC-E3')

    def test_cf_alloc_r1_b01_and_int_r1_b02_wave_capture_and_claim_parity(self):
        custom_pol = {'max_free_trials_per_dispatch': 1, 'circuit_min_samples': 7}
        captured = []
        tok_cap = dispatch_seats._ALLOCATION_CAPTURE_CTX.set(captured)
        try:
            rows = [work_row('e3_f', 'fam-e3', tier='tier_e3', pool='p-e3', cost=0.0, model='m-e3'),
                    *audit_rows(_AUDIT_FAMILIES)]
            dispatch_seats._run_allocation(
                rows,
                {'audit_roles': (), 'now_ts': 1500, 'max_credit_multiplier': 2.0,
                 'cost_balance_mode': 'free_first_weighted'},
                package={'eligible_exec_roles': ('EXEC-E1', 'EXEC-E2', 'EXEC-E3'),
                         'min_exec_rank': 2, 'free_trial_min_rank': 1,
                         'task_trait': 'domain_module',
                         'cascade_routing_policy': custom_pol},
            )
        finally:
            dispatch_seats._ALLOCATION_CAPTURE_CTX.reset(tok_cap)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][1].get('cascade_routing_policy'), custom_pol)

        # Wave worker with --no-auto-escalate + expected_exec_role/profile matches pre-allocated claim
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root)
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            claim = {'claim_id': 'c1', 'epoch': 1}
            orch, stage = _claim_parity_orch(root, claim)
            tok_clm = dispatch_wave._ACTIVE_CLAIM_CTX.set((orch, 'WP-DOM', claim))
            try:
                with mock.patch(
                    'synodx.orchestration.plan_review.plan_cross_review_engine.check_plan_approval_gate',
                    return_value={'ok': True},
                ):
                    e3_prof = encode_model_key('pool-e3', 'model-e3')
                    e2_prof = encode_model_key('pool-e2', 'model-e2')
                    e1_prof = encode_model_key('pool-e1', 'model-e1')
                    code_e3, rec_e3, _ = _run_dispatch(
                        root, models,
                        ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                         '--quota-evidence', quota, '--work-workspace', str(root),
                         '--no-auto-escalate', '--expected-exec-role', 'EXEC-E3',
                         '--expected-exec-profile', e3_prof],
                        run_effect=_bound_launch_runner(root, lambda r, p, er, **k: _outcome()),
                    )
                    self.assertEqual(code_e3, 0, rec_e3)
                    self.assertEqual(rec_e3['seats']['execution'][0]['role'], 'EXEC-E3')

                    stage['free_trial_closed'] = True
                    code_e2, rec_e2, _ = _run_dispatch(
                        root, models,
                        ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                         '--quota-evidence', quota, '--work-workspace', str(root),
                         '--no-auto-escalate', '--expected-exec-role', 'EXEC-E2',
                         '--expected-exec-profile', e2_prof],
                        run_effect=_bound_launch_runner(root, lambda r, p, er, **k: _outcome()),
                    )
                    self.assertEqual(code_e2, 0, rec_e2)
                    self.assertEqual(rec_e2['seats']['execution'][0]['role'], 'EXEC-E2')

                    stage['free_trial_closed'] = False
                    quota_r3, models_r3 = _setup_cascade_project(
                        root, extra_config={'cascade_routing_policy': {
                            'trait_min_exec_ranks': {'domain_module': 3},
                        }},
                    )
                    orch._stages['WP-DOM'] = _claim_parity_orch(root, claim)[1]
                    code_e1, rec_e1, _ = _run_dispatch(
                        root, models_r3,
                        ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                         '--quota-evidence', quota_r3, '--work-workspace', str(root),
                         '--no-auto-escalate', '--expected-exec-role', 'EXEC-E1',
                         '--expected-exec-profile', e1_prof],
                        run_effect=_bound_launch_runner(root, lambda r, p, er, **k: _outcome()),
                    )
                    self.assertEqual(code_e1, 0, rec_e1)
                    self.assertEqual(rec_e1['seats']['execution'][0]['role'], 'EXEC-E1')
            finally:
                dispatch_wave._ACTIVE_CLAIM_CTX.reset(tok_clm)

    def test_cf_alloc_r1_b02_advisory_pool_acl_enforced(self):
        exec_cand = work_row('exec-1', 'fam-exec', tier='tier_e1', pool='p-exec', cost=0.5, model='m-e1')
        s1_audits = [
            {
                'profile_id': f'aud-{i}', 'runtime_id': f'rt-{i}', 'model_id': f'm-{i}',
                'permission_set_id': 'readonly_zero_shell_zero_write',
                'origin_family': 'fam-exec' if i == 3 else f'fam-s{i}', 'backend_pool_id': f'p{i}',
                'tier': 'tier_s1', 'evidence_tier': 'verified_readonly_invocation',
                'handshake_passed': True, 'available': True, 'quota_exhausted': False,
                'expires_at': 5000, 'credit_multiplier': 0.5,
            }
            for i in range(4)
        ]
        rows = [exec_cand, *s1_audits]
        acl_only_audit = {
            'p-exec': ['EXEC'], 'p0': ['AUDIT'], 'p1': ['AUDIT'],
            'p2': ['AUDIT'], 'p3': ['AUDIT'],
        }
        res_blocked = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1',), audit_roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'),
            pool_allowed_roles=acl_only_audit, now_ts=1000,
            advisory_seats_enabled=True, advisory_seat_count=1,
            advisory_paid_cost_cap_ratio=1.0,
        )
        self.assertEqual(res_blocked['advisory_assignments'], [])

        acl_with_adv = {**acl_only_audit, **{f'p{i}': ['AUDIT', 'ADVISORY'] for i in range(4)}}
        res_allowed = allocate_diverse_topology(
            rows, exec_roles=('EXEC-E1',), audit_roles=('REVIEW-1', 'REVIEW-2', 'SUP-1'),
            pool_allowed_roles=acl_with_adv, now_ts=1000,
            advisory_seats_enabled=True, advisory_seat_count=1,
            advisory_paid_cost_cap_ratio=1.0,
        )
        self.assertEqual(len(res_allowed['advisory_assignments']), 1)
        self.assertEqual(res_allowed['advisory_assignments'][0]['role'], 'ADVISORY-1')
        self.assertIn(res_allowed['advisory_assignments'][0]['backend_pool_id'],
                      {'p0', 'p1', 'p2', 'p3'})

    def test_cf_strict_hold_code_and_trace_entry_verification_keys(self):
        rows = [work_row('exec-1', 'fam-exec'),
                *audit_rows(('fam-a1', 'fam-a2'))]
        for enabled, expected in (
            (True, 'insufficient_distinct_audit_families'),
            (False, 'insufficient_cross_family_audit_pool'),
        ):
            with self.subTest(advisory_seats_enabled=enabled):
                with self.assertRaises(AllocationHoldError) as caught:
                    allocate_diverse_topology(
                        rows, advisory_seats_enabled=enabled,
                        advisory_seat_count=1 if enabled else 0,
                        audit_quorum_shortage_strategy='strict_hold',
                    )
                self.assertEqual(caught.exception.code, expected)

        seat = {'role': 'EXEC-E1', 'pool': 'p-exec', 'model': 'm-e1',
                'family': 'fam-exec'}
        plain = dispatch_command._trace_entry(1, seat, {'execution': {}}, 0)
        self.assertNotIn('verification_status', plain)
        self.assertNotIn('verification_exit_code', plain)
        verified = dispatch_command._trace_entry(
            1, seat, {'execution': {}, 'verification': {
                'status': 'failed', 'exit_code': 7}}, 2)
        self.assertEqual(verified['verification_status'], 'failed')
        self.assertEqual(verified['verification_exit_code'], 7)

    def test_cf_dispatch_r1_b01_no_fallback_to_e3_after_e2_fail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(
                root, include_e1=False, e3_evidence=False,
                extra_config={'pool_allowed_roles': {'pool-e3': ['EXEC-E3']}},
            )
            # Upgrade pool-e3 model to tier_e1 (high capability, 0.0 cost, but ACL only EXEC-E3)
            for m in models:
                if m['pool'] == 'pool-e3':
                    m['capability_tier'] = 'tier_e1'
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            real_select = dispatch_command.select_seats
            seen_floors = []

            def spy_select(*a, **kw):
                seen_floors.append((kw.get('min_exec_rank'), kw.get('eligible_exec_roles')))
                return real_select(*a, **kw)

            def handler(runnable, prompt, exec_root, **kwargs):
                self.assertEqual(runnable['pool'], 'pool-e2')
                record_evidence(
                    root, pool='pool-e3', model='model-e3',
                    evidence_tier='verified_isolated_write',
                    now_ts=12000, ttl_seconds=3600,
                )
                return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')

            code, receipt, run_mock = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                 '--quota-evidence', quota, '--probe-budget', '0'],
                run_effect=_bound_launch_runner(root, handler),
                select_effect=spy_select,
            )
            self.assertEqual(code, 1, receipt)
            self.assertEqual(receipt['status'], 'hold')
            self.assertEqual(run_mock.call_count, 1)
            self.assertGreaterEqual(len(seen_floors), 2)
            self.assertEqual(seen_floors[-1], (3, ('EXEC-E1',)))

    def test_cf_dispatch_r1_b03_subdir_git_and_nongit_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            _init_git_repo(repo)
            sub = repo / 'synodx'
            sub.mkdir()
            (sub / 'inside.py').write_text('x = 1\n', encoding='utf-8')
            _git(repo, 'add', 'synodx/inside.py')
            _git(repo, 'commit', '-m', 'init sub')

            quota, models = _setup_cascade_project(repo)
            pkgs = [_strict_package('WP-SUB', trait='domain_module',
                                    write_set=['synodx/inside.py'])]
            _write_trellis_task(repo, 'sub-task', pkgs, _task_with_write_set('synodx/inside.py'))

            def handler(runnable, prompt, exec_root, **kwargs):
                (repo / 'outside.py').write_text('polluted = True\n', encoding='utf-8')
                return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')

            code, receipt, run_mock = _run_dispatch(
                repo, models,
                ['--trellis-task', 'sub-task', '--wp-id', 'WP-SUB',
                 '--quota-evidence', quota, '--work-workspace', str(sub)],
                run_effect=_bound_launch_runner(repo, handler),
            )
            self.assertEqual(code, 1, receipt)
            self.assertEqual(receipt['status'], 'hold')
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(receipt['hold']['code'], 'escalation_writeset_polluted')

            nongit = Path(tmp) / 'nongit'
            nongit.mkdir()
            self.assertIsNone(dispatch_command._resolve_git_toplevel(nongit))
            ng_state = dispatch_command._capture_escalation_workspace_state(nongit)
            self.assertFalse(ng_state['ok'])
            hold_ng, _ = dispatch_command._check_escalation_workspace(
                nongit, ng_state, ng_state, ['inside.py'],
            )
            self.assertEqual(hold_ng['code'], 'escalation_snapshot_unverifiable')
            state_ng = {
                'exec_root': nongit, 'root': nongit,
                'baseline_workspace_state': None, 'resolved_ws': ['inside.py'],
                'handoff_summaries': [],
            }
            baseline_ng = dispatch_command._maybe_capture_baseline_state(
                state_ng, {}, total_steps=3,
            )
            self.assertIsNone(baseline_ng)
            self.assertIsNone(state_ng.get('escalation_git_root'))
            self.assertIsNone(state_ng.get('baseline_workspace_state'))
            hold_handoff = dispatch_command._prepare_escalation_handoff(
                {'execution': {'ok': False}},
                state_ng, {}, {}, 1,
                {'role': 'EXEC-E3', 'pool': 'pool-e3', 'model': 'model-e3'}, 2,
            )
            self.assertEqual(hold_handoff['code'], 'escalation_snapshot_unverifiable')

    def test_cf_dispatch_r1_b04_telemetry_records_completion_time_not_start_time(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            quota, models = _setup_cascade_project(root, include_e1=False)
            from synodx.policy.config.owner_elevation_guard import issue_owner_mode_authorization
            cfg_p = root / '.git' / 'synodx' / 'project-config.json'
            cfg_d = json.loads(cfg_p.read_text(encoding='utf-8'))
            cfg_d['mode_authorization'] = issue_owner_mode_authorization(
                root, project_id=str(cfg_d.get('project_id') or 'proj-cf'),
                actor_id='test-owner', now_ts=1000)
            cfg_p.write_text(json.dumps(cfg_d), encoding='utf-8')
            for pool, model in (('pool-e3', 'model-e3'), ('pool-e2', 'model-e2')):
                record_evidence(
                    root, pool=pool, model=model,
                    evidence_tier='verified_isolated_write',
                    now_ts=990, ttl_seconds=3600,
                )
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            clock = [1000.0]

            def handler(runnable, prompt, exec_root, **kwargs):
                clock[0] = 1700.0
                return _outcome(ok=False, error_code='task_failed', exit_code=1, reply_text='')

            parser = argparse.ArgumentParser()
            dispatch_command.register_dispatch_subcommand(
                parser.add_subparsers(dest='command', required=True)
            )
            args = parser.parse_args([
                'dispatch', '--task-file', str(root / 'task.md'),
                '--project-root', str(root), '--audit-roles', '',
                '--trellis-task', 'dom-task', '--wp-id', 'WP-DOM',
                '--quota-evidence', quota, '--no-auto-escalate',
            ])
            buf = io.StringIO()
            with mock.patch.object(dispatch_command, 'run_control_center_scan',
                                   return_value={'models': models}):
                with mock.patch.object(dispatch_command, 'run_declarative_executor',
                                       side_effect=_bound_launch_runner(root, handler)):
                    with mock.patch.object(dispatch_command.time, 'time',
                                           side_effect=lambda: clock[0]):
                        with contextlib.redirect_stdout(buf):
                            code = dispatch_command.execute_dispatch_subcommand(args)
            self.assertEqual(code, 2)
            recs, _ = load_dispatch_telemetry(root)
            self.assertTrue(recs)
            recorded_ts = recs[-1]['ts']
            self.assertEqual(recorded_ts, 1700)
            pol = normalize_cascade_routing_policy({'circuit_half_open_cooldown_sec': 600})
            samples = [{'passed': False, 'ts': recorded_ts, 'fingerprint': 'fp1'} for _ in range(5)]
            circuit = evaluate_free_trial_circuit(
                samples, policy=pol, now_ts=1701, current_fingerprint='fp1',
            )
            self.assertEqual(circuit['state'], 'open')

    def test_cf_wp3_b02_resolve_telemetry_project_id_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_str = {
                'effective': {'project_id': 'proj-str'},
                'provenance': {'project_id': 'project'},
            }
            self.assertEqual(resolve_telemetry_project_id(root, config_view=cfg_str), 'proj-str')
            cfg_glob = {
                'effective': {'project_id': 'proj-glob'},
                'provenance': {'project_id': 'global'},
            }
            self.assertEqual(resolve_telemetry_project_id(root, config_view=cfg_glob), 'proj-glob')
            cfg_dict = {
                'effective': {'project_id': 'proj-dict'},
                'provenance': {'project_id': {'layer': 'project'}},
            }
            self.assertEqual(resolve_telemetry_project_id(root, config_view=cfg_dict), 'proj-dict')

            _init_git_repo(root)
            quota, models = _setup_cascade_project(root, project_id='proj-wp3-ssot')
            pkgs = [_strict_package('WP-DOM', trait='domain_module', write_set=['inside.py'])]
            _write_trellis_task(root, 'dom-task', pkgs, _task_with_write_set('inside.py'))
            code, receipt, _ = _run_dispatch(
                root, models,
                ['--trellis-task', 'dom-task', '--wp-id', 'WP-DOM', '--quota-evidence', quota],
                run_effect=_bound_launch_runner(root, lambda r, p, er, **k: _outcome()),
            )
            self.assertEqual(code, 0, receipt)
            expected_pid = resolve_telemetry_project_id(root, config_view=load_effective_config(root))
            self.assertEqual(expected_pid, 'proj-wp3-ssot')
            recs, _ = load_dispatch_telemetry(root)
            self.assertTrue(recs)
            self.assertEqual(recs[-1]['project_id'], expected_pid)

    def test_cf_int_r1_b02_linked_worktree_wave_project_id_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            main_repo = Path(tmp) / 'main'
            main_repo.mkdir()
            _init_git_repo(main_repo)
            _quota, models = _setup_cascade_project(main_repo, project_id=None)
            wt_repo = Path(tmp) / 'wt1'
            _git(main_repo, 'worktree', 'add', '-b', 'wt-branch', str(wt_repo))
            try:
                cfg_src = main_repo / '.git' / 'synodx' / 'project-config.json'
                cfg_obj = json.loads(cfg_src.read_text(encoding='utf-8'))
                cfg_obj.pop('project_id', None)
                from tests._owner_auth_helper import test_mode_auth
                cfg_obj['mode'] = 'active'
                cfg_obj['mode_authorization'] = test_mode_auth(wt_repo, wt_repo.name)
                cfg_src.write_text(json.dumps(cfg_obj), encoding='utf-8')
                args = argparse.Namespace(
                    project_root=str(wt_repo), policy=None, executors=None,
                    quota_evidence=None, prior_pool_usage=None, audit_roles=None,
                    probe_budget='0', now_ts=_NOW, author_family=(),
                    evidence_ttl_seconds=None,
                )
                view = dispatch_command._config_view_for_args(wt_repo, args)
                expected_pid = resolve_telemetry_project_id(wt_repo, config_view=view)
                self.assertEqual(expected_pid, main_repo.name)
                self.assertNotEqual(expected_pid, wt_repo.name)
                seen = []
                real_select = dispatch_seats.select_seats

                def spy_select(*a, **kw):
                    seen.append(kw.get('project_id'))
                    return real_select(*a, **kw)

                with mock.patch.object(dispatch_command, 'run_control_center_scan',
                                       return_value={'models': models}):
                    with mock.patch.object(dispatch_seats, 'select_seats',
                                           side_effect=spy_select):
                        _cands, policy = dispatch_wave.prepare_dispatch_wave(args)
                self.assertEqual(seen, [expected_pid])
                self.assertEqual(policy.get('project_id'), expected_pid)
            finally:
                _git(main_repo, 'worktree', 'remove', '--force', str(wt_repo))


class BytecodeEscalationWritesetAndVerifyEnvTests(unittest.TestCase):
    """锁定 WP1 的 __pycache__ 字节码白名单与 verify 子进程 bytecode 环境修复。"""

    def _writeset_case(self, paths, *, gitignore=None, stage=False, overflow=False):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            if gitignore is not None:
                (repo / '.gitignore').write_text(gitignore, encoding='utf-8')
                _git(repo, 'add', '.gitignore')
                _git(repo, 'commit', '-m', 'ignore')
            cap = (mock.patch(
                'synodx.orchestration.dispatch.dispatch_executor_profile._IGNORED_SNAPSHOT_CAP', 3)
                if overflow else contextlib.nullcontext())
            with cap:
                base = dispatch_command._capture_escalation_workspace_state(repo)
                self.assertTrue(base['ok'])
                for rel in paths:
                    path = repo / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('bytecode\n', encoding='utf-8')
                    if stage:
                        _git(repo, 'add', '-f', rel)
                after = dispatch_command._capture_escalation_workspace_state(repo)
                self.assertTrue(after['ok'])
                if overflow:
                    self.assertTrue(after['has_ignored_overflow'])
            return dispatch_command._check_escalation_workspace(
                repo, base, after, ['inside.py'])

    def test_bytecode_escalation_writeset_matrix(self):
        rows = (
            ('gitignored __pycache__/x.pyc allowed',
             ['__pycache__/x.pyc'], {'gitignore': '__pycache__/\n'}, None),
            ('gitignored pkg/__pycache__/x.pyo allowed',
             ['pkg/__pycache__/x.pyo'], {'gitignore': '__pycache__/\n'}, None),
            ('gitignored other/x.pyc blocked',
             ['other/x.pyc'], {'gitignore': '*.pyc\n'},
             'escalation_writeset_polluted'),
            ('gitignored __pycache__/evil.py blocked',
             ['__pycache__/evil.py'],
             {'gitignore': '__pycache__/\n'}, 'escalation_writeset_polluted'),
            ('gitignored __pycache__/x.log blocked',
             ['__pycache__/x.log'],
             {'gitignore': '__pycache__/\n'}, 'escalation_writeset_polluted'),
            ('unignored untracked __pycache__/x.pyc blocked',
             ['__pycache__/x.pyc'], {}, 'escalation_writeset_polluted'),
            ('staged __pycache__/x.pyc blocked',
             ['__pycache__/x.pyc'], {'stage': True},
             'escalation_writeset_polluted'),
            ('has_ignored_overflow blocked',
             [f'ign_dir/f{i}.log' for i in range(5)],
             {'gitignore': 'ign_dir/\n', 'overflow': True},
             'escalation_snapshot_unverifiable'),
        )
        for label, paths, kwargs, expected_code in rows:
            with self.subTest(case=label):
                hold, _changed = self._writeset_case(paths, **kwargs)
                if expected_code is None:
                    self.assertIsNone(hold)
                else:
                    self.assertEqual(hold['code'], expected_code)

    def _call_explicit_verify(self, *, env):
        proc = mock.Mock()
        proc.communicate.return_value = ('ok', '')
        proc.returncode = 0
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(dispatch_command.subprocess, 'Popen',
                                   return_value=proc) as popen:
                code, *_ = dispatch_command._run_explicit_verify(
                    'python -B -X utf8 -m unittest tests.demo', Path('.'))
        self.assertEqual(code, 0)
        return popen.call_args.kwargs['env']

    def test_run_explicit_verify_injects_bytecode_flag_when_absent(self):
        env = self._call_explicit_verify(env={})
        self.assertEqual(env['PYTHONDONTWRITEBYTECODE'], '1')

    def test_run_explicit_verify_preserves_explicit_bytecode_zero(self):
        env = self._call_explicit_verify(env={'PYTHONDONTWRITEBYTECODE': '0'})
        self.assertEqual(env['PYTHONDONTWRITEBYTECODE'], '0')


if __name__ == '__main__':
    unittest.main()
