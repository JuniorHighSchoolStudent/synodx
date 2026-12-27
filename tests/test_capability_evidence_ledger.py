"""Tests for the persistent capability-evidence ledger, cache, and invalidation."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime.discovery import runtime_model_probe
from synodx.runtime.evidence.capability_evidence_catalog_cache import catalog_cache_path, load_catalog_cache, save_catalog_cache, specs_digest
from synodx.runtime.evidence.capability_evidence_ledger import RETEST_REASONS, evidence_fingerprint_changed, invalidate_from_outcome, is_hard_global_fault_reason, launch_failure_outcome, mark_stale, plan_retests, read_merged_evidence_rows, read_valid_evidence, record_evidence, renew_evidence_on_invocation
from synodx.runtime.evidence.capability_evidence_policy import CapabilityEvidencePolicyError, DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS, DEFAULT_DISPATCH_FAILURE_INVALIDATION, DEFAULT_STALE_HALF_OPEN_COOLDOWN_SEC, change_driven_reprobe_enabled, passive_renewal_enabled, resolve_effective_dispatch_ttl, resolve_effective_failure_invalidation, resolve_evidence_policy, stale_half_open_cooldown_sec, ttl_for_tier, with_dispatch_evidence_defaults
from synodx.runtime.evidence.capability_evidence_store import CapabilityEvidenceStoreError, _LockFile, evidence_store_path, global_evidence_store_path, load_evidence_records, load_global_evidence_records, update_evidence_records, update_global_evidence_records
from synodx.orchestration.mobile.mobile_task_executor import run_declarative_executor
from synodx.runtime.discovery.runtime_model_probe import probe_all_pools

_PY = sys.executable
_KEY = ('pool-a', 'model-x', 'verified_isolated_write')
_EXPLICIT_SEMANTIC_POLICY = {
    'capability_evidence_policy': {
        'failure_invalidation': {
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_semantic_error': True,
        },
    },
}


def _policy(**overrides):
    base = {'ttl_seconds': 600, 'refresh_sec': None,
            'failure_invalidation': None, 'family_keep_per_tier': None,
            'enforce_exec_le_audit': None}
    base.update(overrides)
    return base


def _failure_policy(codes=(), patterns=()):
    return _policy(failure_invalidation={
        'error_codes': list(codes), 'stderr_patterns': list(patterns)})


class EvidenceLedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_record_read_and_expiry(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=600, source='fresh')
        row = read_valid_evidence(self.root, now_ts=1500)
        self.assertEqual(set(row), {_KEY})
        self.assertEqual(row[_KEY]['recorded_at'], 1000)
        self.assertEqual(row[_KEY]['expires_at'], 1600)
        self.assertEqual(row[_KEY]['source'], 'fresh')
        self.assertEqual(row[_KEY]['status'], 'valid')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1600), {})
        planned = plan_retests(self.root, [_KEY], now_ts=1600)
        self.assertEqual([item['reason'] for item in planned], ['expired'])

    def test_ttl_unknown_never_counts_as_valid(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=None, source='fresh')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1001), {})
        planned = plan_retests(self.root, [_KEY], now_ts=1001)
        self.assertEqual([item['reason'] for item in planned], ['expiry_unknown'])

    def test_cached_source_is_persisted(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='observed_catalog', now_ts=1000,
                        ttl_seconds=600, source='cached')
        key = ('pool-a', 'model-x', 'observed_catalog')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1001)[key]['source'], 'cached')

    def test_mark_stale_invalidates_all_tiers(self):
        for tier in ('observed_catalog', 'verified_isolated_write'):
            record_evidence(self.root, pool='pool-a', model='model-x',
                            evidence_tier=tier, now_ts=1000, ttl_seconds=600)
        result = mark_stale(self.root, pool='pool-a', model='model-x',
                            reason='failure:exit_2', now_ts=1200)
        self.assertEqual(result['reason'], 'failure:exit_2')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1201), {})
        wanted = [('pool-a', 'model-x', tier)
                  for tier in ('observed_catalog', 'verified_isolated_write')]
        self.assertEqual({item['reason'] for item in
                          plan_retests(self.root, wanted, now_ts=1201)}, {'stale'})

    def test_plan_retests_reasons(self):
        wanted = [('pool-a', 'model-x', 'verified_isolated_write'),
                  ('pool-a', 'model-y', 'verified_readonly_invocation'),
                  ('pool-b', 'model-z', 'verified_isolated_write')]
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        self.assertEqual(plan_retests(self.root, wanted, now_ts=1100), [
            {'pool': 'pool-a', 'model': 'model-y',
             'evidence_tier': 'verified_readonly_invocation', 'reason': 'missing'},
            {'pool': 'pool-b', 'model': 'model-z',
             'evidence_tier': 'verified_isolated_write', 'reason': 'missing'}])
        refresh = plan_retests(self.root, [('pool-a', 'model-x', 'verified_isolated_write')],
                               now_ts=1600, policy={'refresh_sec': 500})
        self.assertEqual([item['reason'] for item in refresh], ['refresh_due'])
        forced = plan_retests(self.root, [('pool-a', 'model-x', 'verified_isolated_write')],
                              now_ts=1001, force=True)
        self.assertEqual([item['reason'] for item in forced], ['forced'])

    def test_corrupt_store_is_quarantined(self):
        path = evidence_store_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('not-json', encoding='utf-8')
        self.assertEqual(load_evidence_records(self.root), {})
        leftovers = [item.name for item in path.parent.iterdir()
                     if item.name.startswith('capability-evidence.json.corrupt-')]
        self.assertEqual(len(leftovers), 1)
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1,
                        ttl_seconds=60)
        self.assertEqual(len(read_valid_evidence(self.root, now_ts=2)), 1)

    def test_update_rejects_invalid_records(self):
        with self.assertRaises(CapabilityEvidenceStoreError):
            update_evidence_records(self.root, lambda records: {'pool': 'not-nested'})

    def test_stale_lock_takeover_survives_old_holder_exit(self):
        lock_path = self.root / 'ev.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        old = _LockFile(lock_path)
        old.__enter__()
        stale = time.time() - 120
        os.utime(lock_path, (stale, stale))
        fresh = _LockFile(lock_path)
        with fresh:
            old.__exit__(None, None, None)
            self.assertTrue(lock_path.exists(),
                            'old holder must not delete the new owner lock')
        self.assertFalse(lock_path.exists())

    def test_stale_takeover_aborts_when_token_replaced(self):
        lock_path = self.root / 'ev.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text('old-owner-token', encoding='utf-8')
        stale = time.time() - 120
        os.utime(lock_path, (stale, stale))
        calls = []

        def replacing_read(path):
            calls.append(path)
            if len(calls) == 1:
                return 'old-owner-token'
            path.write_text('new-owner-token', encoding='utf-8')
            return 'new-owner-token'

        with mock.patch('synodx.runtime.evidence.capability_evidence_store._read_lock_token',
                        side_effect=replacing_read):
            self.assertFalse(_LockFile(lock_path)._takeover_if_stale())
        self.assertEqual(lock_path.read_text(encoding='utf-8'), 'new-owner-token')

    def test_stale_takeover_aborts_when_lock_vanished(self):
        lock_path = self.root / 'ev.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text('old-owner-token', encoding='utf-8')
        stale = time.time() - 120
        os.utime(lock_path, (stale, stale))
        calls = []

        def vanishing_read(path):
            calls.append(path)
            if len(calls) == 1:
                return 'old-owner-token'
            path.unlink()
            return None

        with mock.patch('synodx.runtime.evidence.capability_evidence_store._read_lock_token',
                        side_effect=vanishing_read):
            self.assertFalse(_LockFile(lock_path)._takeover_if_stale())
        self.assertFalse(lock_path.exists())

    def test_lock_release_requires_matching_token(self):
        lock_path = self.root / 'ev.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = _LockFile(lock_path)
        with holder:
            lock_path.write_text('someone-else', encoding='utf-8')
        self.assertTrue(lock_path.exists(),
                        'release must not unlink a lock owned by another token')

    def test_policy_resolution_and_ttl(self):
        empty = resolve_evidence_policy({})
        self.assertIsNone(empty['ttl_seconds'])
        self.assertIsNone(empty['failure_invalidation'])
        self.assertIsNone(ttl_for_tier(empty, 'verified_isolated_write'))
        policy = resolve_evidence_policy({'capability_evidence_policy': {
            'ttl_seconds': {'verified_isolated_write': 3600},
            'refresh_sec': 300,
            'family_keep_per_tier': 2,
            'enforce_exec_le_audit': True,
        }})
        self.assertEqual(ttl_for_tier(policy, 'verified_isolated_write'), 3600)
        self.assertIsNone(ttl_for_tier(policy, 'observed_catalog'))
        self.assertEqual(policy['refresh_sec'], 300)
        with self.assertRaises(ValueError):
            resolve_evidence_policy({'capability_evidence_policy': {'unknown_field': 1}})
        with self.assertRaises(ValueError):
            resolve_evidence_policy({'capability_evidence_policy': {
                'ttl_seconds': {'bogus_tier': 60}}})

    def test_invalidate_from_outcome_matching(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        policy = _failure_policy(codes=['exit_2'], patterns=['quota exceeded'])
        untouched = {'ok': True, 'error_code': None, 'stderr': ''}
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=untouched,
            policy=policy, now_ts=1100))
        miss = {'ok': False, 'error_code': 'exit_3', 'stderr': 'other'}
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=miss,
            policy=policy, now_ts=1100))
        hit = {'ok': False, 'error_code': 'exit_2', 'stderr': 'x'}
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=hit,
            policy=policy, now_ts=1100)
        self.assertEqual(result['reason'], 'failure:exit_2')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1101), {})

    def test_invalidate_matches_full_stderr_not_excerpt(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        outcome = {'ok': False, 'error_code': 'exit_3',
                   'stderr': 'quota exceeded' + 'x' * 1200,
                   'stderr_excerpt': 'x' * 600}
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=outcome,
            policy=_failure_policy(patterns=['quota exceeded']), now_ts=1100)
        self.assertEqual(result['reason'], 'failure:quota exceeded')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1101), {})

    def test_invalidate_requires_identity_and_rules(self):
        no_rules = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x',
            outcome=launch_failure_outcome(), policy=_policy(), now_ts=1)
        self.assertIsNone(no_rules)
        unknown_pool = invalidate_from_outcome(
            self.root, pool='unknown', model='model-x',
            outcome=launch_failure_outcome(),
            policy=_failure_policy(codes=['executor_launch_failed']), now_ts=1)
        self.assertIsNone(unknown_pool)
        self.assertEqual(read_valid_evidence(self.root, now_ts=2), {})


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_load_specs_and_ttl(self):
        specs = [{'pool': 'p', 'source': {}, 'parse': {}}]
        self.assertTrue(save_catalog_cache(self.root, specs=specs,
                                           results={'p': {'status': 'ok'}}, now=1000.0))
        loaded = load_catalog_cache(self.root, specs=specs, ttl_sec=300, now=1100.0)
        self.assertEqual(loaded, {'p': {'status': 'ok'}})
        self.assertIsNone(load_catalog_cache(self.root, specs=specs, ttl_sec=300, now=1301.0))
        changed = [{'pool': 'p', 'source': {}, 'parse': {'kind': 'lines_regex'}}]
        self.assertIsNone(load_catalog_cache(self.root, specs=changed, ttl_sec=300, now=1100.0))
        self.assertNotEqual(specs_digest(specs), specs_digest(changed))

    def test_corrupt_cache_is_ignored(self):
        path = catalog_cache_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{bad', encoding='utf-8')
        self.assertIsNone(load_catalog_cache(self.root, specs=[], ttl_sec=300, now=1.0))

    def test_probe_all_pools_reuses_persistent_cache(self):
        folder = self.root / '.git' / 'synodx'
        folder.mkdir(parents=True)
        counter = self.root / 'hits.txt'
        code = (
            'from pathlib import Path; p = Path(%s); '
            'p.write_text((p.read_text(encoding="utf-8") if p.exists() else "") + "x", encoding="utf-8"); '
            'print("model: only-1")'
        ) % json.dumps(str(counter))
        payload = {'schema': 'model-probes/1', 'probes': [{
            'pool': 'cached', 'source': {'kind': 'command', 'argv': [_PY, '-c', code]},
            'parse': {'kind': 'lines_regex', 'pattern': r'model:\s+(\S+)'},
        }]}
        (folder / 'model-probes.json').write_text(json.dumps(payload), encoding='utf-8')
        try:
            runtime_model_probe._CACHE.clear()
            first = probe_all_pools(self.root, force=True)
            runtime_model_probe._CACHE.clear()
            second = probe_all_pools(self.root)
            self.assertEqual(counter.read_text(encoding='utf-8'), 'x')
            self.assertEqual(first, second)
            third = probe_all_pools(self.root, force=True)
            self.assertEqual(counter.read_text(encoding='utf-8'), 'xx')
            self.assertTrue(third['cached']['probed_at'] != first['cached']['probed_at'])
        finally:
            runtime_model_probe._CACHE.clear()


class ExecutorInvalidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write',
                        now_ts=int(time.time()), ttl_seconds=3600)

    def test_failed_run_marks_evidence_stale(self):
        self._seed()
        executor = {'pool': 'pool-a', 'model_id': 'model-x', 'modes': ['ask'],
                    'argv_template': [_PY, '-c',
                                       'import sys; sys.stderr.write("quota exceeded"); sys.exit(2)']}
        policy = _failure_policy(patterns=['quota exceeded'])
        outcome = run_declarative_executor(executor, 'do work', self.root,
                                           evidence_policy=policy)
        self.assertFalse(outcome['ok'])
        self.assertEqual(outcome['error_code'], 'exit_2')
        self.assertIn('stderr_excerpt', outcome)
        self.assertEqual(read_valid_evidence(self.root, now_ts=int(time.time()) + 1), {})
        planned = plan_retests(self.root, [_KEY], now_ts=int(time.time()) + 1)
        self.assertEqual([item['reason'] for item in planned], ['stale'])

    def test_pattern_early_in_long_stderr_still_invalidates(self):
        self._seed()
        executor = {'pool': 'pool-a', 'model_id': 'model-x', 'modes': ['ask'],
                    'argv_template': [_PY, '-c',
                                       'import sys; sys.stderr.write("quota exceeded" + "x" * 1200); sys.exit(2)']}
        outcome = run_declarative_executor(
            executor, 'do work', self.root,
            evidence_policy=_failure_policy(patterns=['quota exceeded']))
        self.assertFalse(outcome['ok'])
        self.assertNotIn('quota exceeded', outcome['stderr_excerpt'])
        self.assertIn('quota exceeded', outcome['stderr'])
        self.assertEqual(read_valid_evidence(self.root, now_ts=int(time.time()) + 1), {})

    def test_successful_run_keeps_evidence(self):
        self._seed()
        executor = {'pool': 'pool-a', 'model_id': 'model-x', 'modes': ['ask'],
                    'argv_template': [_PY, '-c', 'print("all done")']}
        outcome = run_declarative_executor(executor, 'do work', self.root,
                                           evidence_policy=_failure_policy(patterns=['quota exceeded']))
        self.assertTrue(outcome['ok'])
        self.assertEqual(outcome['error_code'], None)
        self.assertEqual(len(read_valid_evidence(self.root, now_ts=int(time.time()) + 1)), 1)

    def test_launch_failure_marks_stale_and_reraises(self):
        self._seed()
        executor = {'pool': 'pool-a', 'model_id': 'model-x', 'modes': ['ask'],
                    'argv_template': ['no-such-executable-xyz coop']}
        with self.assertRaises(OSError):
            run_declarative_executor(executor, 'do work', self.root,
                                     evidence_policy=_failure_policy(
                                         codes=['executor_launch_failed']))
        self.assertEqual(read_valid_evidence(self.root, now_ts=int(time.time()) + 1), {})

    def test_no_policy_keeps_semantics(self):
        self._seed()
        executor = {'pool': 'pool-a', 'model_id': 'model-x', 'modes': ['ask'],
                    'argv_template': [_PY, '-c',
                                       'import sys; sys.stderr.write("quota exceeded"); sys.exit(2)']}
        outcome = run_declarative_executor(executor, 'do work', self.root)
        self.assertFalse(outcome['ok'])
        self.assertEqual(len(read_valid_evidence(self.root, now_ts=int(time.time()) + 1)), 1)


class GlobalEvidenceSharingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.home = base / 'home'
        self.home.mkdir()
        self.repo_a = base / 'repo-a'
        self.repo_b = base / 'repo-b'
        self.non_git = base / 'non-git'
        for folder in (self.repo_a / '.git', self.repo_b / '.git', self.non_git):
            folder.mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {
            'HOME': str(self.home),
            'USERPROFILE': str(self.home),
        })
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_readonly_evidence_shared_across_git_repos(self):
        key = ('pool-a', 'model-x', 'verified_readonly_invocation')
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=1000, ttl_seconds=600)
        self.assertTrue(global_evidence_store_path(self.home).is_file())
        valid = read_valid_evidence(self.repo_b, now_ts=1100)
        self.assertEqual(set(valid), {key})
        self.assertEqual(valid[key]['recorded_at'], 1000)
        self.assertEqual(plan_retests(self.repo_b, [key], now_ts=1100), [])

    def test_isolated_write_not_shared_across_git_repos(self):
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write',
                        now_ts=1000, ttl_seconds=600)
        self.assertEqual(set(read_valid_evidence(self.repo_a, now_ts=1100)), {_KEY})
        self.assertEqual(read_valid_evidence(self.repo_b, now_ts=1100), {})
        planned = plan_retests(self.repo_b, [_KEY], now_ts=1100)
        self.assertEqual([item['reason'] for item in planned], ['missing'])
        self.assertFalse(global_evidence_store_path(self.home).is_file())

        def inject_write(records):
            records.setdefault('pool-a', {}).setdefault('model-x', {})[
                'verified_isolated_write'] = {
                'recorded_at': 1000, 'expires_at': 1600, 'source': 'fresh',
                'status': 'valid', 'failure_reason': None,
            }
            return records

        update_global_evidence_records(inject_write)
        self.assertEqual(read_valid_evidence(self.repo_b, now_ts=1100), {})

    def test_mark_stale_invalidates_sibling_repo_fail_closed(self):
        key = ('pool-a', 'model-x', 'verified_readonly_invocation')
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=1000, ttl_seconds=600)
        record_evidence(self.repo_b, pool='pool-a', model='model-x',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=1000, ttl_seconds=600, sync_global=False)
        mark_stale(self.repo_a, pool='pool-a', model='model-x',
                   reason='failure:exit_2', now_ts=1000)
        self.assertEqual(read_valid_evidence(self.repo_b, now_ts=1001), {})
        planned = plan_retests(self.repo_b, [key], now_ts=1001)
        self.assertEqual([item['reason'] for item in planned], ['stale'])
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=1200, ttl_seconds=600)
        valid = read_valid_evidence(self.repo_b, now_ts=1201)
        self.assertEqual(set(valid), {key})
        self.assertEqual(valid[key]['recorded_at'], 1200)

    def test_non_git_and_local_override_ignore_global_store(self):
        key = ('pool-a', 'model-x', 'verified_readonly_invocation')
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=1000, ttl_seconds=600)
        self.assertEqual(read_valid_evidence(self.non_git, now_ts=1100), {})
        record_evidence(self.non_git, pool='pool-b', model='model-y',
                        evidence_tier='verified_readonly_invocation',
                        now_ts=1000, ttl_seconds=600)
        self.assertEqual(set(read_valid_evidence(self.repo_b, now_ts=1100)), {key})
        mark_stale(self.non_git, pool='pool-a', model='model-x',
                   reason='failure:exit_2', now_ts=1200)
        self.assertEqual(set(read_valid_evidence(self.repo_b, now_ts=1201)), {key})

        override = self.repo_b / '.git' / 'synodx'
        override.mkdir(parents=True)
        (override / 'model-probes.json').write_text(
            json.dumps({'schema': 'model-probes/1', 'probes': []}), encoding='utf-8')
        self.assertEqual(read_valid_evidence(self.repo_b, now_ts=1201), {})


class MonotonicEvidenceWriteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _run_tombstone_scenario(self, *, seed_global: bool) -> None:
        base = Path(self._tmp.name) / ('seeded' if seed_global else 'empty')
        home = base / 'home'
        home.mkdir(parents=True)
        repos = {}
        for name in ('repo_a', 'repo_b', 'repo_c'):
            (base / name / '.git').mkdir(parents=True)
            repos[name] = base / name
        tier = 'verified_readonly_invocation'
        key = ('p', 'm', tier)
        with mock.patch.dict(os.environ, {
                'HOME': str(home), 'USERPROFILE': str(home)}):
            if seed_global:
                record_evidence(repos['repo_a'], pool='p', model='m',
                                evidence_tier=tier, now_ts=100,
                                ttl_seconds=600)
            mark_stale(repos['repo_a'], pool='p', model='m',
                       reason='timeout', now_ts=120)
            record_evidence(repos['repo_b'], pool='p', model='m',
                            evidence_tier=tier, now_ts=110,
                            ttl_seconds=600)
            self.assertEqual(
                read_valid_evidence(repos['repo_c'], now_ts=125), {})
            planned = plan_retests(repos['repo_c'], [key], now_ts=125)
            self.assertEqual([item['reason'] for item in planned], ['stale'])
            record_evidence(repos['repo_b'], pool='p', model='m',
                            evidence_tier=tier, now_ts=130,
                            ttl_seconds=600)
            valid = read_valid_evidence(repos['repo_c'], now_ts=131)
            self.assertEqual(set(valid), {key})
            self.assertEqual(valid[key]['status'], 'valid')
            self.assertEqual(
                plan_retests(repos['repo_c'], [key], now_ts=131), [])

    def test_stale_tombstone_blocks_late_probe_with_prior_global_row(self):
        self._run_tombstone_scenario(seed_global=True)

    def test_stale_tombstone_blocks_late_probe_with_empty_global_store(self):
        self._run_tombstone_scenario(seed_global=False)

    def _assert_late_write_probe_blocked(self, *, seed_readonly: bool) -> None:
        base = Path(self._tmp.name) / ('readonly' if seed_readonly else 'empty-local')
        home = base / 'home'
        home.mkdir(parents=True)
        repo_a = base / 'repo_a'
        (repo_a / '.git').mkdir(parents=True)
        write_key = ('p', 'm', 'verified_isolated_write')
        with mock.patch.dict(os.environ, {
                'HOME': str(home), 'USERPROFILE': str(home)}):
            if seed_readonly:
                record_evidence(repo_a, pool='p', model='m',
                                evidence_tier='verified_readonly_invocation',
                                now_ts=100, ttl_seconds=600)
            mark_stale(repo_a, pool='p', model='m',
                       reason='timeout', now_ts=120)
            record_evidence(repo_a, pool='p', model='m',
                            evidence_tier='verified_isolated_write',
                            now_ts=105, ttl_seconds=600)
            self.assertEqual(read_valid_evidence(repo_a, now_ts=125), {})
            planned = plan_retests(repo_a, [write_key], now_ts=125)
            self.assertEqual([item['reason'] for item in planned], ['stale'])
            local_row = load_evidence_records(repo_a)['p']['m'][
                'verified_isolated_write']
            self.assertEqual(local_row['status'], 'stale')
            self.assertEqual(local_row['stale_marked_at'], 120)
            global_tiers = load_global_evidence_records(home).get(
                'p', {}).get('m', {})
            self.assertNotIn('verified_isolated_write', global_tiers)

    def test_empty_ledger_blocks_late_write_probe_without_global_write_entry(self):
        self._assert_late_write_probe_blocked(seed_readonly=False)

    def test_readonly_only_ledger_blocks_late_write_probe_without_global_entry(self):
        self._assert_late_write_probe_blocked(seed_readonly=True)


class DispatchPolicyHelperTests(unittest.TestCase):
    def test_resolve_evidence_policy_new_fields_and_failure_booleans(self):
        empty = resolve_evidence_policy({})
        self.assertIsNone(empty['passive_renewal'])
        self.assertIsNone(empty['change_driven_reprobe'])
        self.assertIsNone(empty['failure_invalidation'])
        self.assertIsNone(resolve_evidence_policy(None)['passive_renewal'])
        policy = resolve_evidence_policy({'capability_evidence_policy': {
            'passive_renewal': False,
            'change_driven_reprobe': True,
            'failure_invalidation': {
                'error_codes': ['executor_timeout'],
                'stderr_patterns': ['401'],
                'case_insensitive': True,
                'invalidate_on_nonzero_exit': False,
                'invalidate_on_semantic_error': True,
            }}})
        self.assertIs(policy['passive_renewal'], False)
        self.assertIs(policy['change_driven_reprobe'], True)
        self.assertEqual(policy['failure_invalidation'], {
            'error_codes': ('executor_timeout',),
            'stderr_patterns': ('401',),
            'case_insensitive': True,
            'invalidate_on_nonzero_exit': False,
            'invalidate_on_semantic_error': True,
        })
        minimal = resolve_evidence_policy({'capability_evidence_policy': {
            'failure_invalidation': {'case_insensitive': None}}})
        self.assertEqual(minimal['failure_invalidation'], {
            'error_codes': (), 'stderr_patterns': ()})

    def test_resolve_evidence_policy_rejects_invalid_new_fields(self):
        invalid_policies = (
            {'passive_renewal': 'yes'},
            {'passive_renewal': 1},
            {'change_driven_reprobe': 0},
            {'change_driven_reprobe': 'true'},
            {'failure_invalidation': {'unknown_rule': True}},
            {'failure_invalidation': {'case_insensitive': 'yes'}},
            {'failure_invalidation': {'invalidate_on_nonzero_exit': 1}},
            {'failure_invalidation': {'invalidate_on_semantic_error': 1}},
        )
        for raw in invalid_policies:
            with self.subTest(raw=raw):
                with self.assertRaises(CapabilityEvidencePolicyError) as caught:
                    resolve_evidence_policy({'capability_evidence_policy': raw})
                self.assertEqual(caught.exception.code, 'evidence_policy_invalid')

    def test_dispatch_ttl_resolution_sources(self):
        self.assertEqual(DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS, 604800)
        tier = 'verified_isolated_write'
        self.assertEqual(resolve_effective_dispatch_ttl(120, None, tier),
                         (120, 'cli_arg'))
        self.assertEqual(resolve_effective_dispatch_ttl(
            None, {'ttl_seconds': 300}, tier), (300, 'config'))
        self.assertEqual(resolve_effective_dispatch_ttl(
            None, {'ttl_seconds': {tier: 400}}, tier), (400, 'config'))
        self.assertEqual(resolve_effective_dispatch_ttl(
            None, {'ttl_seconds': {'verified_readonly_invocation': 400}},
            tier), (604800, 'config_with_default_fallback'))
        self.assertEqual(resolve_effective_dispatch_ttl(
            None, {'ttl_seconds': {}}, tier),
            (604800, 'config_with_default_fallback'))
        self.assertEqual(resolve_effective_dispatch_ttl(None, None, tier),
                         (604800, 'dispatch_default'))
        for bad in (0, -1, True, '60', 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as caught:
                    resolve_effective_dispatch_ttl(bad, None, tier)
                self.assertEqual(str(caught.exception), 'evidence_ttl_seconds_invalid')

    def test_effective_failure_invalidation_and_toggle_helpers(self):
        rules, source = resolve_effective_failure_invalidation(None)
        self.assertEqual(source, 'dispatch_default')
        self.assertEqual(rules, DEFAULT_DISPATCH_FAILURE_INVALIDATION)
        self.assertIsNot(rules, DEFAULT_DISPATCH_FAILURE_INVALIDATION)
        configured = {'failure_invalidation': {
            'error_codes': ('x',), 'stderr_patterns': ()}}
        rules, source = resolve_effective_failure_invalidation(configured)
        self.assertEqual(source, 'config')
        self.assertEqual(rules, {'error_codes': ('x',), 'stderr_patterns': ()})
        self.assertEqual(passive_renewal_enabled(None), (True, 'dispatch_default'))
        self.assertEqual(passive_renewal_enabled({}), (True, 'dispatch_default'))
        self.assertEqual(passive_renewal_enabled({'passive_renewal': False}),
                         (False, 'config'))
        self.assertEqual(passive_renewal_enabled({'passive_renewal': 0}),
                         (True, 'dispatch_default'))
        self.assertEqual(change_driven_reprobe_enabled(None),
                         (True, 'dispatch_default'))
        self.assertEqual(
            change_driven_reprobe_enabled({'change_driven_reprobe': False}),
            (False, 'config'))
        self.assertEqual(
            change_driven_reprobe_enabled({'change_driven_reprobe': 'no'}),
            (True, 'dispatch_default'))

    def test_with_dispatch_evidence_defaults_sources_and_fallbacks(self):
        effective, meta = with_dispatch_evidence_defaults(None)
        self.assertEqual(effective['ttl_seconds'], 604800)
        self.assertEqual(meta, {
            'ttl_source': 'dispatch_default',
            'effective_ttl_seconds': 604800,
            'failure_invalidation_source': 'dispatch_default',
            'passive_renewal_source': 'dispatch_default',
            'change_driven_reprobe_source': 'dispatch_default',
        })
        self.assertEqual(effective['failure_invalidation'],
                         DEFAULT_DISPATCH_FAILURE_INVALIDATION)
        self.assertIs(effective['passive_renewal'], True)
        self.assertIs(effective['change_driven_reprobe'], True)
        effective, meta = with_dispatch_evidence_defaults(
            {'ttl_seconds': 500, 'passive_renewal': False}, cli_ttl_seconds=999)
        self.assertEqual(effective['ttl_seconds'], 999)
        self.assertEqual(meta['ttl_source'], 'cli_arg')
        self.assertEqual(meta['effective_ttl_seconds'], 999)
        self.assertEqual(meta['passive_renewal_source'], 'config')
        self.assertIs(effective['passive_renewal'], False)
        effective, meta = with_dispatch_evidence_defaults(
            {'ttl_seconds': {'verified_isolated_write': 300},
             'failure_invalidation': {'error_codes': ('launch',),
                                      'stderr_patterns': ()},
             'change_driven_reprobe': False})
        self.assertEqual(meta['ttl_source'], 'config_with_default_fallback')
        self.assertEqual(effective['ttl_seconds'], {
            'verified_isolated_write': 300,
            'verified_readonly_invocation': 604800})
        self.assertEqual(meta['effective_ttl_seconds'], effective['ttl_seconds'])
        self.assertEqual(meta['failure_invalidation_source'], 'config')
        self.assertEqual(meta['change_driven_reprobe_source'], 'config')
        self.assertIs(effective['change_driven_reprobe'], False)
        self.assertEqual(meta['passive_renewal_source'], 'dispatch_default')
        effective, meta = with_dispatch_evidence_defaults({'ttl_seconds': 700})
        self.assertEqual(meta['ttl_source'], 'config')
        self.assertEqual(meta['effective_ttl_seconds'], 700)
        effective, meta = with_dispatch_evidence_defaults(
            {'ttl_seconds': {'verified_isolated_write': 300,
                             'verified_readonly_invocation': 600}})
        self.assertEqual(meta['ttl_source'], 'config')
        with self.assertRaises(ValueError) as caught:
            with_dispatch_evidence_defaults({}, cli_ttl_seconds=0)
        self.assertEqual(str(caught.exception), 'evidence_ttl_seconds_invalid')


class EvidenceRenewalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_record_evidence_optional_metadata_and_validation(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=600, executor_fingerprint=' fp-1 ',
                        evidence_origin='probe', last_invoked_at=90)
        row = read_valid_evidence(self.root, now_ts=101)[_KEY]
        self.assertEqual(row['executor_fingerprint'], 'fp-1')
        self.assertEqual(row['evidence_origin'], 'probe')
        self.assertEqual(row['last_invoked_at'], 90)
        key2 = ('pool-a', 'model-y', 'verified_isolated_write')
        record_evidence(self.root, pool='pool-a', model='model-y',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=600)
        minimal = read_valid_evidence(self.root, now_ts=101)[key2]
        self.assertNotIn('executor_fingerprint', minimal)
        self.assertNotIn('evidence_origin', minimal)
        self.assertNotIn('last_invoked_at', minimal)
        cases = (
            ({'executor_fingerprint': '   '}, 'executor_fingerprint_invalid'),
            ({'executor_fingerprint': 123}, 'executor_fingerprint_invalid'),
            ({'evidence_origin': 'guessed'}, 'evidence_origin_invalid'),
            ({'evidence_origin': 1}, 'evidence_origin_invalid'),
            ({'last_invoked_at': '90'}, 'last_invoked_at_invalid'),
            ({'last_invoked_at': True}, 'last_invoked_at_invalid'),
        )
        for extra, code in cases:
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError) as caught:
                    record_evidence(self.root, pool='pool-a', model='model-z',
                                    evidence_tier='verified_isolated_write',
                                    now_ts=100, ttl_seconds=600, **extra)
                self.assertEqual(str(caught.exception), code)

    def test_renew_basic_and_row_shape(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=600)
        result = renew_evidence_on_invocation(
            self.root, pool='pool-a', model='model-x',
            evidence_tier='verified_isolated_write', now_ts=130,
            ttl_seconds=600, invoked_at=110, executor_fingerprint=' fp-new ')
        self.assertTrue(result['renewed'])
        self.assertEqual(result['reason'], 'real_invocation_ok')
        self.assertEqual(result['recorded_at'], 130)
        self.assertEqual(result['expires_at'], 730)
        self.assertEqual(result['last_invoked_at'], 130)
        self.assertEqual(result['executor_fingerprint'], 'fp-new')
        row = read_valid_evidence(self.root, now_ts=131)[_KEY]
        self.assertEqual(row['recorded_at'], 130)
        self.assertEqual(row['expires_at'], 730)
        self.assertEqual(row['source'], 'fresh')
        self.assertEqual(row['status'], 'valid')
        self.assertIsNone(row['failure_reason'])
        self.assertEqual(row['evidence_origin'], 'real_invocation')
        self.assertEqual(row['last_invoked_at'], 130)
        self.assertEqual(row['executor_fingerprint'], 'fp-new')

    def test_renew_monotonic_expiry_and_fingerprint_mismatch(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=10000, executor_fingerprint='fp-1')
        result = renew_evidence_on_invocation(
            self.root, pool='pool-a', model='model-x',
            evidence_tier='verified_isolated_write', now_ts=130,
            ttl_seconds=600, invoked_at=110, executor_fingerprint='fp-1')
        self.assertTrue(result['renewed'])
        self.assertEqual(result['expires_at'], 10100)
        row = read_valid_evidence(self.root, now_ts=131)[_KEY]
        self.assertEqual(row['expires_at'], 10100)
        self.assertEqual(row['recorded_at'], 130)
        result = renew_evidence_on_invocation(
            self.root, pool='pool-a', model='model-x',
            evidence_tier='verified_isolated_write', now_ts=140,
            ttl_seconds=600, invoked_at=135, executor_fingerprint='fp-2')
        self.assertEqual(result['expires_at'], 740)
        row = read_valid_evidence(self.root, now_ts=141)[_KEY]
        self.assertEqual(row['executor_fingerprint'], 'fp-2')
        self.assertEqual(row['expires_at'], 740)

    def test_renew_guarded_by_newer_local_stale(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=600)
        mark_stale(self.root, pool='pool-a', model='model-x',
                   reason='failure:exit_2', now_ts=120)
        result = renew_evidence_on_invocation(
            self.root, pool='pool-a', model='model-x',
            evidence_tier='verified_isolated_write', now_ts=130,
            ttl_seconds=600, invoked_at=110)
        self.assertFalse(result['renewed'])
        self.assertEqual(result['reason'], 'guarded_by_newer_stale')
        self.assertEqual(read_valid_evidence(self.root, now_ts=131), {})
        planned = plan_retests(self.root, [_KEY], now_ts=131)
        self.assertEqual([item['reason'] for item in planned], ['stale'])
        result = renew_evidence_on_invocation(
            self.root, pool='pool-a', model='model-x',
            evidence_tier='verified_isolated_write', now_ts=130,
            ttl_seconds=600, invoked_at=125)
        self.assertTrue(result['renewed'])
        self.assertEqual(result['reason'], 'real_invocation_ok')
        mark_stale(self.root, pool='pool-a', model='model-x',
                   reason='failure:exit_2', now_ts=200)
        same_ts = renew_evidence_on_invocation(
            self.root, pool='pool-a', model='model-x',
            evidence_tier='verified_isolated_write', now_ts=200,
            ttl_seconds=600)
        self.assertFalse(same_ts['renewed'])
        self.assertEqual(same_ts['reason'], 'guarded_by_newer_stale')

    def test_renew_validation_errors(self):
        base = {'project_root': self.root, 'pool': 'pool-a', 'model': 'model-x',
                'evidence_tier': 'verified_isolated_write', 'now_ts': 130,
                'ttl_seconds': 600}
        cases = (
            ({'pool': 'unknown'}, 'pool_invalid'),
            ({'model': '   '}, 'model_invalid'),
            ({'evidence_tier': 'bogus'}, 'evidence_tier_invalid'),
            ({'now_ts': True}, 'now_ts_invalid'),
            ({'now_ts': '1'}, 'now_ts_invalid'),
            ({'ttl_seconds': 0}, 'ttl_seconds_invalid'),
            ({'ttl_seconds': True}, 'ttl_seconds_invalid'),
            ({'invoked_at': 200}, 'invoked_at_invalid'),
            ({'invoked_at': '100'}, 'invoked_at_invalid'),
            ({'executor_fingerprint': '  '}, 'executor_fingerprint_invalid'),
            ({'executor_fingerprint': 7}, 'executor_fingerprint_invalid'),
        )
        for extra, code in cases:
            overrides = {**base, **extra}
            root = overrides.pop('project_root')
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError) as caught:
                    renew_evidence_on_invocation(root, **overrides)
                self.assertEqual(str(caught.exception), code)

    def test_expected_fingerprints_filters_and_config_changed_reason(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=600, executor_fingerprint='fp-old')
        expected = {('pool-a', 'model-x'): 'fp-new'}
        self.assertEqual(read_valid_evidence(
            self.root, now_ts=101, expected_fingerprints=expected), {})
        self.assertEqual(read_valid_evidence(
            self.root, now_ts=101, expected_fingerprints={
                ('pool-a', 'model-x', 'verified_isolated_write'): 'fp-new'}), {})
        self.assertEqual(read_valid_evidence(
            self.root, now_ts=101, expected_fingerprints={
                'pool-a': {'model-x': 'fp-new'}}), {})
        self.assertIn(_KEY, read_valid_evidence(
            self.root, now_ts=101,
            expected_fingerprints={('pool-a', 'model-x'): ' fp-old '}))
        planned = plan_retests(self.root, [_KEY], now_ts=101,
                               expected_fingerprints=expected)
        self.assertEqual([item['reason'] for item in planned], ['config_changed'])
        self.assertIn('config_changed', RETEST_REASONS)
        self.assertEqual(plan_retests(
            self.root, [_KEY], now_ts=101, expected_fingerprints={
                ('pool-a', 'model-x', 'verified_isolated_write'): 'fp-old'}), [])

    def test_expected_fingerprints_legacy_rows_and_reason_priority(self):
        legacy_key = ('pool-a', 'model-legacy', 'verified_isolated_write')
        record_evidence(self.root, pool='pool-a', model='model-legacy',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=600)
        expected = {('pool-a', 'model-legacy'): 'fp-new'}
        self.assertIn(legacy_key, read_valid_evidence(
            self.root, now_ts=101, expected_fingerprints=expected))
        self.assertEqual(plan_retests(
            self.root, [legacy_key], now_ts=101,
            expected_fingerprints=expected), [])
        stale_key = ('pool-a', 'model-stale', 'verified_isolated_write')
        record_evidence(self.root, pool='pool-a', model='model-stale',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=600, executor_fingerprint='fp-old')
        mark_stale(self.root, pool='pool-a', model='model-stale',
                   reason='failure:exit_2', now_ts=110)
        planned = plan_retests(
            self.root, [stale_key], now_ts=111,
            expected_fingerprints={('pool-a', 'model-stale'): 'fp-new'})
        self.assertEqual([item['reason'] for item in planned], ['stale'])
        expired_key = ('pool-a', 'model-expired', 'verified_isolated_write')
        record_evidence(self.root, pool='pool-a', model='model-expired',
                        evidence_tier='verified_isolated_write', now_ts=100,
                        ttl_seconds=10, executor_fingerprint='fp-old')
        planned = plan_retests(
            self.root, [expired_key], now_ts=200,
            expected_fingerprints={('pool-a', 'model-expired'): 'fp-new'})
        self.assertEqual([item['reason'] for item in planned], ['config_changed'])


class GlobalRenewalBarrierTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.home = base / 'home'
        self.home.mkdir()
        self.repo_a = base / 'repo-a'
        self.repo_b = base / 'repo-b'
        self.repo_c = base / 'repo-c'
        for folder in (self.repo_a / '.git', self.repo_b / '.git',
                       self.repo_c / '.git'):
            folder.mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {
            'HOME': str(self.home), 'USERPROFILE': str(self.home)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_cross_repo_newer_global_stale_blocks_late_renewal(self):
        tier = 'verified_readonly_invocation'
        key = ('pool-a', 'model-x', tier)
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier=tier, now_ts=100, ttl_seconds=600)
        mark_stale(self.repo_b, pool='pool-a', model='model-x',
                   reason='failure:exit_2', now_ts=120)
        result = renew_evidence_on_invocation(
            self.repo_a, pool='pool-a', model='model-x', evidence_tier=tier,
            now_ts=130, ttl_seconds=600, invoked_at=110)
        self.assertFalse(result['renewed'])
        self.assertEqual(result['reason'], 'guarded_by_newer_stale')
        global_row = load_global_evidence_records(self.home)['pool-a']['model-x'][tier]
        self.assertEqual(global_row['status'], 'stale')
        self.assertEqual(global_row['recorded_at'], 100)
        self.assertEqual(global_row['stale_marked_at'], 120)
        local_row = load_evidence_records(self.repo_a)['pool-a']['model-x'][tier]
        self.assertEqual(local_row['status'], 'stale')
        self.assertEqual(local_row['stale_marked_at'], 120)
        self.assertEqual(read_valid_evidence(self.repo_a, now_ts=131), {})
        self.assertEqual(read_valid_evidence(self.repo_c, now_ts=131), {})
        for repo in (self.repo_a, self.repo_c):
            self.assertEqual(plan_retests(repo, [key], now_ts=131), [
                {'pool': 'pool-a', 'model': 'model-x',
                 'evidence_tier': tier, 'reason': 'stale'}])

    def test_local_write_oserror_propagates_without_touching_global(self):
        tier = 'verified_readonly_invocation'
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier=tier, now_ts=100, ttl_seconds=600)
        global_path = global_evidence_store_path(self.home)
        before = global_path.read_bytes()
        with mock.patch(
                'synodx.runtime.evidence.capability_evidence_ledger.update_evidence_records',
                side_effect=OSError('disk full')) as patched:
            with self.assertRaises(OSError) as caught:
                renew_evidence_on_invocation(
                    self.repo_a, pool='pool-a', model='model-x',
                    evidence_tier=tier, now_ts=130, ttl_seconds=600,
                    invoked_at=110)
        self.assertEqual(str(caught.exception), 'disk full')
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(global_path.read_bytes(), before)
        global_row = load_global_evidence_records(self.home)['pool-a']['model-x'][tier]
        self.assertEqual(global_row['status'], 'valid')
        self.assertEqual(global_row['recorded_at'], 100)
        self.assertEqual(global_row['expires_at'], 700)

    def test_same_repo_local_stale_guard_skips_global_write(self):
        tier = 'verified_readonly_invocation'
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier=tier, now_ts=100, ttl_seconds=600)
        mark_stale(self.repo_a, pool='pool-a', model='model-x',
                   reason='failure:exit_2', now_ts=120, sync_global=False)
        result = renew_evidence_on_invocation(
            self.repo_a, pool='pool-a', model='model-x', evidence_tier=tier,
            now_ts=130, ttl_seconds=600, invoked_at=110)
        self.assertFalse(result['renewed'])
        self.assertEqual(result['reason'], 'guarded_by_newer_stale')
        global_row = load_global_evidence_records(self.home)['pool-a']['model-x'][tier]
        self.assertEqual(global_row['status'], 'valid')
        self.assertEqual(global_row['recorded_at'], 100)
        self.assertEqual(read_valid_evidence(self.repo_a, now_ts=131), {})

    def test_global_shared_renewal_propagates_to_sibling_repo(self):
        tier = 'verified_readonly_invocation'
        key = ('pool-a', 'model-x', tier)
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier=tier, now_ts=100, ttl_seconds=600)
        result = renew_evidence_on_invocation(
            self.repo_a, pool='pool-a', model='model-x', evidence_tier=tier,
            now_ts=130, ttl_seconds=600, invoked_at=125)
        self.assertTrue(result['renewed'])
        valid = read_valid_evidence(self.repo_b, now_ts=131)
        self.assertEqual(valid[key]['recorded_at'], 130)
        self.assertEqual(valid[key]['expires_at'], 730)
        self.assertEqual(valid[key]['evidence_origin'], 'real_invocation')

    def _assert_interleaved_local_stale_compensates_global(self, stale_ts: int):
        tier = 'verified_readonly_invocation'
        key = ('pool-a', 'model-x', tier)
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier=tier, now_ts=100, ttl_seconds=600)
        from synodx.runtime.evidence import capability_evidence_ledger as ledger
        real_renew_store = ledger._renew_store
        calls = []

        def wrapped(update_fn, *args, **kwargs):
            result = real_renew_store(update_fn, *args, **kwargs)
            calls.append(update_fn)
            if len(calls) == 1:
                mark_stale(self.repo_a, pool='pool-a', model='model-x',
                           reason='failure:exit_2', now_ts=stale_ts,
                           sync_global=False)
            return result

        with mock.patch.object(ledger, '_renew_store', side_effect=wrapped):
            result = renew_evidence_on_invocation(
                self.repo_a, pool='pool-a', model='model-x', evidence_tier=tier,
                now_ts=130, ttl_seconds=600, invoked_at=110)
        self.assertEqual(len(calls), 2)
        self.assertFalse(result['renewed'])
        self.assertEqual(result['reason'], 'guarded_by_newer_stale')
        self.assertEqual(read_valid_evidence(self.repo_a, now_ts=131), {})
        self.assertEqual(read_valid_evidence(self.repo_b, now_ts=131), {})
        for repo in (self.repo_a, self.repo_b):
            self.assertEqual(plan_retests(repo, [key], now_ts=131), [
                {'pool': 'pool-a', 'model': 'model-x',
                 'evidence_tier': tier, 'reason': 'stale'}])
        record_evidence(self.repo_b, pool='pool-a', model='model-x',
                        evidence_tier=tier, now_ts=135, ttl_seconds=600)
        for repo in (self.repo_a, self.repo_b):
            valid = read_valid_evidence(repo, now_ts=136)
            self.assertEqual(valid[key]['recorded_at'], 135)

    def test_interleaved_local_stale_129_compensates_global_renewal(self):
        self._assert_interleaved_local_stale_compensates_global(129)

    def test_interleaved_local_stale_120_compensates_global_renewal(self):
        self._assert_interleaved_local_stale_compensates_global(120)

    def test_isolated_write_renewal_stays_local_without_global_store(self):
        tier = 'verified_isolated_write'
        key = ('pool-a', 'model-x', tier)
        record_evidence(self.repo_a, pool='pool-a', model='model-x',
                        evidence_tier=tier, now_ts=100, ttl_seconds=600)
        self.assertFalse(global_evidence_store_path(self.home).is_file())
        result = renew_evidence_on_invocation(
            self.repo_a, pool='pool-a', model='model-x', evidence_tier=tier,
            now_ts=130, ttl_seconds=600, invoked_at=110)
        self.assertTrue(result['renewed'])
        self.assertEqual(result['reason'], 'real_invocation_ok')
        self.assertFalse(global_evidence_store_path(self.home).is_file())
        valid = read_valid_evidence(self.repo_a, now_ts=131)
        self.assertEqual(valid[key]['recorded_at'], 130)
        self.assertEqual(read_valid_evidence(self.repo_b, now_ts=131), {})


class ExtendedInvalidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_cancelled_outcomes_never_invalidate(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        policy = _policy(failure_invalidation={
            'error_codes': ['cancelled_by_user', 'executor_timeout'],
            'stderr_patterns': ['unauthorized'],
            'case_insensitive': True,
            'invalidate_on_nonzero_exit': True,
            'invalidate_on_semantic_error': True,
        })
        outcomes = (
            {'ok': False, 'cancelled': True, 'error_code': 'executor_timeout',
             'exit_code': 130, 'stderr': 'unauthorized',
             'semantic_state': 'semantic_error'},
            {'ok': False, 'cancelled': False, 'error_code': 'cancelled_by_user',
             'exit_code': 130, 'stderr': 'unauthorized'},
            {'ok': True, 'cancelled': True, 'semantic_state': 'semantic_error'},
        )
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                self.assertIsNone(invalidate_from_outcome(
                    self.root, pool='pool-a', model='model-x', outcome=outcome,
                    policy=policy, now_ts=1100))
        self.assertEqual(set(read_valid_evidence(self.root, now_ts=1101)), {_KEY})

    def test_exit_zero_semantic_error_invalidates_only_when_enabled(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        enabled = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_semantic_error': True})
        disabled = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_semantic_error': False})
        outcome = {'ok': True, 'cancelled': False, 'exit_code': 0,
                   'error_code': None, 'stderr': '',
                   'semantic_state': 'semantic_error'}
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=outcome,
            policy=enabled, now_ts=1100)
        self.assertEqual(result['reason'], 'failure:semantic_error')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1101), {})
        record_evidence(self.root, pool='pool-a', model='model-y',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-y', outcome=outcome,
            policy=disabled, now_ts=1100))
        record_evidence(self.root, pool='pool-a', model='model-z',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        normal = {'ok': True, 'exit_code': 0, 'semantic_state': 'ok'}
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-z', outcome=normal,
            policy=enabled, now_ts=1100))
        record_evidence(self.root, pool='pool-a', model='model-w',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        override = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-w',
            outcome={'ok': True, 'exit_code': 0, 'semantic_state': None},
            policy=enabled, now_ts=1100, semantic_state='semantic_error')
        self.assertEqual(override['reason'], 'failure:semantic_error')

    def test_exit_zero_semantic_error_hard_fault_invalidates_all_tiers(self):
        tiers = ('verified_isolated_write', 'verified_readonly_invocation')
        for tier in tiers:
            record_evidence(self.root, pool='pool-a', model='model-x',
                            evidence_tier=tier, now_ts=1000, ttl_seconds=900)
        policy = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_semantic_error': True})
        hard = {'ok': True, 'cancelled': False, 'exit_code': 0,
                'error_code': None, 'stderr': 'HTTP/1.1 401 Unauthorized',
                'semantic_state': 'semantic_error'}
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=hard,
            policy=policy, now_ts=1100, evidence_tier='verified_isolated_write')
        self.assertEqual(result['reason'], 'failure:401')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1101), {})
        rows = read_merged_evidence_rows(self.root, include_global=False)
        for tier in tiers:
            self.assertEqual(
                rows[('pool-a', 'model-x', tier)]['failure_reason'], 'failure:401')

        for tier in tiers:
            record_evidence(self.root, pool='pool-a', model='model-y',
                            evidence_tier=tier, now_ts=1000, ttl_seconds=900)
        soft = {'ok': True, 'cancelled': False, 'exit_code': 0,
                'error_code': None, 'stderr': '',
                'semantic_state': 'semantic_error'}
        soft_result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-y', outcome=soft,
            policy=policy, now_ts=1100, evidence_tier='verified_isolated_write')
        self.assertEqual(soft_result['reason'], 'failure:semantic_error')
        self.assertEqual(
            set(read_valid_evidence(self.root, now_ts=1101)),
            {('pool-a', 'model-y', 'verified_readonly_invocation')})

    def test_transient_capacity_quota_text_vs_real_quota_hard_fault(self):
        tiers = ('verified_isolated_write', 'verified_readonly_invocation')
        policy = _policy(failure_invalidation=dict(DEFAULT_DISPATCH_FAILURE_INVALIDATION))
        for tier in tiers:
            record_evidence(self.root, pool='pool-a', model='model-x',
                            evidence_tier=tier, now_ts=1000, ttl_seconds=900)
        transient = {'ok': False, 'exit_code': 1, 'retryable': True,
                     'error_code': 'capacity_exhausted',
                     'stderr': 'Quota exceeded for quota metric per minute',
                     'error_message': 'Quota exceeded for quota metric per minute'}
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=transient,
            policy=policy, now_ts=1100, evidence_tier='verified_isolated_write'))
        self.assertEqual(len(read_valid_evidence(self.root, now_ts=1101)), 2)
        rows = read_merged_evidence_rows(self.root, include_global=False)
        for tier in tiers:
            self.assertEqual(rows[('pool-a', 'model-x', tier)]['status'], 'valid')

        hard_cases = (
            ('model-q', {'ok': False, 'exit_code': 1, 'retryable': True,
                         'error_code': 'quota_exceeded', 'stderr': ''}),
            ('model-s', {'ok': False, 'exit_code': 1, 'retryable': True,
                         'error_code': 'insufficient_quota',
                         'stderr': 'insufficient_quota'}),
            ('model-r', {'ok': False, 'exit_code': 1, 'retryable': False,
                         'error_code': 'capacity_exhausted',
                         'stderr': 'Quota exceeded for quota metric per minute'}),
        )
        for model, outcome in hard_cases:
            with self.subTest(model=model):
                for tier in tiers:
                    record_evidence(self.root, pool='pool-a', model=model,
                                    evidence_tier=tier, now_ts=1000, ttl_seconds=900)
                result = invalidate_from_outcome(
                    self.root, pool='pool-a', model=model, outcome=outcome,
                    policy=policy, now_ts=1200)
                self.assertIsNotNone(result)
                self.assertTrue(is_hard_global_fault_reason(result['reason']))
                valid = read_valid_evidence(self.root, now_ts=1201)
                for tier in tiers:
                    self.assertNotIn(('pool-a', model, tier), valid)
                rows = read_merged_evidence_rows(self.root, include_global=False)
                for tier in tiers:
                    self.assertTrue(is_hard_global_fault_reason(
                        rows[('pool-a', model, tier)]['failure_reason']))

    def test_exit_3_fault_token_requires_word_boundary(self):
        policy = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_nonzero_exit': False})
        tiers = ('verified_isolated_write', 'verified_readonly_invocation')
        for tier in tiers:
            record_evidence(self.root, pool='pool-a', model='model-free',
                            evidence_tier=tier, now_ts=1000, ttl_seconds=900)
        non_match = {'ok': False, 'exit_code': 0, 'error_code': None,
                     'stderr': 'process returned exit_30'}
        self.assertFalse(is_hard_global_fault_reason('failure:exit_30'))
        self.assertTrue(is_hard_global_fault_reason('failure:exit_3'))
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-free', outcome=non_match,
            policy=policy, now_ts=1100, evidence_tier='verified_isolated_write'))
        self.assertEqual(len(read_valid_evidence(self.root, now_ts=1101)), 2)
        match = dict(non_match, stderr='process returned exit_3')
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-free', outcome=match,
            policy=policy, now_ts=1105, evidence_tier='verified_isolated_write')
        self.assertIsNotNone(result)
        self.assertEqual(result['reason'], 'failure:exit_3')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1106), {})

    def test_nonzero_exit_and_error_code_matching(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        policy = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_nonzero_exit': True})
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x',
            outcome={'ok': False, 'exit_code': 2, 'error_code': None,
                     'stderr': ''}, policy=policy, now_ts=1100)
        self.assertEqual(result['reason'], 'failure:exit_2')
        record_evidence(self.root, pool='pool-a', model='model-y',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-y',
            outcome={'ok': False, 'exit_code': 3, 'error_code': 'custom_code',
                     'stderr': ''}, policy=policy, now_ts=1100)
        self.assertEqual(result['reason'], 'failure:custom_code')
        record_evidence(self.root, pool='pool-a', model='model-z',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        disabled = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_nonzero_exit': False})
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-z',
            outcome={'ok': False, 'exit_code': 3, 'error_code': 'custom_code'},
            policy=disabled, now_ts=1100))
        whitespace = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-z',
            outcome={'ok': False, 'exit_code': 4, 'error_code': '   '},
            policy=policy, now_ts=1100)
        self.assertEqual(whitespace['reason'], 'failure:exit_4')

    def test_case_insensitive_stderr_patterns_and_semantic_on_failure(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        outcome = {'ok': False, 'exit_code': 2, 'error_code': None,
                   'stderr': 'ERROR: UNAUTHORIZED ACCESS'}
        insensitive = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': ['Unauthorized'],
            'case_insensitive': True})
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-x', outcome=outcome,
            policy=insensitive, now_ts=1100)
        self.assertEqual(result['reason'], 'failure:Unauthorized')
        record_evidence(self.root, pool='pool-a', model='model-y',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        sensitive = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': ['Unauthorized'],
            'case_insensitive': False})
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-y', outcome=outcome,
            policy=sensitive, now_ts=1100))
        semantic = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_semantic_error': True})
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-y',
            outcome={'ok': False, 'exit_code': 0, 'error_code': None,
                     'stderr': '', 'semantic_state': 'semantic_error'},
            policy=semantic, now_ts=1110)
        self.assertEqual(result['reason'], 'failure:semantic_error')

    def test_invalidate_reports_attempted_failed_stale_write(self):
        policy = _failure_policy(codes=['exit_2'])
        hit = {'ok': False, 'error_code': 'exit_2', 'stderr': 'x'}
        with mock.patch('synodx.runtime.evidence.capability_evidence_ledger.mark_stale',
                        side_effect=OSError('disk full')) as patched:
            result = invalidate_from_outcome(
                self.root, pool='pool-a', model='model-x', outcome=hit,
                policy=policy, now_ts=1100)
        self.assertEqual(patched.call_count, 1)
        self.assertIs(result['attempted'], True)
        self.assertIs(result['invalidated'], False)
        self.assertEqual(result['pool'], 'pool-a')
        self.assertEqual(result['model'], 'model-x')
        self.assertEqual(result['reason'], 'failure:exit_2')
        self.assertIsNone(result['marked_at'])
        self.assertIn('disk full', result['error'])
        self.assertIn('OSError', result['error'])
        miss = {'ok': False, 'error_code': 'exit_3', 'stderr': 'other'}
        with mock.patch('synodx.runtime.evidence.capability_evidence_ledger.mark_stale',
                        side_effect=OSError('disk full')) as patched:
            self.assertIsNone(invalidate_from_outcome(
                self.root, pool='pool-a', model='model-x', outcome=miss,
                policy=policy, now_ts=1100))
        self.assertEqual(patched.call_count, 0)

    def test_empty_reply_error_code_invalidates_as_semantic_error_once(self):
        record_evidence(self.root, pool='pool-a', model='model-x',
                        evidence_tier='verified_isolated_write', now_ts=1000,
                        ttl_seconds=900)
        policy = _policy(failure_invalidation={
            'error_codes': [], 'stderr_patterns': [],
            'invalidate_on_semantic_error': True})
        with mock.patch('synodx.runtime.evidence.capability_evidence_ledger.mark_stale',
                        wraps=mark_stale) as marked:
            invalidation = invalidate_from_outcome(
                self.root, pool='pool-a', model='model-x',
                outcome={'ok': False, 'cancelled': False, 'exit_code': 0,
                         'error_code': 'empty_reply', 'stderr': ''},
                policy=policy, now_ts=1100)
        self.assertEqual(marked.call_count, 1)
        self.assertIs(invalidation['attempted'], True)
        self.assertIs(invalidation['invalidated'], True)
        self.assertEqual(invalidation['reason'], 'failure:semantic_error')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1101), {})
        planned = plan_retests(
            self.root, [('pool-a', 'model-x', 'verified_isolated_write')],
            now_ts=1101)
        self.assertEqual([row['reason'] for row in planned], ['stale'])


class ExplicitSemanticPolicyLedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / '_home'
        self.home.mkdir()
        patcher = mock.patch.dict(os.environ, {
            'HOME': str(self.home), 'USERPROFILE': str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_empty_reply_invalidates_once(self, tier):
        policy = resolve_evidence_policy(_EXPLICIT_SEMANTIC_POLICY)
        self.assertEqual(policy['failure_invalidation'], {
            'error_codes': (), 'stderr_patterns': (),
            'invalidate_on_semantic_error': True,
        })
        record_evidence(self.root, pool='pool-a', model='model-a',
                        evidence_tier=tier, now_ts=1000, ttl_seconds=600)
        self.assertTrue(read_valid_evidence(self.root, now_ts=1001))
        outcome = {'ok': False, 'cancelled': False, 'exit_code': 0,
                   'error_code': 'empty_reply', 'stderr': ''}
        with mock.patch('synodx.runtime.evidence.capability_evidence_ledger.mark_stale',
                        wraps=mark_stale) as marked:
            invalidation = invalidate_from_outcome(
                self.root, pool='pool-a', model='model-a', outcome=outcome,
                policy=policy, now_ts=1100)
        self.assertEqual(marked.call_count, 1)
        self.assertIs(invalidation['attempted'], True)
        self.assertIs(invalidation['invalidated'], True)
        self.assertEqual(invalidation['reason'], 'failure:semantic_error')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1101), {})
        planned = plan_retests(
            self.root, [('pool-a', 'model-a', tier)], now_ts=1101)
        self.assertEqual([row['reason'] for row in planned], ['stale'])
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-a',
            outcome={'ok': True, 'exit_code': 0, 'semantic_state': 'ok'},
            policy=policy, now_ts=1102))

    def test_work_empty_reply_invalidates_once_then_requires_reprobe(self):
        self._assert_empty_reply_invalidates_once('verified_isolated_write')

    def test_audit_empty_reply_invalidates_once_then_requires_evidence(self):
        self._assert_empty_reply_invalidates_once('verified_readonly_invocation')


class HardFaultSanitizationAndRefusalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_stale_half_open_cooldown_policy_validation(self):
        empty = resolve_evidence_policy({})
        self.assertIsNone(empty['stale_half_open_cooldown_sec'])
        self.assertEqual(
            stale_half_open_cooldown_sec(empty),
            DEFAULT_STALE_HALF_OPEN_COOLDOWN_SEC,
        )
        configured = resolve_evidence_policy({
            'capability_evidence_policy': {'stale_half_open_cooldown_sec': 120},
        })
        self.assertEqual(configured['stale_half_open_cooldown_sec'], 120)
        self.assertEqual(stale_half_open_cooldown_sec(configured), 120)
        for bad in (0, -10, True, False, '300', 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(CapabilityEvidencePolicyError):
                    resolve_evidence_policy({
                        'capability_evidence_policy': {
                            'stale_half_open_cooldown_sec': bad,
                        },
                    })

    def test_hard_global_fault_reason_ssot_consistency(self):
        hard_tokens = (
            'auth_failed', '401', '403', 'quota_exceeded', 'quota exceeded',
            'insufficient_quota', 'account suspended', 'model_not_found',
            'model not found', 'model_unsupported', 'launch_failed',
            'executor_launch_failed', 'readonly_probe_workspace_mutated',
            'exit_3',
        )
        for token in hard_tokens:
            with self.subTest(token=token):
                self.assertTrue(is_hard_global_fault_reason(token))
                self.assertTrue(is_hard_global_fault_reason(f'failure:{token}'))
                self.assertTrue(
                    is_hard_global_fault_reason(f'probe_violation:{token}'))
                self.assertTrue(
                    is_hard_global_fault_reason(f'FAILURE:{token.upper()}'))
        soft_tokens = (
            None, '', '   ', 'failure:', 'failure:exit_2',
            'failure:semantic_error', 'failure:empty_reply',
            'failure:stop_refusal', 'failure:processed 401 items',
        )
        for token in soft_tokens:
            with self.subTest(soft=token):
                self.assertFalse(is_hard_global_fault_reason(token))

    def test_stderr_sanitization_prevents_false_positives_without_mutating(self):
        for tier in ('verified_isolated_write', 'verified_readonly_invocation'):
            record_evidence(self.root, pool='pool-a', model='model-free',
                            evidence_tier=tier, now_ts=1000, ttl_seconds=600)
        policy = _policy(failure_invalidation=dict(DEFAULT_DISPATCH_FAILURE_INVALIDATION))
        noisy_stderr = '\n'.join([
            '[acp-exec] active elapsed=401s',
            "  42: 'invalid_api_key', '401',",
            "    'quota exceeded',",
            '    "auth_failed"',
            'processed 401 items cleanly',
        ])
        outcome = {
            'ok': False, 'exit_code': 0, 'error_code': None,
            'stderr': noisy_stderr, 'stderr_excerpt': noisy_stderr[:80],
        }
        self.assertIsNone(invalidate_from_outcome(
            self.root, pool='pool-a', model='model-free', outcome=outcome,
            policy=policy, now_ts=1100))
        self.assertEqual(outcome['stderr'], noisy_stderr)
        self.assertEqual(outcome['stderr_excerpt'], noisy_stderr[:80])
        self.assertEqual(len(read_valid_evidence(self.root, now_ts=1101)), 2)

        real_http = dict(outcome, stderr=noisy_stderr + '\nHTTP/1.1 401 Unauthorized\n')
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-free', outcome=real_http,
            policy=policy, now_ts=1105, evidence_tier='verified_isolated_write')
        self.assertIsNotNone(result)
        self.assertTrue(is_hard_global_fault_reason(result['reason']))
        self.assertEqual(read_valid_evidence(self.root, now_ts=1106), {})

    def test_stop_refusal_exempt_unless_hard_fault_present(self):
        for tier in ('verified_isolated_write', 'verified_readonly_invocation'):
            record_evidence(self.root, pool='pool-a', model='model-free',
                            evidence_tier=tier, now_ts=1000, ttl_seconds=600)
        policy = _policy(failure_invalidation=dict(DEFAULT_DISPATCH_FAILURE_INVALIDATION))
        for retryable in (False, True, None):
            outcome = {
                'ok': False, 'exit_code': 1, 'error_code': 'stop_refusal',
                'stderr': 'content safety refusal',
            }
            if retryable is not None:
                outcome['retryable'] = retryable
            with self.subTest(retryable=retryable):
                self.assertIsNone(invalidate_from_outcome(
                    self.root, pool='pool-a', model='model-free',
                    outcome=outcome, policy=policy, now_ts=1100,
                    evidence_tier='verified_isolated_write'))
        self.assertEqual(len(read_valid_evidence(self.root, now_ts=1101)), 2)

        hard_refusal = {
            'ok': False, 'exit_code': 1, 'error_code': 'stop_refusal',
            'fault_kind': 'auth_failed', 'retryable': False, 'stderr': '',
        }
        result = invalidate_from_outcome(
            self.root, pool='pool-a', model='model-free',
            outcome=hard_refusal, policy=policy, now_ts=1110,
            evidence_tier='verified_isolated_write')
        self.assertIsNotNone(result)
        self.assertEqual(result['reason'], 'failure:auth_failed')
        self.assertEqual(read_valid_evidence(self.root, now_ts=1111), {})

    def test_merged_rows_and_evidence_fingerprint_changed(self):
        record_evidence(
            self.root, pool='pool-a', model='model-free',
            evidence_tier='verified_isolated_write', now_ts=1000,
            ttl_seconds=600, executor_fingerprint='fp-v1')
        rows = read_merged_evidence_rows(self.root, include_global=False)
        key = ('pool-a', 'model-free', 'verified_isolated_write')
        self.assertIn(key, rows)
        self.assertFalse(evidence_fingerprint_changed(rows[key], 'fp-v1'))
        self.assertTrue(evidence_fingerprint_changed(rows[key], 'fp-v2'))
        self.assertTrue(
            evidence_fingerprint_changed(rows[key], {'fingerprint': 'fp-v2'}))
        self.assertFalse(evidence_fingerprint_changed(rows[key], None))
        self.assertFalse(evidence_fingerprint_changed(rows[key], '   '))
        self.assertFalse(evidence_fingerprint_changed({}, 'fp-v2'))
        self.assertFalse(evidence_fingerprint_changed(None, 'fp-v2'))


if __name__ == '__main__':
    unittest.main()
