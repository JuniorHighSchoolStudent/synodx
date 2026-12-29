"""Regression tests for billing arrears exit and post-recharge rediscovery."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from synodx.interfaces.cli import audit_wave_failover as awf
from synodx.interfaces.cli import dispatch_cmd_advisory_bridge as dab
from synodx.interfaces.cli import dispatch_cmd_receipt_quota as drq
from synodx.orchestration.dispatch import dispatch_seats as seats
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    compute_executor_fingerprint,
)
from synodx.orchestration.mobile.mobile_executor_selection import select_turn_executor
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.orchestration.projects.project_capability_matrix import (
    sync_project_capability_matrix,
)
from synodx.runtime.evidence.capability_evidence_ledger import (
    detect_quota_or_billing_fault,
    invalidate_from_outcome,
    is_hard_global_fault_reason,
    is_quota_or_billing_fault_reason,
    mark_stale,
    read_valid_evidence,
    record_evidence,
)
from synodx.runtime.evidence.capability_evidence_policy import (
    CapabilityEvidencePolicyError,
    DEFAULT_DISPATCH_FAILURE_INVALIDATION,
    DEFAULT_QUOTA_HALF_OPEN_COOLDOWN_SEC,
    quota_half_open_cooldown_sec,
    resolve_evidence_policy,
)
from synodx.storage.ledgers.store_project_capability_matrix import (
    load_project_capability_matrix,
    load_project_known_quota,
    mark_project_model_quota,
    record_project_pool_dispatch,
)

_WRITE = 'verified_isolated_write'
_READ = 'verified_readonly_invocation'


def _model_row(pool: str, model: str, family: str, tier: str = 'tier_e2') -> dict:
    return {
        'pool': pool,
        'model_id': model,
        'runtime': pool,
        'origin_family': family,
        'capability_tier': tier,
        'available': True,
        'model_source': 'official',
    }


def _executor_row(pool: str, model: str, *, suffix: str = 'v1') -> dict:
    return {
        'pool': pool,
        'model_id': model,
        'modes': ['work'],
        'approval_mode': 'auto_approve',
        'argv_template': [sys.executable, '-c', f'print("{suffix}")'],
        'stdin_mode': 'prompt',
    }


def _expected_fp(executors: list[dict], pool: str, model: str) -> str:
    for entry in executors:
        if entry['pool'] == pool and entry['model_id'] == model:
            return compute_executor_fingerprint(entry, mode='work')
    raise AssertionError(f'missing executor for {pool}:{model}')


class BillingArrearsExitAndRediscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_billing_signals_classified_and_transient_429_or_benign_402_exempt(self) -> None:
        billing_tokens = (
            '402',
            'HTTP/1.1 402 Payment Required',
            'status: 402',
            'payment_required',
            'Your credit balance is too low to access the API',
            'insufficient_credits',
            'insufficient_balance',
            'out of credits',
            'billing_hard_limit_reached',
            'account_in_arrears',
            'billing_past_due',
            'insufficient_quota',
            'quota_exceeded',
        )
        for token in billing_tokens:
            with self.subTest(billing=token):
                self.assertTrue(is_hard_global_fault_reason(token))
                self.assertTrue(is_quota_or_billing_fault_reason(token))
                self.assertTrue(is_quota_or_billing_fault_reason(f'failure:{token}'))
                self.assertFalse(
                    is_hard_global_fault_reason(token, ignore_quota=True),
                    token,
                )

        non_billing = (
            'auth_failed',
            '401',
            '403',
            'model_not_found',
            'exit_3',
            'processed 402 items cleanly',
            'invoice past_due in domain test',
        )
        for token in non_billing:
            with self.subTest(non_billing=token):
                self.assertFalse(is_quota_or_billing_fault_reason(token))

        # Retryable 429 capacity exhaustion must never be misclassified as hard arrears.
        transient_429 = {
            'ok': False,
            'exit_code': 1,
            'error_code': 'capacity_exhausted',
            'fault_kind': 'capacity_exhausted',
            'retryable': True,
            'stderr': 'HTTP/1.1 429 Too Many Requests: quota exceeded per minute',
        }
        self.assertIsNone(detect_quota_or_billing_fault(transient_429))

    def test_runtime_402_arrears_invalidates_both_tiers_and_seals_project_matrix(self) -> None:
        for tier in (_WRITE, _READ):
            record_evidence(
                self.root, pool='pool-a', model='m-1', evidence_tier=tier,
                now_ts=1000, ttl_seconds=3600, sync_global=False,
            )
        # Seed project matrix as real dispatch / Hub turns do before launching subprocesses.
        record_project_pool_dispatch(
            self.root, exec_pools=['pool-a'], role='EXEC-E2', model='m-1', now_ts=1010,
        )
        exec_spec = {
            'pool': 'pool-a',
            'model_id': 'm-1',
            'modes': ['work'],
            'mode': 'work',
            'approval_mode': 'auto_approve',
            'argv_template': [
                sys.executable,
                '-c',
                'import sys; sys.stderr.write("HTTP/1.1 402 Payment Required: credit balance is too low\\n"); sys.exit(1)',
            ],
            'stdin_mode': 'prompt',
        }
        policy = {'failure_invalidation': dict(DEFAULT_DISPATCH_FAILURE_INVALIDATION)}
        outcome = run_declarative_executor(
            exec_spec, 'run task', self.root,
            evidence_policy=policy, evidence_now_ts=1050, invalidation_tier=_WRITE,
        )
        self.assertFalse(outcome['ok'])
        self.assertIn('evidence_invalidation', outcome)
        self.assertTrue(
            is_quota_or_billing_fault_reason(outcome['evidence_invalidation']['reason']),
        )
        # Both read and write evidence tiers are immediately invalidated.
        self.assertEqual(
            read_valid_evidence(self.root, now_ts=1051, include_global=False),
            {},
        )
        # Project capability matrix is atomically sealed with quota_exhausted=True.
        known = load_project_known_quota(self.root)
        self.assertIs(known[('pool-a', 'm-1')]['quota_exhausted'], True)
        doc = load_project_capability_matrix(self.root)
        self.assertIs(doc['models']['pool-a:m-1']['quota_exhausted'], True)
        self.assertEqual(doc['models']['pool-a:m-1']['block_reason'], 'quota_exhausted')

        # Mobile / Hub turn selector also immediately skips the bankrupt pool and picks funded pool-b.
        executors = [
            exec_spec,
            {
                'pool': 'pool-b',
                'model_id': 'm-2',
                'modes': ['work'],
                'approval_mode': 'auto_approve',
                'argv_template': [sys.executable, '-c', 'print("ok")'],
                'stdin_mode': 'prompt',
            },
        ]
        chosen = select_turn_executor(
            self.root, mode='work', executors=executors, effective_config={},
        )
        self.assertEqual((chosen['pool'], chosen['resolved_model']), ('pool-b', 'm-2'))

    def test_audit_failover_allows_confirmed_stop_billing_arrears_exit_1(self) -> None:
        receipt = {
            'status': 'failed',
            'evidence_invalidation': {
                'invalidated': True,
                'reason': 'failure:credit balance is too low',
            },
        }
        outcome_map = {
            'ok': False,
            'cancelled': False,
            'qualified_stop_proven': True,
            'error_code': 'exit_1',
            'stderr': 'Error: Your credit balance is too low',
        }
        self.assertTrue(dab._audit_can_failover(
            receipt, 2, outcome_map, 'auto', {'audit_auto_failover_enabled': True},
        ))
        wave_outcome = {
            'status': 'failed',
            'payload': {
                'status': 'failed',
                'evidence_invalidation': {'reason': 'failure:402'},
                'execution': {'qualified_stop_proven': True, 'error_code': 'exit_1'},
            },
        }
        self.assertTrue(awf._is_transient_failover_outcome(wave_outcome))

    def test_quota_half_open_cooldown_policy_validation(self) -> None:
        empty = resolve_evidence_policy({})
        self.assertIsNone(empty['quota_half_open_cooldown_sec'])
        self.assertEqual(
            quota_half_open_cooldown_sec(empty),
            DEFAULT_QUOTA_HALF_OPEN_COOLDOWN_SEC,
        )
        cfg = resolve_evidence_policy({
            'capability_evidence_policy': {'quota_half_open_cooldown_sec': 900},
        })
        self.assertEqual(cfg['quota_half_open_cooldown_sec'], 900)
        self.assertEqual(quota_half_open_cooldown_sec(cfg), 900)
        for bad in (0, -60, True, False, '3600', 2.5):
            with self.subTest(bad=bad):
                with self.assertRaises(CapabilityEvidencePolicyError):
                    resolve_evidence_policy({
                        'capability_evidence_policy': {
                            'quota_half_open_cooldown_sec': bad,
                        },
                    })

    def test_post_recharge_unchanged_fingerprint_half_open_and_refresh_stale_unblock_matrix(self) -> None:
        models = [
            _model_row('pool-a', 'm-free', 'fam-a'),
            _model_row('pool-b', 'm-paid', 'fam-b'),
        ]
        executors = [
            _executor_row('pool-a', 'm-free', suffix='free-v1'),
            _executor_row('pool-b', 'm-paid', suffix='paid-v1'),
        ]
        fp_a = _expected_fp(executors, 'pool-a', 'm-free')
        fp_b = _expected_fp(executors, 'pool-b', 'm-paid')
        record_evidence(
            self.root, pool='pool-a', model='m-free', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=7200, executor_fingerprint=fp_a, sync_global=False,
        )
        record_evidence(
            self.root, pool='pool-b', model='m-paid', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=7200, executor_fingerprint=fp_b, sync_global=False,
        )
        # Pool-a hits HTTP 402 billing arrears at t=1000: both ledger and matrix mark it exhausted.
        mark_stale(
            self.root, pool='pool-a', model='m-free',
            reason='failure:402', now_ts=1000, sync_global=False,
        )
        mark_project_model_quota(
            self.root, 'pool-a', 'm-free', quota_exhausted=True,
            source='runtime_failure', now_ts=1000,
        )
        mark_project_model_quota(
            self.root, 'pool-b', 'm-paid', quota_exhausted=False,
            source='verified_evidence', now_ts=900,
        )

        probed_calls: list[dict] = []

        def prober(items, **_kw):
            probed_calls.extend(items)
            for item in items:
                fp = _expected_fp(executors, item['pool'], item['model'])
                record_evidence(
                    self.root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                    ttl_seconds=7200, executor_fingerprint=fp, sync_global=False,
                )
            return [{
                'pool': i['pool'], 'model': i['model'],
                'evidence_tier': i['evidence_tier'], 'ok': True,
                'failure_reason': None,
            } for i in items]

        policy = {'cost_balance_mode': 'free_first_weighted'}
        multipliers = {'pool-a:m-free': 0.0, 'pool-b:m-paid': 0.5}

        # 1) At t=2500 (1500s < 3600s default quota cooldown) with unchanged fingerprint:
        #    0 probes are issued; traffic cleanly uses funded pool-b.
        quota_t2500, _ = drq._resolve_quota(SimpleNamespace(quota_evidence=None), self.root)
        res_early = seats.select_seats(
            self.root, models=models, selection_policy=policy, executors=executors,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=2500,
            quota_evidence=quota_t2500, model_credit_multipliers=multipliers,
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False,
        )
        self.assertTrue(res_early['ok'])
        self.assertEqual(probed_calls, [])
        self.assertEqual(res_early['exec_seats'][0]['pool'], 'pool-b')
        self.assertIs(load_project_known_quota(self.root)[('pool-a', 'm-free')]['quota_exhausted'], True)

        # 2) User tops up in browser (local fingerprint fp_a unchanged!).
        #    At t=4600 (3600s >= 3600s cooldown), single-flight half-open probe automatically
        #    rediscovers pool-a, clears matrix quota_exhausted=False, and routes back to pool-a!
        quota_t4600, _ = drq._resolve_quota(SimpleNamespace(quota_evidence=None), self.root)
        res_recovered = seats.select_seats(
            self.root, models=models, selection_policy=policy, executors=executors,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=4600,
            quota_evidence=quota_t4600, model_credit_multipliers=multipliers,
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False,
        )
        self.assertTrue(res_recovered['ok'])
        self.assertEqual(len(probed_calls), 1)
        self.assertEqual(probed_calls[0]['pool'], 'pool-a')
        self.assertEqual(res_recovered['probe_budget']['half_open_used'], 1)
        self.assertEqual(res_recovered['exec_seats'][0]['pool'], 'pool-a')
        self.assertIs(load_project_known_quota(self.root)[('pool-a', 'm-free')]['quota_exhausted'], False)

    def test_all_pools_bankrupt_recovers_on_refresh_stale_and_auth_fault_stays_locked(self) -> None:
        models = [_model_row('pool-a', 'm-1', 'fam-a')]
        executors = [_executor_row('pool-a', 'm-1', suffix='v1')]
        fp = _expected_fp(executors, 'pool-a', 'm-1')
        multipliers = {'pool-a:m-1': 0.5}

        # Permanent auth fault (401) must NOT unlock even after 5000s (>= 3600s) when fp unchanged.
        record_evidence(
            self.root, pool='pool-a', model='m-1', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=7200, executor_fingerprint=fp, sync_global=False,
        )
        mark_stale(
            self.root, pool='pool-a', model='m-1',
            reason='failure:401', now_ts=1000, sync_global=False,
        )
        probed: list[dict] = []

        def prober(items, **_kw):
            probed.extend(items)
            for item in items:
                record_evidence(
                    self.root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                    ttl_seconds=7200, executor_fingerprint=fp, sync_global=False,
                )
            return [{'pool': i['pool'], 'model': i['model'],
                     'evidence_tier': i['evidence_tier'], 'ok': True,
                     'failure_reason': None} for i in items]

        res_auth = seats.select_seats(
            self.root, models=models, selection_policy={}, executors=executors,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=6000,
            quota_evidence={('pool-a', 'm-1'): {'quota_exhausted': False, 'credit_multiplier': 0.5}},
            model_credit_multipliers=multipliers, prober=prober,
            pool_coverage_probe=True, probe_budget=4, eager_background_probe=False,
        )
        self.assertFalse(res_auth['ok'])
        self.assertEqual(probed, [])

        # Now test sole pool in billing arrears + matrix quota_exhausted=True:
        # explicit --refresh-stale immediately probes and clears matrix quota even before 3600s!
        mark_stale(
            self.root, pool='pool-a', model='m-1',
            reason='failure:insufficient_credits', now_ts=6100, sync_global=False,
        )
        mark_project_model_quota(
            self.root, 'pool-a', 'm-1', quota_exhausted=True,
            source='runtime_failure', now_ts=6100,
        )
        quota_early, _ = drq._resolve_quota(SimpleNamespace(quota_evidence=None), self.root)
        res_hold = seats.select_seats(
            self.root, models=models, selection_policy={}, executors=executors,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=6200,
            quota_evidence=quota_early, model_credit_multipliers=multipliers,
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False, refresh_stale=False,
        )
        self.assertFalse(res_hold['ok'])
        self.assertEqual(probed, [])

        res_refresh = seats.select_seats(
            self.root, models=models, selection_policy={}, executors=executors,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=6200,
            quota_evidence=quota_early, model_credit_multipliers=multipliers,
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=True, refresh_stale=True,
        )
        self.assertTrue(res_refresh['ok'], res_refresh.get('hold'))
        self.assertEqual(len(probed), 1)
        self.assertIs(load_project_known_quota(self.root)[('pool-a', 'm-1')]['quota_exhausted'], False)

    def test_dashboard_scanned_probes_fresh_timestamp_clears_matrix_quota_while_stale_keeps_it(self) -> None:
        exec_path = self.root / '.synodx' / 'turn-executors.json'
        exec_path.parent.mkdir(parents=True, exist_ok=True)
        import json
        exec_path.write_text(
            json.dumps([_executor_row('pool-a', 'm-1')]), encoding='utf-8',
        )
        mark_project_model_quota(
            self.root, 'pool-a', 'm-1', quota_exhausted=True,
            source='runtime_failure', now_ts=2000,
        )
        scanned_models = [{
            'pool': 'pool-a', 'model_id': 'm-1', 'origin_family': 'fam-a',
            'capability_tier': 'tier_e2', 'available': True, 'source': 'live_probe',
        }]
        # Stale probe timestamp (1500 <= 2000) must NOT clear quota_exhausted.
        stale_iso = datetime.fromtimestamp(1500, tz=timezone.utc).isoformat()
        doc_stale = sync_project_capability_matrix(
            self.root, effective_config={}, allow_live_probe=False,
            use_global_fallbacks=False, now_ts=2100,
            scanned_models=scanned_models,
            scanned_probes={'pool-a': {'status': 'ok', 'probed_at': stale_iso}},
        )
        self.assertIs(doc_stale['models']['pool-a:m-1']['quota_exhausted'], True)

        # Fresh scan probe timestamp (2500 > 2000) clears quota_exhausted=False.
        fresh_iso = datetime.fromtimestamp(2500, tz=timezone.utc).isoformat()
        doc_fresh = sync_project_capability_matrix(
            self.root, effective_config={}, allow_live_probe=False,
            use_global_fallbacks=False, now_ts=2500,
            scanned_models=scanned_models,
            scanned_probes={'pool-a': {'status': 'ok', 'probed_at': fresh_iso}},
        )
        self.assertIs(doc_fresh['models']['pool-a:m-1']['quota_exhausted'], False)
        self.assertIs(doc_fresh['models']['pool-a:m-1']['dispatchable'], True)

    def test_caller_explicit_quota_exhausted_never_probed_or_bypassed(self) -> None:
        models = [
            _model_row('pool-a', 'm-free', 'fam-a'),
            _model_row('pool-b', 'm-paid', 'fam-b'),
        ]
        executors = [
            _executor_row('pool-a', 'm-free', suffix='free-v1'),
            _executor_row('pool-b', 'm-paid', suffix='paid-v1'),
        ]
        fp_a = _expected_fp(executors, 'pool-a', 'm-free')
        fp_b = _expected_fp(executors, 'pool-b', 'm-paid')
        record_evidence(
            self.root, pool='pool-a', model='m-free', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=7200, executor_fingerprint=fp_a, sync_global=False,
        )
        mark_stale(
            self.root, pool='pool-a', model='m-free',
            reason='failure:402', now_ts=1000, sync_global=False,
        )
        record_evidence(
            self.root, pool='pool-b', model='m-paid', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=7200, executor_fingerprint=fp_b, sync_global=False,
        )
        explicit_quota = {
            ('pool-a', 'm-free'): {'quota_exhausted': True, 'credit_multiplier': 0.0},
            ('pool-b', 'm-paid'): {'quota_exhausted': False, 'credit_multiplier': 0.5},
        }
        probed: list[dict] = []

        def prober(items, **_kw):
            probed.extend(items)
            return [{'pool': i['pool'], 'model': i['model'],
                     'evidence_tier': i['evidence_tier'], 'ok': True,
                     'failure_reason': None} for i in items]

        # Half-open after >=3600s must NOT probe caller-forced quota_exhausted=True.
        res_ho = seats.select_seats(
            self.root, models=models,
            selection_policy={'cost_balance_mode': 'free_first_weighted'},
            executors=executors, exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=5000, quota_evidence=explicit_quota, prober=prober,
            pool_coverage_probe=True, probe_budget=4, eager_background_probe=False,
        )
        self.assertTrue(res_ho['ok'])
        self.assertEqual(probed, [])
        self.assertEqual(res_ho['exec_seats'][0]['pool'], 'pool-b')

        # Even as sole candidate under refresh_stale=True, caller-forced quota_exhausted=True
        # emits 0 probes (A2) and holds.
        res_sole = seats.select_seats(
            self.root, models=[models[0]], selection_policy={},
            executors=[executors[0]], exec_roles=('EXEC-E2',), audit_roles=(),
            now_ts=5000,
            quota_evidence={('pool-a', 'm-free'): {'quota_exhausted': True, 'credit_multiplier': 0.0}},
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=True, refresh_stale=True,
        )
        self.assertFalse(res_sole['ok'])
        self.assertEqual(probed, [])

    def test_p1_quota_recovery_enforces_single_flight_half_open_cap(self) -> None:
        models = [
            _model_row('pool-a', 'm-1', 'fam-a', 'tier_e1'),
            _model_row('pool-b', 'm-2', 'fam-b', 'tier_e2'),
        ]
        executors = [
            _executor_row('pool-a', 'm-1', suffix='v1'),
            _executor_row('pool-b', 'm-2', suffix='v2'),
        ]
        for p, m in (('pool-a', 'm-1'), ('pool-b', 'm-2')):
            fp = _expected_fp(executors, p, m)
            record_evidence(
                self.root, pool=p, model=m, evidence_tier=_WRITE,
                now_ts=900, ttl_seconds=7200, executor_fingerprint=fp, sync_global=False,
            )
            mark_stale(
                self.root, pool=p, model=m, reason='failure:402',
                now_ts=1000, sync_global=False,
            )
            mark_project_model_quota(
                self.root, p, m, quota_exhausted=True,
                source='runtime_failure', now_ts=1000,
            )
        probed: list[dict] = []

        def prober(items, **_kw):
            probed.extend(items)
            for item in items:
                fp = _expected_fp(executors, item['pool'], item['model'])
                record_evidence(
                    self.root, pool=item['pool'], model=item['model'],
                    evidence_tier=item['evidence_tier'], now_ts=item['now_ts'],
                    ttl_seconds=7200, executor_fingerprint=fp, sync_global=False,
                )
            return [{'pool': i['pool'], 'model': i['model'],
                     'evidence_tier': i['evidence_tier'], 'ok': True,
                     'failure_reason': None} for i in items]

        # Requesting 2 exec roles when one pool has 402 and another has empty_reply (or both 402):
        # P1 must enforce unified single-flight half_open_used <= 1 (A1 & R6-A2) regardless of order.
        mark_stale(
            self.root, pool='pool-b', model='m-2', reason='failure:empty_reply',
            now_ts=1000, sync_global=False,
        )
        mark_project_model_quota(
            self.root, 'pool-b', 'm-2', quota_exhausted=False,
            source='live_probe', now_ts=1001,
        )
        quota, _ = drq._resolve_quota(SimpleNamespace(quota_evidence=None), self.root)
        res = seats.select_seats(
            self.root, models=models, selection_policy={}, executors=executors,
            exec_roles=('EXEC-E1', 'EXEC-E2'), audit_roles=(), now_ts=5000,
            quota_evidence=quota,
            model_credit_multipliers={'pool-a:m-1': 0.1, 'pool-b:m-2': 0.5},
            prober=prober, pool_coverage_probe=True, probe_budget=4,
            eager_background_probe=False,
        )
        self.assertLessEqual(len(probed), 1)
        self.assertLessEqual(res['probe_budget']['half_open_used'], 1)

    def test_isolated_readonly_repo_probe_402_seals_real_project_matrix_quota(self) -> None:
        from synodx.orchestration.dispatch import probe_readonly_repo as prr
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy,
            with_dispatch_evidence_defaults,
        )

        # Ensure project capability matrix exists on real project root.
        mark_project_model_quota(
            self.root, 'pool-ro', 'm-ro', quota_exhausted=False,
            source='live_probe', now_ts=900,
        )
        ask_view = {
            'pool': 'pool-ro', 'model_id': 'm-ro', 'modes': ['ask'],
            'declared_readonly': True, 'argv_template': ['echo'],
            'stdin_mode': 'none',
            'capability_boundary': {'tool_access': 'readonly_repo'},
        }
        record_evidence(
            self.root, pool='pool-ro', model='m-ro',
            evidence_tier='verified_readonly_invocation',
            now_ts=900, ttl_seconds=7200, sync_global=False,
        )
        policy, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))

        def fake_run(_view, _prompt, _ws_dir, _policy, **_kw):
            return {
                'ok': False, 'exit_code': 1, 'error_code': 'exit_1',
                'stderr': 'HTTP 402 Payment Required: credit balance is too low',
                'reply_text': '',
            }

        res, _outcome = prr._readonly_repo_probe_impl(
            ask_view, {'pool': 'pool-ro', 'model': 'm-ro', 'now_ts': 1500},
            self.root, policy, now_ts=1500, run_fn=fake_run,
            semantic_failure_fn=lambda *_a: None,
            capture_snapshot_fn=lambda _r: {'ok': True, 'is_git': True, 'entries': {}},
        )
        self.assertFalse(res['ok'])
        quota = load_project_known_quota(self.root)
        self.assertIs(quota[('pool-ro', 'm-ro')]['quota_exhausted'], True)
        doc = load_project_capability_matrix(self.root)
        self.assertIs(doc['models']['pool-ro:m-ro']['quota_exhausted'], True)
        self.assertEqual(doc['models']['pool-ro:m-ro']['block_reason'], 'quota_exhausted')
        self.assertEqual(
            read_valid_evidence(self.root, now_ts=1501, include_global=False),
            {},
        )

    def test_default_probe_path_mixed_permanent_faults_and_matrix_reread_fail_closed(self) -> None:
        from unittest import mock

        # A1 + R7-B1: "402: Payment Required" & JSON {"status":402} match; git diff & numbered source lines do NOT.
        policy = {'failure_invalidation': DEFAULT_DISPATCH_FAILURE_INVALIDATION}
        for hit_stderr in ('402: Payment Required', '{"status":402,"message":"please top up"}'):
            hit_out = {'ok': False, 'exit_code': 1, 'error_code': 'exit_1', 'stderr': hit_stderr}
            self.assertEqual(detect_quota_or_billing_fault(hit_out), '402', hit_stderr)
            inv_hit = invalidate_from_outcome(
                self.root, pool='pool-c', model='m-c', outcome=hit_out, policy=policy, now_ts=990,
            )
            self.assertEqual(inv_hit['reason'], 'failure:402', hit_stderr)
        for benign_src in (
            '+    "payment_required",',
            '+PAYMENT = "payment_required"',
            'if code == "insufficient_quota":',
            '12: assert status == "HTTP 402"',
        ):
            src_out = {'ok': False, 'exit_code': 1, 'error_code': 'exit_1', 'stderr': benign_src}
            self.assertIsNone(detect_quota_or_billing_fault(src_out), benign_src)
            inv_src = invalidate_from_outcome(
                self.root, pool='pool-c', model='m-c', outcome=src_out, policy=policy, now_ts=995,
                evidence_tier=_WRITE,
            )
            self.assertFalse(is_quota_or_billing_fault_reason(inv_src['reason']), benign_src)

        # 1) Mixed permanent hard faults (exit_3 + 402, model_not_found + payment_required) keep permanent priority.
        mixed_exit3 = {'ok': False, 'exit_code': 3, 'error_code': 'exit_3', 'stderr': 'HTTP 402 Payment Required'}
        self.assertIsNone(detect_quota_or_billing_fault(mixed_exit3))
        inv3 = invalidate_from_outcome(
            self.root, pool='pool-x', model='m-x', outcome=mixed_exit3, policy=policy, now_ts=1000,
        )
        self.assertEqual(inv3['reason'], 'failure:exit_3')
        self.assertFalse(is_quota_or_billing_fault_reason(inv3['reason']))

        mixed_mnf = {'ok': False, 'exit_code': 1, 'error_code': 'model_not_found', 'stderr': 'payment_required'}
        self.assertIsNone(detect_quota_or_billing_fault(mixed_mnf))
        inv_mnf = invalidate_from_outcome(
            self.root, pool='pool-x', model='m-x', outcome=mixed_mnf, policy=policy, now_ts=1005,
        )
        self.assertFalse(is_quota_or_billing_fault_reason(inv_mnf['reason']))

        # 2) Default pool_coverage_probe=False path respects hard-fault cooldown & caller-explicit quota_exhausted=True.
        models = [_model_row('pool-a', 'm-1', 'fam-a')]
        executors = [_executor_row('pool-a', 'm-1', suffix='v1')]
        fp = _expected_fp(executors, 'pool-a', 'm-1')
        record_evidence(
            self.root, pool='pool-a', model='m-1', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=7200, executor_fingerprint=fp, sync_global=False,
        )
        mark_stale(
            self.root, pool='pool-a', model='m-1', reason='failure:402',
            now_ts=1000, sync_global=False,
        )
        probed: list[dict] = []
        res_legacy = seats.select_seats(
            self.root, models=models, selection_policy={}, executors=executors,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=1001,
            quota_evidence={('pool-a', 'm-1'): {'quota_exhausted': False, 'credit_multiplier': 0.5}},
            prober=lambda items, **_kw: probed.extend(items) or [],
            pool_coverage_probe=False,
        )
        self.assertFalse(res_legacy['ok'])
        self.assertEqual(probed, [])

        # 3) Matrix re-read OSError must NOT flip matrix_persisted quota_exhausted True -> False.
        record_evidence(
            self.root, pool='pool-a', model='m-1', evidence_tier=_WRITE,
            now_ts=2000, ttl_seconds=7200, executor_fingerprint=fp, sync_global=False,
        )
        mark_project_model_quota(
            self.root, 'pool-a', 'm-1', quota_exhausted=True, source='runtime_failure', now_ts=2005,
        )
        quota_persisted, _ = drq._resolve_quota(SimpleNamespace(quota_evidence=None), self.root)
        with mock.patch('synodx.orchestration.dispatch.seat_evidence_and_quota.load_project_known_quota',
                        side_effect=OSError('disk_io_error')):
            res_io = seats.select_seats(
                self.root, models=models, selection_policy={}, executors=executors,
                exec_roles=('EXEC-E2',), audit_roles=(), now_ts=2010,
                quota_evidence=quota_persisted,
                model_credit_multipliers={'pool-a:m-1': 0.5},
                prober=lambda items, **_kw: [], pool_coverage_probe=False,
            )
        self.assertFalse(res_io['ok'])

    def test_mobile_task_bridge_invoke_forwards_default_evidence_policy_and_invalidates_both_tiers_on_402(self) -> None:
        from synodx.orchestration.mobile.mobile_task_bridge import MobileTaskBridge

        for tier in (_WRITE, 'verified_readonly_invocation'):
            record_evidence(
                self.root, pool='pool-m', model='m-mob', evidence_tier=tier,
                now_ts=1000, ttl_seconds=7200, sync_global=False,
            )
        mark_project_model_quota(
            self.root, 'pool-m', 'm-mob', quota_exhausted=False, source='live_probe', now_ts=1000,
        )
        exec_spec = {
            'pool': 'pool-m', 'model_id': 'm-mob', 'modes': ['work'],
            'approval_mode': 'auto_approve',
            'argv_template': [
                sys.executable, '-c',
                'import sys; sys.stderr.write("HTTP 402 Payment Required\\n"); raise SystemExit(1)',
            ],
            'stdin_mode': 'none',
        }
        bridge = MobileTaskBridge(self.root, executor_fn=run_declarative_executor)
        outcome = bridge._invoke({'turn_id': 't-402', 'prompt': 'hello'}, exec_spec, 'work', frozen_prompt='hello')
        self.assertFalse(outcome['ok'])
        self.assertEqual(read_valid_evidence(self.root, now_ts=int(datetime.now(timezone.utc).timestamp()) + 1, include_global=False), {})
        self.assertIs(load_project_known_quota(self.root)[('pool-m', 'm-mob')]['quota_exhausted'], True)

        # R8-A2: Invalid quota_half_open_cooldown_sec=0 in project config must fail closed (not invoke executor).
        cfg_dir = self.root / '.git' / 'synodx'
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / 'project-config.json').write_text(
            '{"schema":"project-coop-config/1","project_id":"bad-ev","capability_evidence_policy":{"quota_half_open_cooldown_sec":0}}',
            encoding='utf-8',
        )
        called = []
        bad_bridge = MobileTaskBridge(self.root, executor_fn=lambda *a, **k: called.append(1) or {'ok': True})
        bad_out = bad_bridge._invoke({'turn_id': 't-bad', 'prompt': 'hi'}, exec_spec, 'work', frozen_prompt='hi')
        self.assertFalse(bad_out.get('ok', False))
        self.assertEqual(called, [])

        # R8-A1: Fingerprint mutation before quota cooldown expiry must NOT bypass 402 cooldown on normal select.
        models = [_model_row('pool-q', 'm-q', 'fam-q')]
        exec_v1 = [_executor_row('pool-q', 'm-q', suffix='v1')]
        exec_v2 = [_executor_row('pool-q', 'm-q', suffix='v2')]
        fp1 = _expected_fp(exec_v1, 'pool-q', 'm-q')
        record_evidence(
            self.root, pool='pool-q', model='m-q', evidence_tier=_WRITE,
            now_ts=900, ttl_seconds=7200, executor_fingerprint=fp1, sync_global=False,
        )
        mark_stale(self.root, pool='pool-q', model='m-q', reason='failure:402', now_ts=1000, sync_global=False)
        probed_fp = []
        res_fp = seats.select_seats(
            self.root, models=models, selection_policy={}, executors=exec_v2,
            exec_roles=('EXEC-E2',), audit_roles=(), now_ts=1001,
            quota_evidence={('pool-q', 'm-q'): {'quota_exhausted': False, 'credit_multiplier': 0.5}},
            prober=lambda items, **_k: probed_fp.extend(items) or [],
            pool_coverage_probe=True, probe_budget=4, eager_background_probe=False,
        )
        self.assertFalse(res_fp['ok'])
        self.assertEqual(probed_fp, [])

    def test_exit_zero_semantic_402_seals_matrix_and_grep_source_line_is_exempt(self) -> None:
        from synodx.interfaces.cli.dispatch_cmd_holds import _post_invocation_evidence
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='a' * 64,
            pools={'pool-s': {'pool': 'pool-s', 'enabled': True}}, models={
                'pool-s:m-s': {'pool': 'pool-s', 'model_id': 'm-s', 'quota_exhausted': False},
                'pool-g:m-g': {'pool': 'pool-g', 'model_id': 'm-g', 'quota_exhausted': False},
            }, now_ts=900)
        ro_tier = 'verified_readonly_invocation'
        for pool_id, model_id in (('pool-s', 'm-s'), ('pool-g', 'm-g')):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=pool_id, model=model_id, evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        raw_pol = resolve_evidence_policy({})
        disp_pol, _ = with_dispatch_evidence_defaults(raw_pol)

        # R9-A2: filepath:lineno:source echo must NOT invalidate dual-tier evidence or seal matrix.
        grep_out = {'ok': False, 'exit_code': 1, 'stderr': 'src/billing.py:32:    if code == "insufficient_quota":\n'}
        self.assertIsNone(detect_quota_or_billing_fault(grep_out))
        _invalidate_evidence(disp_pol, {'pool': 'pool-g', 'model_id': 'm-g'}, grep_out, self.root,
                             now_ts=1000, invalidation_tier=_WRITE)
        self.assertIn(('pool-g', 'm-g', ro_tier), read_valid_evidence(self.root, now_ts=1001))
        self.assertIs(load_project_known_quota(self.root)[('pool-g', 'm-g')]['quota_exhausted'], False)

        # R9-A1: exit_code == 0 + HTTP 402 semantic_error invalidates dual-tier AND seals matrix quota_exhausted=True.
        sem_out = {'ok': True, 'exit_code': 0, 'stderr': 'HTTP/1.1 402 Payment Required\n'}
        _, inv = _post_invocation_evidence(
            self.root, pool='pool-s', model='m-s', tier=_WRITE, outcome=sem_out,
            semantic_state='semantic_error', verdict_ok=False, policy=raw_pol,
            dispatch_policy=disp_pol, ttl_seconds=7200, ttl_source='default',
            invoked_at=995, completed_at=1000, executor_fingerprint='fp-s',
        )
        self.assertIsNotNone(inv)
        self.assertEqual(set(read_valid_evidence(self.root, now_ts=1001).keys()), {('pool-g', 'm-g', ro_tier)})
        self.assertIs(load_project_known_quota(self.root)[('pool-s', 'm-s')]['quota_exhausted'], True)

    def test_iso_timestamp_402_stdout_semantic_402_and_probe_one_exit0_402(self) -> None:
        from unittest import mock
        from synodx.orchestration.dispatch import dispatch_probe as dp
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='b' * 64,
            pools={'p1': {'pool': 'p1', 'enabled': True}, 'p2': {'pool': 'p2', 'enabled': True},
                   'p3': {'pool': 'p3', 'enabled': True}},
            models={f'p{i}:m{i}': {'pool': f'p{i}', 'model_id': f'm{i}', 'quota_exhausted': False}
                    for i in (1, 2, 3)},
            now_ts=900,
        )
        for i in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'p{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))

        # R10-A2: ISO-8601 timestamped HTTP 402 log line must NOT be stripped as source line.
        iso_out = {'ok': False, 'exit_code': 1, 'stderr': '2026-12-28T09:10:11Z ERROR HTTP 402 Payment Required\n'}
        _invalidate_evidence(disp_pol, {'pool': 'p1', 'model_id': 'm1'}, iso_out, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('p1', 'm1')]['quota_exhausted'], True)

        # R10-A1: exit-0 semantic failure with payment_required in stdout seals matrix & dual-tier.
        exec_p2 = {'pool': 'p2', 'model_id': 'm2', 'semantic_failure_patterns': ['payment_required']}
        stdout_402 = {'ok': True, 'exit_code': 0, 'stdout': 'error: payment_required\n', 'stderr': '', 'reply_text': ''}
        _invalidate_evidence(disp_pol, exec_p2, stdout_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('p2', 'm2')]['quota_exhausted'], True)
        self.assertNotIn(('p2', 'm2', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R10-A3: isolated probe_one exit-0 with HTTP 402 in stderr seals real project_root matrix & dual-tier.
        execs = [_executor_row('p3', 'm3')]
        execs[0]['semantic_failure_patterns'] = ['402 Payment Required']
        item = {'pool': 'p3', 'model': 'm3', 'evidence_tier': _WRITE, 'now_ts': 1000, 'evidence_now_ts': 1000}
        fake_probe = ({'ok': True, 'failure_reason': None}, {'ok': True, 'exit_code': 0, 'stderr': 'HTTP 402 Payment Required\n', 'reply_text': 'ok'})
        with mock.patch.object(dp, '_probe_result', return_value=fake_probe):
            pr = dp.probe_one(item, executors=execs, project_root=self.root, evidence_policy=disp_pol)
        self.assertFalse(pr['ok'])
        self.assertIs(load_project_known_quota(self.root)[('p3', 'm3')]['quota_exhausted'], True)
        self.assertEqual(read_valid_evidence(self.root, now_ts=1001), {})

    def test_structured_stdout_arrears_hhmmss_logs_and_abs_space_source_paths(self) -> None:
        from synodx.interfaces.cli import dispatch_cmd_advisory_bridge as dab
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='c' * 64,
            pools={f'q{i}': {'pool': f'q{i}', 'enabled': True} for i in (1, 2, 3, 4)},
            models={f'q{i}:m{i}': {'pool': f'q{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3, 4)},
            now_ts=900,
        )
        for i in (1, 2, 3, 4):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'q{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))

        # R11-B1: exit-0 json_response / stream_json with insufficient_credits in stdout invalidates BOTH tiers & seals matrix.
        reply_p = self.root / 'empty-reply.txt'
        reply_p.write_text('', encoding='utf-8')
        json_out = _outcome(
            None, 0, '{"error":{"code":"insufficient_credits"}}', '', 50, False,
            True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p,
        )
        inv1 = _invalidate_evidence(disp_pol, {'pool': 'q1', 'model_id': 'm1'}, json_out, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv1['reason'], 'failure:insufficient_credits')
        self.assertNotIn(('q1', 'm1', ro_tier), read_valid_evidence(self.root, now_ts=1001))
        self.assertIs(load_project_known_quota(self.root)[('q1', 'm1')]['quota_exhausted'], True)

        # R11-B2: exit-1 with HTTP 402 in stdout (empty stderr) invalidates BOTH tiers, seals matrix, and enables failover.
        exit1_stdout = {'ok': False, 'exit_code': 1, 'error_code': 'exit_1', 'stdout': 'HTTP 402 Payment Required\n',
                        'stderr': '', 'qualified_stop_proven': True}
        inv2 = _invalidate_evidence(disp_pol, {'pool': 'q2', 'model_id': 'm2'}, exit1_stdout, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv2['reason'], 'failure:402')
        self.assertNotIn(('q2', 'm2', ro_tier), read_valid_evidence(self.root, now_ts=1001))
        self.assertTrue(dab._audit_can_failover({'status': 'failed'}, 2, exit1_stdout, 'auto', {'audit_auto_failover_enabled': True}))

        # R11-B3: HH:MM:SS log is detected as arrears; absolute Unix and space-containing Windows source paths are exempted.
        hhmmss_out = {'ok': False, 'exit_code': 1, 'stderr': '09:10:11 ERROR HTTP 402 Payment Required\n'}
        self.assertEqual(detect_quota_or_billing_fault(hhmmss_out), '402')
        for src_line in ('/home/dev/src/billing.py:32: if code == "insufficient_quota":\n',
                         'C:\\my work\\src\\billing.py:32: if code == "insufficient_quota":\n',
                         'C:\\my work\\src\\billing test.py:32: if code == "insufficient_quota":\n',
                         '/home/dev/src/billing test.py:32: if code == "insufficient_quota":\n'):
            self.assertIsNone(detect_quota_or_billing_fault({'ok': False, 'exit_code': 1, 'stderr': src_line}))

        # R12-A2: json_response with is_error=true + non-empty response="Payment required" fails & seals matrix.
        json_err_with_resp = _outcome(
            None, 0,
            '{"status":"error","is_error":true,"error":{"code":"insufficient_credits"},"response":"Payment required"}',
            '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p,
        )
        self.assertFalse(json_err_with_resp['ok'])
        inv3 = _invalidate_evidence(disp_pol, {'pool': 'q3', 'model_id': 'm3'}, json_err_with_resp, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertTrue(is_quota_or_billing_fault_reason(inv3['reason']))
        self.assertNotIn(('q3', 'm3', ro_tier), read_valid_evidence(self.root, now_ts=1001))
        self.assertIs(load_project_known_quota(self.root)[('q3', 'm3')]['quota_exhausted'], True)

        # R13-A1: json_response with error.code=insufficient_credits + non-empty response WITHOUT is_error/status still fails & seals.
        bare_err = _outcome(
            None, 0,
            '{"error":{"code":"insufficient_credits"},"response":"Payment required"}',
            '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p,
        )
        self.assertFalse(bare_err['ok'])
        inv4 = _invalidate_evidence(disp_pol, {'pool': 'q4', 'model_id': 'm4'}, bare_err, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertTrue(is_quota_or_billing_fault_reason(inv4['reason']))
        self.assertIs(load_project_known_quota(self.root)[('q4', 'm4')]['quota_exhausted'], True)

        # R13-A2: exit_code == 3 + structured payment_required preserves exit_3 permanent fault priority (no failover / no half-open).
        exit3_json = _outcome(
            None, 3,
            '{"error":{"code":"payment_required"},"response":"Payment required"}',
            '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p,
        )
        exit3_json['qualified_stop_proven'] = True
        self.assertIsNone(detect_quota_or_billing_fault(exit3_json))
        inv_exit3 = _invalidate_evidence(disp_pol, {'pool': 'q4', 'model_id': 'm4'}, exit3_json, self.root, now_ts=1005, invalidation_tier=_WRITE)
        self.assertEqual(inv_exit3['reason'], 'failure:exit_3')
        self.assertFalse(dab._audit_can_failover({'status': 'failed', 'evidence_invalidation': inv_exit3}, 2, exit3_json, 'auto', {'audit_auto_failover_enabled': True}))

    def test_stream_tool_frames_error_code_field_and_retryable_429_json(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='e' * 64,
            pools={f's{i}': {'pool': f's{i}', 'enabled': True} for i in (1, 2, 3, 4)},
            models={f's{i}:m{i}': {'pool': f's{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3, 4)},
            now_ts=900,
        )
        for i in (1, 2, 3, 4):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f's{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r14-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R14-B2: Historical stream_json tool_result frames must NOT poison disconnect or mask real billing errors.
        s_disc = _outcome(None, 0, '{"type":"tool_result","content":"billing.py:32: insufficient_quota"}\n', '',
                          50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 's1', 'model_id': 'm1'}, s_disc, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('s1', 'm1')]['quota_exhausted'], False)

        s_401_then_402 = _outcome(
            None, 0,
            '{"type":"tool_result","content":"HTTP 401 Unauthorized"}\n{"type":"result","is_error":true,"error":{"code":"insufficient_credits"}}',
            '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p,
        )
        self.assertEqual(detect_quota_or_billing_fault(s_401_then_402), 'insufficient_credits')

        # R14-B3: json_response with top-level error_code="insufficient_credits" + non-empty response fails & seals.
        ec_resp = _outcome(None, 0, '{"error_code":"insufficient_credits","response":"Payment required"}', '',
                           50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p)
        self.assertFalse(ec_resp['ok'])
        _invalidate_evidence(disp_pol, {'pool': 's3', 'model_id': 'm3'}, ec_resp, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('s3', 'm3')]['quota_exhausted'], True)

        # R14-B4: Retryable HTTP 429 JSON with message="quota_exceeded" is exempted as transient capacity_exhausted.
        r429 = _outcome(None, 0, '{"error":{"code":429,"message":"quota_exceeded","retryable":true}}', '',
                        50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p)
        self.assertIsNone(detect_quota_or_billing_fault(r429))
        self.assertIsNone(_invalidate_evidence(disp_pol, {'pool': 's4', 'model_id': 'm4'}, r429, self.root, now_ts=1000, invalidation_tier=_WRITE))
        self.assertIs(load_project_known_quota(self.root)[('s4', 'm4')]['quota_exhausted'], False)

    def test_numeric_402_error_type_jsonl_last_text_tool_result_and_stderr_429(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='f' * 64,
            pools={f'u{i}': {'pool': f'u{i}', 'enabled': True} for i in (1, 2, 3, 4)},
            models={f'u{i}:m{i}': {'pool': f'u{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3, 4)},
            now_ts=900,
        )
        for i in (1, 2, 3, 4):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'u{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r15-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R15-A1: numeric error_code=402 with response & error.type="insufficient_credits" both fail & seal matrix.
        num_402 = _outcome(None, 0, '{"error_code":402,"response":"Payment required"}', '',
                           50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p)
        self.assertFalse(num_402['ok'])
        _invalidate_evidence(disp_pol, {'pool': 'u1', 'model_id': 'm1'}, num_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('u1', 'm1')]['quota_exhausted'], True)

        err_type = _outcome(None, 0, '{"error":{"type":"insufficient_credits"}}', '',
                            50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'u2', 'model_id': 'm2'}, err_type, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('u2', 'm2')]['quota_exhausted'], True)
        self.assertNotIn(('u2', 'm2', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R15-A2: jsonl_last_text exit 1 with HTTP 402 inside tool_result must NOT trigger quota seal via reply_text.
        jlt = _outcome(None, 1, '{"type":"tool_result","content":"HTTP 402 Payment Required"}\n', '',
                       50, False, True, None, 'idle', True, 0.1, {'output_mode': 'jsonl_last_text'}, reply_p)
        self.assertIsNone(detect_quota_or_billing_fault(jlt))
        _invalidate_evidence(disp_pol, {'pool': 'u3', 'model_id': 'm3'}, jlt, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('u3', 'm3')]['quota_exhausted'], False)

        # R15-A3: Retryable JSON 429 on stderr with exit 1 is exempted as transient capacity_exhausted.
        err429 = _outcome(None, 1, '', '{"error":{"code":429,"message":"quota_exceeded","retryable":true}}',
                          50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        self.assertIsNone(detect_quota_or_billing_fault(err429))
        self.assertIsNone(_invalidate_evidence(disp_pol, {'pool': 'u4', 'model_id': 'm4'}, err429, self.root, now_ts=1000, invalidation_tier=_WRITE))
        self.assertIs(load_project_known_quota(self.root)[('u4', 'm4')]['quota_exhausted'], False)

    def test_structured_reply_402_and_historical_429_followed_by_terminal_402(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='9' * 64,
            pools={'v1': {'pool': 'v1', 'enabled': True}, 'v2': {'pool': 'v2', 'enabled': True}},
            models={'v1:m1': {'pool': 'v1', 'model_id': 'm1', 'quota_exhausted': False},
                    'v2:m2': {'pool': 'v2', 'model_id': 'm2', 'quota_exhausted': False}},
            now_ts=900,
        )
        for i in (1, 2):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'v{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r16-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R16-P1.1: structured json_response exit 0 with {"response":"HTTP 402 Payment Required"} + semantic_failure_patterns seals matrix!
        exec_v1 = {'pool': 'v1', 'model_id': 'm1', 'output_mode': 'json_response',
                   'semantic_failure_patterns': ['402 Payment Required']}
        resp_402 = _outcome(None, 0, '{"response":"HTTP 402 Payment Required"}', '',
                            50, False, True, None, 'idle', True, 0.1, exec_v1, reply_p)
        _invalidate_evidence(disp_pol, exec_v1, resp_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('v1', 'm1')]['quota_exhausted'], True)
        self.assertNotIn(('v1', 'm1', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R16-P1.2: historical tool_result with code=429 followed by terminal error.code=402 must NOT be exempted as 429!
        hist_429_then_402 = {
            'ok': False, 'exit_code': 1, 'stderr': '',
            'stdout': '{"type":"tool_result","code":429,"content":"rate limit"}\n{"type":"result","is_error":true,"error":{"code":402,"message":"payment_required"}}',
        }
        _invalidate_evidence(disp_pol, {'pool': 'v2', 'model_id': 'm2'}, hist_429_then_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('v2', 'm2')]['quota_exhausted'], True)
        self.assertNotIn(('v2', 'm2', ro_tier), read_valid_evidence(self.root, now_ts=1001))

    def test_openai_429_insufficient_quota_outcome_modes_and_structured_status_402(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='8' * 64,
            pools={f'w{i}': {'pool': f'w{i}', 'enabled': True} for i in range(1, 8)},
            models={f'w{i}:m{i}': {'pool': f'w{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in range(1, 8)},
            now_ts=900,
        )
        for i in range(1, 8):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'w{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r17-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # 1) R17-R1: OpenAI 429 + insufficient_quota (no retryable:true) seals matrix & dual-tier!
        oai_429 = _outcome(None, 1, '', "Error code: 429 - {'error': {'type': 'insufficient_quota', 'code': 'insufficient_quota'}}",
                           50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'w1', 'model_id': 'm1'}, oai_429, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('w1', 'm1')]['quota_exhausted'], True)
        self.assertNotIn(('w1', 'm1', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # 2) R17-R2.1: Real _outcome() in jsonl_last_text & stdout modes: tool_result.code=429 then error.code=402 seals matrix!
        frames_429_402 = '{"type":"tool_result","code":429,"content":"rate limit"}\n{"type":"result","is_error":true,"error":{"code":402,"message":"payment_required"}}'
        for idx, mode in ((2, 'jsonl_last_text'), (3, 'stdout')):
            out_m = _outcome(None, 1, frames_429_402, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
            _invalidate_evidence(disp_pol, {'pool': f'w{idx}', 'model_id': f'm{idx}'}, out_m, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertIs(load_project_known_quota(self.root)[(f'w{idx}', f'm{idx}')]['quota_exhausted'], True)

        # 3) R17-R2.2: {"error":{"status":402}} and {"error":{"code":402},"fault_kind":"api_error"} both seal matrix!
        for idx, payload in ((4, '{"error":{"status":402}}'), (5, '{"error":{"code":402},"fault_kind":"api_error"}')):
            out_s = _outcome(None, 0, payload, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p)
            _invalidate_evidence(disp_pol, {'pool': f'w{idx}', 'model_id': f'm{idx}'}, out_s, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertIs(load_project_known_quota(self.root)[(f'w{idx}', f'm{idx}')]['quota_exhausted'], True)

        # 4) R17-R2.2b: {"status":429,"retryable":true,"error":{"code":"quota_exceeded"}} & historical tool_result.code=402 stay unsealed!
        out_r429 = _outcome(None, 0, '{"status":429,"retryable":true,"error":{"code":"quota_exceeded"}}', '',
                            50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'w6', 'model_id': 'm6'}, out_r429, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('w6', 'm6')]['quota_exhausted'], False)
        out_hist402 = _outcome(None, 0, '{"type":"tool_result","code":402,"content":"old"}\n', '',
                               50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'w7', 'model_id': 'm7'}, out_hist402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('w7', 'm7')]['quota_exhausted'], False)

    def test_r18_jsonl_error_code_402_plaintext_stream_json_and_stderr_tool_result(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='7' * 64,
            pools={f'z{i}': {'pool': f'z{i}', 'enabled': True} for i in (1, 2, 3, 4)},
            models={f'z{i}:m{i}': {'pool': f'z{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3, 4)},
            now_ts=900,
        )
        for i in (1, 2, 3, 4):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'z{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r18-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # P1-1: jsonl_last_text exit 1 with {"error_code":402} seals matrix & dual-tier!
        j402 = _outcome(None, 1, '{"error_code":402}', '', 50, False, True, None, 'idle', True, 0.1,
                        {'output_mode': 'jsonl_last_text'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'z1', 'model_id': 'm1'}, j402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('z1', 'm1')]['quota_exhausted'], True)
        self.assertNotIn(('z1', 'm1', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # P1-2: stream_json / json_response exit 1 with plain-text HTTP 402 Payment Required in stdout seals matrix!
        pt402 = _outcome(None, 1, 'HTTP 402 Payment Required\n', '', 50, False, True, None, 'idle', True, 0.1,
                         {'output_mode': 'stream_json'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'z2', 'model_id': 'm2'}, pt402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('z2', 'm2')]['quota_exhausted'], True)

        # P1-3: stderr historical tool_result with HTTP 401 does NOT mask terminal error.code=402; tool_result HTTP 402 does NOT false-seal!
        se_401_402 = _outcome(None, 1, '{"type":"result","is_error":true,"error":{"code":402}}',
                              '{"type":"tool_result","content":"HTTP 401"}\n', 50, False, True, None, 'idle', True, 0.1,
                              {'output_mode': 'stream_json'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'z3', 'model_id': 'm3'}, se_401_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('z3', 'm3')]['quota_exhausted'], True)

        se_hist_402 = _outcome(None, 1, '', '{"type":"tool_result","content":"HTTP 402 Payment Required"}\n',
                               50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'z4', 'model_id': 'm4'}, se_hist_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('z4', 'm4')]['quota_exhausted'], False)

    def test_r19_jsonl_reply_text_nested_fault_kind_and_structured_source_line_exemption(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='6' * 64,
            pools={f'r{i}': {'pool': f'r{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f'r{i}:m{i}': {'pool': f'r{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3)},
            now_ts=900,
        )
        for i in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'r{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r19-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R19-1: terminal JSONL error frames with reply_text or error.fault_kind seal matrix & dual-tier in jsonl_last_text/stdout!
        for idx, frame in ((1, '{"type":"result","is_error":true,"reply_text":"HTTP 402 Payment Required"}'),
                           (2, '{"type":"result","is_error":true,"error":{"fault_kind":"insufficient_credits"}}')):
            out_j = _outcome(None, 1, frame, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'jsonl_last_text'}, reply_p)
            _invalidate_evidence(disp_pol, {'pool': f'r{idx}', 'model_id': f'm{idx}'}, out_j, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertIs(load_project_known_quota(self.root)[(f'r{idx}', f'm{idx}')]['quota_exhausted'], True)
            self.assertNotIn((f'r{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R19-2: structured error.message containing filepath:lineno:source echo is sanitized and NOT sealed!
        src_err = _outcome(None, 1, '{"type":"result","is_error":true,"error":{"message":"src/my file.py:12: HTTP 402 Payment Required"}}',
                           '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p)
        _invalidate_evidence(disp_pol, {'pool': 'r3', 'model_id': 'm3'}, src_err, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('r3', 'm3')]['quota_exhausted'], False)

    def test_r20_http_prefix_lines_exit3_structured_jsonl_assistant_and_joined_source_echo(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='5' * 64,
            pools={f'v{i}': {'pool': f'v{i}', 'enabled': True} for i in range(1, 8)},
            models={f'v{i}:m{i}': {'pool': f'v{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in range(1, 8)},
            now_ts=900,
        )
        for i in range(1, 8):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'v{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r20-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # SUP-1: "402: credit balance is too low" / "402: insufficient_quota" / "403: account suspended" preserved; "402: if code == ..." exempted!
        for idx, line in ((1, '402: credit balance is too low\n'), (2, '402: account_in_arrears\n')):
            out_h = _outcome(None, 1, '', line, 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
            _invalidate_evidence(disp_pol, {'pool': f'v{idx}', 'model_id': f'm{idx}'}, out_h, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertIs(load_project_known_quota(self.root)[(f'v{idx}', f'm{idx}')]['quota_exhausted'], True)
        out_403 = _outcome(None, 1, '', '403: account suspended\n', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        inv_403 = _invalidate_evidence(disp_pol, {'pool': 'v3', 'model_id': 'm3'}, out_403, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_403['reason'], 'failure:account suspended')
        self.assertNotIn(('v3', 'm3', ro_tier), read_valid_evidence(self.root, now_ts=1001))
        self.assertIs(load_project_known_quota(self.root)[('v3', 'm3')]['quota_exhausted'], False)
        self.assertIsNone(detect_quota_or_billing_fault({'ok': False, 'exit_code': 1, 'stderr': '402: if code == "insufficient_quota":\n'}))

        # REVIEW-2 #1: exit_code == 3 with stream_json error or retryable 429 dual-tier invalidates as failure:exit_3!
        for idx, payload in ((4, '{"type":"result","is_error":true,"result":"failed"}'),
                             (5, '{"status":429,"retryable":true,"message":"Too Many Requests"}')):
            out_e3 = _outcome(None, 3, payload, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p)
            inv_e3 = _invalidate_evidence(disp_pol, {'pool': f'v{idx}', 'model_id': f'm{idx}'}, out_e3, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertEqual(inv_e3['reason'], 'failure:exit_3')
            self.assertNotIn((f'v{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # REVIEW-2 #2: jsonl_last_text exit 0 with assistant message then terminal insufficient_credits fails & seals matrix!
        jl_err = _outcome(None, 0, '{"type":"assistant","content":"running"}\n{"error_code":"insufficient_credits"}',
                          '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'jsonl_last_text'}, reply_p)
        self.assertFalse(jl_err['ok'])
        _invalidate_evidence(disp_pol, {'pool': 'v6', 'model_id': 'm6'}, jl_err, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('v6', 'm6')]['quota_exhausted'], True)

        # REVIEW-2 #3: jsonl_last_text {"code":"generic","message":"src/my file.py:12: HTTP 402 Payment Required"} does NOT false-seal!
        jl_src = _outcome(None, 1, '{"code":"generic","message":"src/my file.py:12: HTTP 402 Payment Required"}',
                          '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'jsonl_last_text'}, reply_p)
        inv_src = _invalidate_evidence(disp_pol, {'pool': 'v7', 'model_id': 'm7'}, jl_src, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_src['reason'], 'failure:exit_1')
        self.assertIs(load_project_known_quota(self.root)[('v7', 'm7')]['quota_exhausted'], False)

    def test_r21_jsonl_assistant_401_masking_http_status_402_fault_kind_402_and_ok_200_codes(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='4' * 64,
            pools={f'k{i}': {'pool': f'k{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f'k{i}:m{i}': {'pool': f'k{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3)},
            now_ts=900,
        )
        for i in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'k{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r21-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R21-2: jsonl_last_text historical assistant "checking HTTP 401" + terminal {"error":{"code":402}} seals 402 (not 401)!
        a401_402 = _outcome(None, 0, '{"type":"assistant","content":"checking HTTP 401"}\n{"error":{"code":402}}',
                            '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'jsonl_last_text'}, reply_p)
        inv_a = _invalidate_evidence(disp_pol, {'pool': 'k1', 'model_id': 'm1'}, a401_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_a['reason'], 'failure:402')
        self.assertIs(load_project_known_quota(self.root)[('k1', 'm1')]['quota_exhausted'], True)

        # R21-3: exit 1 stderr {"http_status":402,"message":"API request failed"} and {"fault_kind":"402"} both dual-tier seal!
        for idx, se in ((2, '{"http_status":402,"message":"API request failed"}\n'), (3, '{"fault_kind":"402"}\n')):
            out_se = _outcome(None, 1, '', se, 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
            inv_se = _invalidate_evidence(disp_pol, {'pool': f'k{idx}', 'model_id': f'm{idx}'}, out_se, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertEqual(inv_se['reason'], 'failure:402')
            self.assertIs(load_project_known_quota(self.root)[(f'k{idx}', f'm{idx}')]['quota_exhausted'], True)
            self.assertNotIn((f'k{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R21-4: exit 0 {"http_status":"200","response":"OK"} and {"type":"result","status":"success","code":"0","result":"done"} succeed!
        ok_200 = _outcome(None, 0, '{"http_status":"200","response":"OK"}', '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'json_response'}, reply_p)
        self.assertTrue(ok_200['ok'])
        self.assertEqual(ok_200['reply_text'], 'OK')
        ok_c0 = _outcome(None, 0, '{"type":"result","status":"success","code":"0","result":"done"}', '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p)
        self.assertTrue(ok_c0['ok'])
        self.assertEqual(ok_c0['reply_text'], 'done')

        # R22-B1 & R22-B2: integer {"error":402} / {"fault_kind":402} and cross-stream stderr 429 + stdout 402 all dual-tier seal!
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='3' * 64,
            pools={f'b{i}': {'pool': f'b{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f'b{i}:m{i}': {'pool': f'b{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3)},
            now_ts=900,
        )
        for i in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'b{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        for idx, (mode, out_s, err_s) in (
            (1, ('json_response', '{"error":402}', '')),
            (2, ('json_response', '{"fault_kind":402}', '')),
            (3, ('stream_json', '{"type":"result","error":{"code":402}}', '{"code":429,"retryable":true}\n')),
        ):
            out_b = _outcome(None, 0, out_s, err_s, 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
            inv_b = _invalidate_evidence(disp_pol, {'pool': f'b{idx}', 'model_id': f'm{idx}'}, out_b, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertEqual(inv_b['reason'], 'failure:402')
            self.assertIs(load_project_known_quota(self.root)[(f'b{idx}', f'm{idx}')]['quota_exhausted'], True)
            self.assertNotIn((f'b{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

    def test_r23_mixed_json_429_plain_402_string_error_429_and_bracket_paren_source_paths(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='2' * 64,
            pools={f'x{i}': {'pool': f'x{i}', 'enabled': True} for i in range(1, 6)},
            models={f'x{i}:m{i}': {'pool': f'x{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in range(1, 6)},
            now_ts=900,
        )
        for i in range(1, 6):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'x{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r23-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # A1 & A2: mixed stderr JSON 429 + plain 402, and {"status":429,"error":"insufficient_quota"} (json_response & stderr)!
        cases = (
            (1, 1, 'stdout', '', '{"status":429,"retryable":true}\nHTTP 402 Payment Required\n'),
            (2, 0, 'json_response', '{"status":429,"error":"insufficient_quota"}', ''),
            (3, 1, 'stdout', '', '{"status":429,"error":"insufficient_quota"}\n'),
        )
        for idx, rc, mode, out_s, err_s in cases:
            out_x = _outcome(None, rc, out_s, err_s, 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
            inv_x = _invalidate_evidence(disp_pol, {'pool': f'x{idx}', 'model_id': f'm{idx}'}, out_x, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertIsNotNone(inv_x)
            self.assertIs(load_project_known_quota(self.root)[(f'x{idx}', f'm{idx}')]['quota_exhausted'], True)
            self.assertNotIn((f'x{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # A3: paths with parentheses (x86) and brackets [id] are exempted as source-line noise!
        for idx, src_line in (
            (4, 'C:\\Program Files (x86)\\SDK\\my file.py:12: HTTP 402 Payment Required\n'),
            (5, 'app/users/[id]/page.tsx:12: HTTP 402 Payment Required\n'),
        ):
            out_p = _outcome(None, 1, '', src_line, 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
            _invalidate_evidence(disp_pol, {'pool': f'x{idx}', 'model_id': f'm{idx}'}, out_p, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertIs(load_project_known_quota(self.root)[(f'x{idx}', f'm{idx}')]['quota_exhausted'], False)

        # R25-1 & R25-2: jsonl_last_text {"type":"error","message":"HTTP 402..."} and stderr "HTTP 402...\nprocessed 429 items"!
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='1' * 64,
            pools={f'y{i}': {'pool': f'y{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f'y{i}:m{i}': {'pool': f'y{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3)},
            now_ts=900,
        )
        for i in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'y{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        for idx, rc, mode, out_s, err_s in (
            (1, 0, 'jsonl_last_text', '{"type":"assistant","content":"starting"}\n{"type":"error","message":"HTTP 402 Payment Required"}', ''),
            (2, 1, 'jsonl_last_text', '{"type":"assistant","content":"starting"}\n{"type":"error","message":"HTTP 402 Payment Required"}', ''),
            (3, 1, 'stdout', '', 'HTTP 402 Payment Required\nprocessed 429 items\n'),
        ):
            out_y = _outcome(None, rc, out_s, err_s, 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
            self.assertFalse(out_y['ok'])
            inv_y = _invalidate_evidence(disp_pol, {'pool': f'y{idx}', 'model_id': f'm{idx}'}, out_y, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertEqual(inv_y['reason'], 'failure:402')
            self.assertIs(load_project_known_quota(self.root)[(f'y{idx}', f'm{idx}')]['quota_exhausted'], True)
            self.assertNotIn((f'y{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

    def test_r26_event_tool_result_429_and_trailing_stream_error_after_ok_result(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='8' * 64,
            pools={f'g{i}': {'pool': f'g{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f'g{i}:m{i}': {'pool': f'g{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3)},
            now_ts=900,
        )
        for i in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'g{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r26-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        for idx, rc, out_s in (
            (1, 1, '{"event":"tool_result","status":429,"retryable":true}\n{"event":"result","result":"HTTP 402 Payment Required"}'),
            (2, 0, '{"type":"result","result":"ok"}\n{"type":"error","error":{"code":402}}'),
            (3, 1, '{"type":"result","result":"ok"}\n{"type":"error","error":{"code":402}}'),
        ):
            out_g = _outcome(None, rc, out_s, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p)
            self.assertFalse(out_g['ok'])
            inv_g = _invalidate_evidence(disp_pol, {'pool': f'g{idx}', 'model_id': f'm{idx}'}, out_g, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertEqual(inv_g['reason'], 'failure:402')
            self.assertIs(load_project_known_quota(self.root)[(f'g{idx}', f'm{idx}')]['quota_exhausted'], True)
            self.assertNotIn((f'g{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R27-1: stdout exit-0 {"error_code":402}, jsonl_last_text trailing usage frame after 402, and jsonl_last_text result.reply_text 402!
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='9' * 64,
            pools={f't{i}': {'pool': f't{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f't{i}:m{i}': {'pool': f't{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3)},
            now_ts=900,
        )
        for i in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f't{i}', model=f'm{i}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        for idx, rc, mode, out_s in (
            (1, 0, 'stdout', '{"error_code":402}'),
            (2, 0, 'jsonl_last_text', '{"type":"assistant","content":"partial"}\n{"type":"error","error":{"code":402}}\n{"type":"usage","total_tokens":15}'),
            (3, 1, 'jsonl_last_text', '{"type":"tool_result","code":429}\n{"type":"result","reply_text":"HTTP 402 Payment Required"}'),
        ):
            out_t = _outcome(None, rc, out_s, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
            self.assertFalse(out_t['ok'])
            inv_t = _invalidate_evidence(disp_pol, {'pool': f't{idx}', 'model_id': f'm{idx}'}, out_t, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertEqual(inv_t['reason'], 'failure:402')
            self.assertIs(load_project_known_quota(self.root)[(f't{idx}', f'm{idx}')]['quota_exhausted'], True)
            self.assertNotIn((f't{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R28-1 & R28-2: benign JSON {"code":"print(42)"} & {"status":"ready","items":[]} succeed; output_file empty + stdout {"error_code":402} seals!
        for b_json in ('{"code":"print(42)"}', '{"status":"ready","items":[]}'):
            out_ok = _outcome(None, 0, b_json, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
            self.assertTrue(out_ok['ok'], out_ok)
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='a' * 64,
            pools={'of1': {'pool': 'of1', 'enabled': True}},
            models={'of1:m1': {'pool': 'of1', 'model_id': 'm1', 'quota_exhausted': False}},
            now_ts=900,
        )
        for tier in (_WRITE, ro_tier):
            record_evidence(self.root, pool='of1', model='m1', evidence_tier=tier, now_ts=900, ttl_seconds=7200, sync_global=False)
        out_of = _outcome(None, 0, '{"error_code":402}', '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'output_file'}, reply_p)
        self.assertFalse(out_of['ok'])
        inv_of = _invalidate_evidence(disp_pol, {'pool': 'of1', 'model_id': 'm1'}, out_of, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_of['reason'], 'failure:402')
        self.assertIs(load_project_known_quota(self.root)[('of1', 'm1')]['quota_exhausted'], True)
        self.assertNotIn(('of1', 'm1', ro_tier), read_valid_evidence(self.root, now_ts=1001))

    def test_r29_multiline_indented_json_402_and_retryable_429(self) -> None:
        import json
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='c' * 64,
            pools={'ml1': {'pool': 'ml1', 'enabled': True}, 'ml2': {'pool': 'ml2', 'enabled': True}},
            models={'ml1:m1': {'pool': 'ml1', 'model_id': 'm1', 'quota_exhausted': False},
                    'ml2:m2': {'pool': 'ml2', 'model_id': 'm2', 'quota_exhausted': False}},
            now_ts=900,
        )
        for idx in (1, 2):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'ml{idx}', model=f'm{idx}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r29-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R29-1: indent=2 exit-0 {"error_code": 402} in stdout mode fails & seals matrix!
        pretty_402 = json.dumps({'error_code': 402}, indent=2)
        out_402 = _outcome(None, 0, pretty_402, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        self.assertFalse(out_402['ok'])
        inv_402 = _invalidate_evidence(disp_pol, {'pool': 'ml1', 'model_id': 'm1'}, out_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_402['reason'], 'failure:402')
        self.assertIs(load_project_known_quota(self.root)[('ml1', 'm1')]['quota_exhausted'], True)
        self.assertNotIn(('ml1', 'm1', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R29-2: indent=2 stderr {"error": {"code": 429, "message": "quota_exceeded", "retryable": true}} is exempted!
        pretty_429 = json.dumps({'error': {'code': 429, 'message': 'quota_exceeded', 'retryable': True}}, indent=2)
        out_429 = _outcome(None, 1, '', pretty_429, 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        inv_429 = _invalidate_evidence(disp_pol, {'pool': 'ml2', 'model_id': 'm2'}, out_429, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIsNone(inv_429)
        self.assertIs(load_project_known_quota(self.root)[('ml2', 'm2')]['quota_exhausted'], False)
        self.assertIn(('ml2', 'm2', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R30-1, R30-2 & R30-4: JSON 402 + "[cli] finished in 0.2s", ACP process_exited + reply_text 402, and .ini / Dockerfile exemptions!
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='d' * 64,
            pools={f'r30_{i}': {'pool': f'r30_{i}', 'enabled': True} for i in (1, 2, 3)},
            models={f'r30_{i}:m{i}': {'pool': f'r30_{i}', 'model_id': f'm{i}', 'quota_exhausted': False} for i in (1, 2, 3)},
            now_ts=900,
        )
        for idx in (1, 2, 3):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'r30_{idx}', model=f'm{idx}', evidence_tier=tier, now_ts=900, ttl_seconds=7200, sync_global=False)
        out_f = _outcome(None, 0, '{"error":{"code":402}}\n[cli] finished in 0.2s\n', '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        self.assertFalse(out_f['ok'])
        _invalidate_evidence(disp_pol, {'pool': 'r30_1', 'model_id': 'm1'}, out_f, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertIs(load_project_known_quota(self.root)[('r30_1', 'm1')]['quota_exhausted'], True)

        acp_env = json.dumps({
            'schema': 'acp-exec-envelope/1', 'ok': False, 'fault_kind': 'process_exited', 'retryable': True,
            'reply_text': 'HTTP 402 Payment Required', 'telemetry_complete': True, 'post_tool_reply_present': True,
            'tool_calls_count': 0, 'readonly_tool_calls': 0, 'mutating_tool_calls': 0,
            'denied_tool_calls': 0, 'denied_mutating_tool_calls': 0, 'denied_sensitive_read_calls': 0,
            'observed_read_paths': [], 'observed_mutated_paths': [], 'denied_paths': [],
        })
        out_acp = _outcome(None, 1, acp_env, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'acp_envelope'}, reply_p)
        inv_acp = _invalidate_evidence(disp_pol, {'pool': 'r30_2', 'model_id': 'm2'}, out_acp, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_acp['reason'], 'failure:402')
        self.assertIs(load_project_known_quota(self.root)[('r30_2', 'm2')]['quota_exhausted'], True)

        for src_l in ('my config.ini:42: HTTP 402 Payment Required\n', 'Dockerfile:42: HTTP 402 Payment Required\n'):
            out_ini = _outcome(None, 1, '', src_l, 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
            _invalidate_evidence(disp_pol, {'pool': 'r30_3', 'model_id': 'm3'}, out_ini, self.root, now_ts=1000, invalidation_tier=_WRITE)
            self.assertIs(load_project_known_quota(self.root)[('r30_3', 'm3')]['quota_exhausted'], False)

    def test_r31_historical_429_plain_402_in_stream_and_jsonl_and_filename_echo_exemptions(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        modes = ('jsonl_last_text', 'stream_json', 'json_response', 'stdout', 'output_file')
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='e' * 64,
            pools={f'r31_{i}': {'pool': f'r31_{i}', 'enabled': True} for i in range(len(modes) + 2)},
            models={f'r31_{i}:m{i}': {'pool': f'r31_{i}', 'model_id': f'm{i}', 'quota_exhausted': False}
                    for i in range(len(modes) + 2)},
            now_ts=900,
        )
        for idx in range(len(modes) + 2):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'r31_{idx}', model=f'm{idx}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r31-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R31 A-1: stdout historical {"status":429,"retryable":true} followed by terminal plain HTTP 402 Payment Required
        mixed_stdout = '{"status":429,"retryable":true}\nHTTP 402 Payment Required'
        for idx, mode in enumerate(modes):
            with self.subTest(mode=mode):
                out_m = _outcome(None, 1, mixed_stdout, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
                self.assertFalse(out_m['ok'])
                self.assertNotEqual(out_m.get('fault_kind'), 'capacity_exhausted')
                self.assertIsNotNone(detect_quota_or_billing_fault(out_m))
                inv_m = _invalidate_evidence(disp_pol, {'pool': f'r31_{idx}', 'model_id': f'm{idx}'}, out_m, self.root, now_ts=1000, invalidation_tier=_WRITE)
                self.assertEqual(inv_m['reason'], 'failure:402')
                self.assertIs(load_project_known_quota(self.root)[(f'r31_{idx}', f'm{idx}')]['quota_exhausted'], True)
                self.assertNotIn((f'r31_{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))
                self.assertNotIn((f'r31_{idx}', f'm{idx}', _WRITE), read_valid_evidence(self.root, now_ts=1001))

        # Cross-stream stdout JSON 429 + stderr plain HTTP 402 in stream_json also seals dual-tier & matrix!
        cs_idx = len(modes)
        out_cs = _outcome(None, 1, '{"status":429,"retryable":true}', 'HTTP 402 Payment Required\n',
                          50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stream_json'}, reply_p)
        self.assertNotEqual(out_cs.get('fault_kind'), 'capacity_exhausted')
        inv_cs = _invalidate_evidence(disp_pol, {'pool': f'r31_{cs_idx}', 'model_id': f'm{cs_idx}'}, out_cs, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_cs['reason'], 'failure:402')
        self.assertIs(load_project_known_quota(self.root)[(f'r31_{cs_idx}', f'm{cs_idx}')]['quota_exhausted'], True)

        # R31 A-2: "billing examples.jsonl:42: ..." and "HTTP Client.py:42: ..." must NOT false-trigger 402!
        ex_idx = len(modes) + 1
        for echo_err in (
            'billing examples.jsonl:42: {"error_code":402}\n',
            'HTTP Client.py:42: HTTP 402 Payment Required\n',
            'GET-started.md:12: HTTP 402 Payment Required\n',
        ):
            with self.subTest(echo_err=echo_err):
                out_e = _outcome(None, 1, '', echo_err, 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
                self.assertIsNone(detect_quota_or_billing_fault(out_e))
                inv_e = _invalidate_evidence(disp_pol, {'pool': f'r31_{ex_idx}', 'model_id': f'm{ex_idx}'}, out_e, self.root, now_ts=1000, invalidation_tier=_WRITE)
                self.assertNotEqual((inv_e or {}).get('reason'), 'failure:402')
                self.assertIs(load_project_known_quota(self.root)[(f'r31_{ex_idx}', f'm{ex_idx}')]['quota_exhausted'], False)
                self.assertIn((f'r31_{ex_idx}', f'm{ex_idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

    def test_r32_trailing_plain_log_after_structured_402_and_string_status_quota(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        cases = (
            # R32-1: exit-0 structured 402 followed by trailing plain CLI error log must fail & seal dual-tier + matrix!
            (0, 'stdout', '{"error":{"code":402}}\nError: request failed', 'failure:402'),
            (0, 'jsonl_last_text', '{"error":{"code":402}}\nError: request failed', 'failure:402'),
            (0, 'stream_json', '{"error":{"code":402}}\nError: request failed', 'failure:402'),
            (0, 'json_response', '{"error":{"code":402}}\nError: request failed', 'failure:402'),
            # R32-2: structured string status {"error":{"status":"insufficient_quota"}} seals dual-tier + matrix!
            (1, 'stream_json', '{"error":{"status":"insufficient_quota"}}', 'failure:insufficient_quota'),
            (1, 'json_response', '{"error":{"status":"insufficient_quota"}}', 'failure:insufficient_quota'),
            (1, 'jsonl_last_text', '{"error":{"status":"insufficient_quota"}}', 'failure:insufficient_quota'),
            (1, 'stdout', '{"error":{"status":"insufficient_quota"}}', 'failure:insufficient_quota'),
            (1, 'stream_json', '{"type":"result","result":{"status":"payment_required"}}', 'failure:payment_required'),
        )
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='f' * 64,
            pools={f'r32_{i}': {'pool': f'r32_{i}', 'enabled': True} for i in range(len(cases))},
            models={f'r32_{i}:m{i}': {'pool': f'r32_{i}', 'model_id': f'm{i}', 'quota_exhausted': False}
                    for i in range(len(cases))},
            now_ts=900,
        )
        for idx in range(len(cases)):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'r32_{idx}', model=f'm{idx}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r32-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        for idx, (rc, mode, out_text, exp_reason) in enumerate(cases):
            with self.subTest(idx=idx, mode=mode, out_text=out_text):
                out_r = _outcome(None, rc, out_text, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
                self.assertFalse(out_r['ok'], out_r)
                self.assertIsNotNone(detect_quota_or_billing_fault(out_r), out_r)
                inv_r = _invalidate_evidence(disp_pol, {'pool': f'r32_{idx}', 'model_id': f'm{idx}'}, out_r, self.root, now_ts=1000, invalidation_tier=_WRITE)
                self.assertIsNotNone(inv_r)
                self.assertEqual(inv_r['reason'], exp_reason)
                self.assertIs(load_project_known_quota(self.root)[(f'r32_{idx}', f'm{idx}')]['quota_exhausted'], True)
                self.assertNotIn((f'r32_{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))
                self.assertNotIn((f'r32_{idx}', f'm{idx}', _WRITE), read_valid_evidence(self.root, now_ts=1001))

    def test_r33_nested_retryable_429_benign_business_json_and_root_dotfile_echoes(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='9' * 64,
            pools={f'r33_{i}': {'pool': f'r33_{i}', 'enabled': True} for i in range(6)},
            models={f'r33_{i}:m{i}': {'pool': f'r33_{i}', 'model_id': f'm{i}', 'quota_exhausted': False}
                    for i in range(6)},
            now_ts=900,
        )
        for idx in range(6):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'r33_{idx}', model=f'm{idx}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r33-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R33-1: Nested result.error retryable 429 with message="insufficient_quota" stays capacity_exhausted across all modes!
        nested_429 = '{"type":"result","result":{"error":{"code":429,"retryable":true,"message":"insufficient_quota"}}}'
        for idx, mode in enumerate(('stream_json', 'json_response', 'jsonl_last_text', 'stdout')):
            with self.subTest(nested_mode=mode):
                out_n = _outcome(None, 1, nested_429, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
                self.assertEqual(out_n.get('fault_kind'), 'capacity_exhausted', out_n)
                self.assertIsNone(detect_quota_or_billing_fault(out_n))
                self.assertIsNone(_invalidate_evidence(disp_pol, {'pool': f'r33_{idx}', 'model_id': f'm{idx}'}, out_n, self.root, now_ts=1000, invalidation_tier=_WRITE))
                self.assertIs(load_project_known_quota(self.root)[(f'r33_{idx}', f'm{idx}')]['quota_exhausted'], False)
                self.assertIn((f'r33_{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R33-2: Benign domain JSON ("default", "author", "unlimited") with exit 0 returns ok=True and zero invalidation!
        for payload in ('{"code":"default","value":1}', '{"code":"author","value":2}', '{"status":"unlimited","items":[]}'):
            out_b = _outcome(None, 0, payload, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
            self.assertTrue(out_b['ok'], out_b)
            self.assertIsNone(_invalidate_evidence(disp_pol, {'pool': 'r33_4', 'model_id': 'm4'}, out_b, self.root, now_ts=1000, invalidation_tier=_WRITE))
            with_text = payload[:-1] + ',"result":"done"}'
            for mode in ('json_response', 'jsonl_last_text', 'stream_json'):
                frame_s = (payload[:-1] + ',"type":"result","result":"done"}') if mode == 'stream_json' else with_text
                out_bt = _outcome(None, 0, frame_s, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
                self.assertTrue(out_bt['ok'], out_bt)
                self.assertIsNone(_invalidate_evidence(disp_pol, {'pool': 'r33_4', 'model_id': 'm4'}, out_bt, self.root, now_ts=1000, invalidation_tier=_WRITE))

        # R33-3: Root dotfiles & extensionless files (.env:27:, README:42:, billing examples:42:) do NOT false-seal!
        for echo_l in (
            '.env:27: HTTP 402\n', 'README:42: insufficient_quota\n', 'billing examples:42: payment_required\n',
            'README:42:HTTP 402\n', 'billing examples:42:payment_required\n', 'docs/billing example 2:42: HTTP 402\n',
            '.env.local:27:HTTP 402\n',
        ):
            with self.subTest(echo_l=echo_l):
                out_e = _outcome(None, 1, '', echo_l, 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
                self.assertIsNone(detect_quota_or_billing_fault(out_e))
                inv_e = _invalidate_evidence(disp_pol, {'pool': 'r33_5', 'model_id': 'm5'}, out_e, self.root, now_ts=1000, invalidation_tier=_WRITE)
                self.assertIs(load_project_known_quota(self.root)[('r33_5', 'm5')]['quota_exhausted'], False)
                self.assertIn(('r33_5', 'm5', ro_tier), read_valid_evidence(self.root, now_ts=1001))

    def test_r34_message_429_retryable_and_json_402_with_request_id_trailer(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='8' * 64,
            pools={f'r34_{i}': {'pool': f'r34_{i}', 'enabled': True} for i in range(6)},
            models={f'r34_{i}:m{i}': {'pool': f'r34_{i}', 'model_id': f'm{i}', 'quota_exhausted': False}
                    for i in range(6)},
            now_ts=900,
        )
        for idx in range(6):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'r34_{idx}', model=f'm{idx}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r34-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        # R34-1: {"error":{"message":"HTTP 429 quota_exceeded","retryable":true}} stays capacity_exhausted across all modes!
        msg_429 = '{"error":{"message":"HTTP 429 quota_exceeded","retryable":true}}'
        for mode in ('stdout', 'stream_json', 'json_response', 'jsonl_last_text'):
            with self.subTest(msg_429_mode=mode):
                out_429 = _outcome(None, 1, msg_429, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
                self.assertEqual(out_429.get('fault_kind'), 'capacity_exhausted', out_429)
                self.assertIsNone(detect_quota_or_billing_fault(out_429))
                self.assertIsNone(_invalidate_evidence(disp_pol, {'pool': 'r34_0', 'model_id': 'm0'}, out_429, self.root, now_ts=1000, invalidation_tier=_WRITE))
                self.assertIs(load_project_known_quota(self.root)[('r34_0', 'm0')]['quota_exhausted'], False)
                self.assertIn(('r34_0', 'm0', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # R34-2: exit-0 {"error":{"code":402}}\nRequest ID: abc123 fails & seals dual-tier + matrix across all modes!
        req_id_402 = '{"error":{"code":402}}\nRequest ID: abc123'
        for idx, mode in enumerate(('stdout', 'jsonl_last_text', 'json_response', 'stream_json'), start=1):
            with self.subTest(req_id_mode=mode):
                out_402 = _outcome(None, 0, req_id_402, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
                self.assertFalse(out_402['ok'], out_402)
                inv_402 = _invalidate_evidence(disp_pol, {'pool': f'r34_{idx}', 'model_id': f'm{idx}'}, out_402, self.root, now_ts=1000, invalidation_tier=_WRITE)
                self.assertEqual(inv_402['reason'], 'failure:402')
                self.assertIs(load_project_known_quota(self.root)[(f'r34_{idx}', f'm{idx}')]['quota_exhausted'], True)
                self.assertNotIn((f'r34_{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))

        # Timestamped error logs (INFO 10:20:30: HTTP 402) still seal properly!
        out_ts = _outcome(None, 1, '', 'INFO 10:20:30: HTTP 402 Payment Required\n', 50, False, True, None, 'idle', True, 0.1, {'output_mode': 'stdout'}, reply_p)
        inv_ts = _invalidate_evidence(disp_pol, {'pool': 'r34_5', 'model_id': 'm5'}, out_ts, self.root, now_ts=1000, invalidation_tier=_WRITE)
        self.assertEqual(inv_ts['reason'], 'failure:402')
        self.assertIs(load_project_known_quota(self.root)[('r34_5', 'm5')]['quota_exhausted'], True)

    def test_r35_tool_result_backticks_and_nested_data_error_402(self) -> None:
        from synodx.orchestration.mobile.mobile_executor_outcomes import _outcome
        from synodx.orchestration.mobile.mobile_task_executor import _invalidate_evidence
        from synodx.runtime.evidence.capability_evidence_policy import (
            resolve_evidence_policy, with_dispatch_evidence_defaults,
        )
        from synodx.storage.ledgers.store_project_capability_matrix import (
            load_project_known_quota, save_synced_project_matrix,
        )

        ro_tier = 'verified_readonly_invocation'
        cases = (
            # R35-1: Historical tool_result containing markdown code fences followed by terminal 402 in stdout mode!
            ('stdout', '{"type":"tool_result","content":"```python\\nx = 1\\n```"}\n{"type":"result","error":{"code":402}}'),
            # R35-2: Nested data.error 402 with exit 0 across all 4 modes!
            ('stdout', '{"type":"result","result":"request failed","data":{"error":{"code":402}}}'),
            ('jsonl_last_text', '{"type":"result","result":"request failed","data":{"error":{"code":402}}}'),
            ('json_response', '{"type":"result","result":"request failed","data":{"error":{"code":402}}}'),
            ('stream_json', '{"type":"result","result":"request failed","data":{"error":{"code":402}}}'),
        )
        save_synced_project_matrix(
            self.root, project_id='test-proj', config_digest='7' * 64,
            pools={f'r35_{i}': {'pool': f'r35_{i}', 'enabled': True} for i in range(len(cases))},
            models={f'r35_{i}:m{i}': {'pool': f'r35_{i}', 'model_id': f'm{i}', 'quota_exhausted': False}
                    for i in range(len(cases))},
            now_ts=900,
        )
        for idx in range(len(cases)):
            for tier in (_WRITE, ro_tier):
                record_evidence(self.root, pool=f'r35_{idx}', model=f'm{idx}', evidence_tier=tier,
                                now_ts=900, ttl_seconds=7200, sync_global=False)
        disp_pol, _ = with_dispatch_evidence_defaults(resolve_evidence_policy({}))
        reply_p = self.root / 'r35-empty.txt'
        reply_p.write_text('', encoding='utf-8')

        for idx, (mode, out_s) in enumerate(cases):
            with self.subTest(idx=idx, mode=mode):
                out_r = _outcome(None, 0, out_s, '', 50, False, True, None, 'idle', True, 0.1, {'output_mode': mode}, reply_p)
                self.assertFalse(out_r['ok'], out_r)
                inv_r = _invalidate_evidence(disp_pol, {'pool': f'r35_{idx}', 'model_id': f'm{idx}'}, out_r, self.root, now_ts=1000, invalidation_tier=_WRITE)
                self.assertEqual(inv_r['reason'], 'failure:402')
                self.assertIs(load_project_known_quota(self.root)[(f'r35_{idx}', f'm{idx}')]['quota_exhausted'], True)
                self.assertNotIn((f'r35_{idx}', f'm{idx}', ro_tier), read_valid_evidence(self.root, now_ts=1001))


if __name__ == '__main__':
    unittest.main()
