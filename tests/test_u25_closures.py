"""Wave U25 end-to-end R24 closure regressions."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx import dispatch_seats, runtime_model_probe
from synodx.capability_evidence_ledger import record_evidence
from synodx.dashboard_control_center_routes import run_control_center_scan
from synodx.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.dispatch_governance_gate import _extract_write_set, verify_dispatch_governance
from synodx.layered_config_manager import apply_config_patch
from synodx.mobile_task_turn_approval import deterministic_turn_id
from synodx.mobile_task_turn_store import create_task_turn, resolve_turn_store_dir
from synodx.project_capability_matrix import sync_project_capability_matrix
from synodx.store_project_capability_matrix import load_project_capability_matrix, mark_project_model_quota
from tests.test_frontend_r16_closures import _run_full
from tests.test_frontend_r24_closures import _PAGE
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u17_backend_and_gate import add_commit, make_receipt
from tests.test_u18_backend_and_gate import make_repo
from tests.test_u22_backend_and_gate import PROBE_OUTPUT, PROBE_SPEC

_AUDIT = ("REVIEW-ARCH-QUALITY", "REVIEW-SPEC", "REVIEW-3", "SUP-1", "SUP-2")

_B01_A = r"""
let rtActor = 'none';
handle = (url, id, body) => {
  if (url.includes('/turns')) return response({error: 'internal_error'}, 500);
  if (url.includes('/scheduler/routing')) {
    const base = {ok: true, projects: projects.map(r => r.project_id === 'A' ? {...r, live_revision: liveRev} : r), project_id: 'A', project_sha256: 'f'.repeat(64), scheduler_routing: sr('approval_gated'), executor_inspection: {available_pools: ['pool-A'], executors: []}};
    return response(rtActor === 'false' ? {...base, actor_id: null, actor_verifiable: false} : base);
  }
  return null;
};
for (const mode of ['none', 'false']) {
  rtActor = mode; bootFullPage(); await settle(4); await waitUntil(() => !$('btn-voice-submit-help').disabled); await settle(2);
  $('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change'); $('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
  $('btn-voice-submit-help').click(); await settle(3);
  assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 0);
  assert.equal(Object.keys(JSON.parse(store.get('coop_pending_tx_v2') || '{}')).length, 0);
}
console.log(JSON.stringify({ok: true}));
"""

_B01_B = r"""
let postLog = [], actorNow = 'actor-a', who = '__WHO__', trMode = 'hold', relTr = null, seenTurns = 0;
handle = (url, id, body) => {
  if (url.includes('/scheduler/dispatch')) {
    const k = body && body.idempotency_key; if (k) { if (!origKey) origKey = k; else secondKey = k; }
    postLog.push({actor: actorNow, post: body}); return response({error: 'gateway_timeout'}, 504);
  }
  if (url.includes('/turns')) {
    if (trMode === 'hold') return new Promise(r => { relTr = () => { err500++; r(response({error: 'internal_error'}, 500)); }; });
    if (trMode === '500') { err500++; return response({error: 'internal_error'}, 500); }
    seenTurns++;
    if (actorNow === 'actor-b') return response({ok: true, project_id: 'A', actor_id: 'actor-b', actor_verifiable: true, turns: [turnOf(origKey, 'actor-a')], pending_approvals: [], total_turns: 1, has_more: false, key_lookup: {[origKey]: null}, has_unreadable_turns: false});
    if (actorNow === 'unverifiable') return response({ok: true, project_id: 'A', actor_id: null, actor_verifiable: false, turns: [], pending_approvals: [], total_turns: 0, has_more: false, key_lookup: {[origKey]: 'unverifiable'}, has_unreadable_turns: false});
    return response({ok: true, project_id: 'A', actor_id: 'actor-a', actor_verifiable: true, turns: [], pending_approvals: [], total_turns: 0, has_more: false, key_lookup: {[origKey]: null}, has_unreadable_turns: false});
  }
  if (url.includes('/scheduler/routing')) {
    const act = actorNow === 'actor-b' ? {actor_id: 'actor-b', actor_verifiable: true} : actorNow === 'unverifiable' ? {actor_id: null, actor_verifiable: false} : {actor_id: 'actor-a', actor_verifiable: true};
    return response({ok: true, projects: projects.map(r => r.project_id === 'A' ? {...r, live_revision: liveRev} : r), project_id: 'A', project_sha256: 'f'.repeat(64), scheduler_routing: sr('approval_gated'), executor_inspection: {available_pools: ['pool-A'], executors: []}, ...act});
  }
  return null;
};
const savedTxs = () => JSON.parse(store.get('coop_pending_tx_v2') || '{}');
const ready = async () => { await waitUntil(() => !$('btn-voice-submit-help').disabled); await settle(2); };
const refill = () => { $('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change'); $('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input'); };
const blocked = async () => { $('btn-voice-submit-help').click(); await settle(3); assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1); };
const switchTurns = async () => { actorNow = who; const seen = seenTurns; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await waitUntil(() => seenTurns > seen); await settle(4); await window.__coopMobileRoutingHook.refresh('A'); await settle(3); };
bootFullPage(); await settle(2); await ready();
refill();
$('btn-voice-submit-help').click(); await settle(4);
assert.equal(posts().length, 1); assert(origKey);
assert.equal(Object.values(savedTxs()).find(t => t.key === origKey).actor_id, 'actor-a');
trMode = '500'; if (relTr) { relTr(); relTr = null; } await settle(5); assert(err500 >= 1);
assert.equal($('voice-blurt-input').value, '');
trMode = 'ok'; await switchTurns();
assert.equal($('voice-blurt-input').value, '');
refill();
await blocked();
liveRev = 'c'.repeat(40); await window.__coopMobileRoutingHook.refresh('A'); await settle(4); await blocked();
$('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change'); await settle(2); await blocked();
store.delete('coop_project_drafts_v2');
bootFullPage(); await settle(3); await ready();
assert.equal($('voice-blurt-input').value, '');
refill();
await blocked();
if (who === 'actor-b') {
  const raw = savedTxs(); Object.values(raw).find(t => t.key === origKey).actor_id = ''; store.set('coop_pending_tx_v2', JSON.stringify(raw));
  store.set('coop_project_drafts_v2', JSON.stringify({A: {prompt: 'actor-a-secret', mode: 'work', route: '', pool: '__follow_default__', route_source: 'default', actor_id: 'actor-a', ts: Date.now()}}));
  bootFullPage(); await settle(3); await ready();
  assert.equal($('voice-blurt-input').value, '');
  refill();
  await blocked();
  assert.equal(Object.values(savedTxs()).find(t => t.key === origKey).actor_id, '');
}
console.log(JSON.stringify({posts: posts(), actors: postLog.map(x => x.actor)}));
"""

_BANNER = r"""
let snapMode = '503', snapAlerts = [];
handle = (url) => {
  if (!url.includes('/snapshot')) return null;
  if (snapMode === '503') return response({error: 'unavailable'}, 503);
  return response({project_id: 'A', projects: ['A', 'B'], swimlane_topology: {lanes: [], nodes: [], edges: []}, pools: [],
    config_view: {project_sha256: '1'.repeat(64), effective_digest: '1'.repeat(64), effective: {mode: 'observe', watchdog_idle_timeout_sec: 220, watchdog_wall_timeout_sec: 900}},
    simple_mode_view: {safety_alerts: snapAlerts}});
};
bootFullPage(); await wait(); await wait(); await wait();
const box = $('simple-safety-alerts'), reload = () => window.dispatchEvent(new CustomEvent('coop:config-applied'));
const again = async () => { reload(); await wait(); await wait(); await wait(); };
assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /安全状态暂不可核验/);
snapMode = 'ok'; snapAlerts = []; await again(); assert.equal(box.getAttribute('data-empty'), '1'); assert.match(box.innerHTML, /当前没有安全警示/);
snapMode = '503'; await again(); assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /安全状态暂不可核验/);
snapAlerts = [{alert_id: 'pool_blocked:pool-a', alert_type: 'pool_blocked', severity: 'high', title: '模型源池 pool-a 暂不可用', detail: '原因：quota_exhausted', hideable: false, observed_model_label: 'observed_model: unknown'}];
snapMode = 'ok'; await again(); assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /模型源池 pool-a 暂不可用/);
snapMode = '503'; await again(); assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /安全状态暂不可核验/); assert.match(box.innerHTML, /模型源池 pool-a 暂不可用/);
"""


def _replay_actor_ledger(entries):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for item in entries:
            post, actor = item['post'], item['actor']
            tid = deterministic_turn_id(post['project_id'], actor, post['idempotency_key'])
            extra = {'project_id': post['project_id'], 'idempotency_key': post['idempotency_key']}
            if not (resolve_turn_store_dir(root) / f'{tid}.json').exists():
                create_task_turn(root, prompt=post['prompt'], mode=post['mode'], actor_id=actor, turn_id=tid, now_ts=0.0, extra_fields=extra)
        return len(list(resolve_turn_store_dir(root).glob('*.json')))


def _m03_select(root, models, binding, executors):
    quota = {(m['pool'], m['model_id']): {'quota_exhausted': False, 'credit_multiplier': 0.5} for m in models}
    return dispatch_seats.select_seats(root, models=models, selection_policy={'role_model_bindings': binding},
        executors=executors, exec_roles=('EXEC-E1',), audit_roles=(), now_ts=1000, quota_evidence=quota)


class U25ClosureTests(unittest.TestCase):
    def setUp(self):
        runtime_model_probe._CACHE.clear()

    def tearDown(self):
        runtime_model_probe._CACHE.clear()

    def test_r24_b01_initial_unknown_actor_and_same_revision_cross_operator_never_create_second_turn(self):
        _run_full(_PAGE + _B01_A)
        for who, count in (('actor-b', 1), ('unverifiable', 1)):
            with self.subTest(who=who):
                out = json.loads(_run_full(_PAGE + _B01_B.replace('__WHO__', who)))
                self.assertEqual(len(out['posts']), count)
                self.assertEqual(out['actors'], ['actor-a'])
                self.assertEqual(_replay_actor_ledger([{'post': post, 'actor': actor} for post, actor in zip(out['posts'], out['actors'])]), 1)

    def test_r24_b02_failed_probe_after_failed_cache_never_reverts_to_stale_catalog_or_satisfies_5seat_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, cfg = Path(tmp), {'exclude_families': ['new'], 'exclude_model_prefixes': ['Real-']}
            write_json(root / '.synodx' / 'discovered-models.json', {'models': [{'pool': 'P', 'model_id': 'M1', 'origin_family': 'old', 'observed_model_id': 'Other-M1', 'capability_tier': 'tier_s1'}]})
            spec = {**PROBE_SPEC, 'family_rules': [{'prefix': 'M', 'family': 'new'}], 'tier_rules': [{'contains': 'M', 'tier': 'tier_s1'}]}
            write_json(root / '.synodx' / 'model-probes.json', {'schema': 'model-probes/1', 'probes': [spec]})
            seed = {'pool': 'P', 'model_id': 'M1', 'origin_family': 'new', 'observed_model_id': 'Real-M1', 'capability_tier': 'tier_s1', 'source': 'live_probe'}
            sync_project_capability_matrix(root, effective_config=cfg, scanned_models=[seed], allow_live_probe=False, use_global_fallbacks=False, now_ts=100)
            with mock.patch('synodx.runtime_model_probe._run_argv', return_value=PROBE_OUTPUT), mock.patch('synodx.runtime_model_probe.save_catalog_cache', return_value=False):
                first = run_control_center_scan(root, effective_config=cfg, force_probe=True)
                first_row = next(m for m in first['models'] if m['pool'] == 'P' and m['model_id'] == 'M1')
                self.assertEqual((first_row['origin_family'], first_row['observed_model_id']), ('new', 'Real-M1'))
                sync_project_capability_matrix(root, effective_config=cfg, scanned_models=first['models'], allow_live_probe=False, use_global_fallbacks=False, now_ts=200)
            runtime_model_probe._CACHE.clear()
            with mock.patch('synodx.runtime_model_probe._run_argv', return_value=(None, 'error')), mock.patch('synodx.runtime_model_probe.save_catalog_cache', return_value=False):
                second = run_control_center_scan(root, effective_config=cfg, force_probe=True)
            row = next(m for m in second['models'] if m['pool'] == 'P' and m['model_id'] == 'M1')
            self.assertEqual((row['origin_family'], row['observed_model_id']), ('new', 'Real-M1'))
            extras = [{'pool': 'E', 'model_id': 'E1', 'origin_family': 'fam-exec', 'capability_tier': 'tier_e1'}]
            record_evidence(root, pool='E', model='E1', evidence_tier='verified_isolated_write', now_ts=1000, ttl_seconds=500)
            record_evidence(root, pool='P', model='M1', evidence_tier='verified_readonly_invocation', now_ts=1000, ttl_seconds=500)
            for i in range(4):
                extras.append({'pool': f'Q{i}', 'model_id': f'A{i}', 'origin_family': f'fam-{i}', 'capability_tier': 'tier_s1'})
                record_evidence(root, pool=f'Q{i}', model=f'A{i}', evidence_tier='verified_readonly_invocation', now_ts=1000, ttl_seconds=500)
            models = second['models'] + extras
            quota = {(m['pool'], m['model_id']): {'quota_exhausted': False, 'credit_multiplier': 0.5} for m in models}
            held = dispatch_seats.select_seats(root, models=models, selection_policy=cfg, executors=[executor('E', 'E1')], exec_roles=('EXEC-E1',), audit_roles=_AUDIT, now_ts=1000, quota_evidence=quota)
            self.assertIs(held['ok'], False)
            self.assertEqual(held['hold']['code'], 'insufficient_distinct_audit_families')
            sync_project_capability_matrix(root, effective_config=cfg, scanned_models=second['models'], allow_live_probe=False, use_global_fallbacks=False, now_ts=300)
            matrix = load_project_capability_matrix(root)['models']['P:M1']
            self.assertEqual((matrix['origin_family'], matrix['observed_model_id']), ('new', 'Real-M1'))

    def test_r24_m01_collapsed_empty_safety_banner_reexpands_on_subsequent_503_and_preserves_prior_alerts(self):
        _run_full(_BANNER)

    def test_r24_m02_production_snapshot_projects_authoritative_pool_quota_exhaustion_even_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, g_path, p_path = Path(tmp) / 'A', Path(tmp) / 'g.json', Path(tmp) / 'p.json'
            root.mkdir()
            write_json(root / '.synodx' / 'discovered-models.json', {'models': [
                {'pool': 'P', 'model_id': 'M1', 'origin_family': 'fam-p', 'capability_tier': 'tier_e1'},
                {'pool': 'Q', 'model_id': 'Q1', 'origin_family': 'fam-q1', 'capability_tier': 'tier_e1'},
                {'pool': 'Q', 'model_id': 'Q2', 'origin_family': 'fam-q2', 'capability_tier': 'tier_e1'}]})
            write_json(root / '.synodx' / 'turn-executors.json', [executor('P', 'M1'), executor('Q', 'Q1'), executor('Q', 'Q2')])
            sync_project_capability_matrix(root, effective_config={}, allow_live_probe=False, use_global_fallbacks=False)
            mark_project_model_quota(root, 'P', 'M1', quota_exhausted=True, now_ts=400)
            mark_project_model_quota(root, 'Q', 'Q1', quota_exhausted=True, now_ts=400)
            apply_config_patch(root, {'pool_gates': {'P': False}}, require_cas=False, global_config_path=g_path, project_config_path=p_path)
            snap = build_dashboard_snapshot(root, global_config_path=g_path, project_config_path=p_path)
            pools = {row['backend_pool_id']: row for row in snap['pools']}
            self.assertIs(pools['P']['quota_exhausted'], True)
            self.assertEqual(pools['P']['exhausted_models'], ['M1'])
            alert = next(a for a in snap['simple_mode_view']['safety_alerts'] if a['alert_id'] == 'pool_blocked:P')
            self.assertIs(alert['hideable'], False)
            self.assertIn('quota_exhausted', alert['detail'])
            self.assertIs(pools['Q']['quota_exhausted'], False)
            self.assertIs(pools['Q']['partial_quota_exhausted'], True)
            self.assertEqual(pools['Q']['exhausted_models'], ['Q1'])

    def test_r24_m03_role_model_binding_disambiguates_composite_profile_vs_colon_model_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_row = {'pool': 'P', 'model_id': 'M0', 'origin_family': 'fam-p', 'capability_tier': 'tier_e1'}
            a_row = {'pool': 'A', 'model_id': 'P:M0', 'origin_family': 'fam-a', 'capability_tier': 'tier_e1'}
            for pool, model in (('P', 'M0'), ('A', 'P:M0')):
                record_evidence(root, pool=pool, model=model, evidence_tier='verified_isolated_write', now_ts=1000, ttl_seconds=500)
            both, ex = [p_row, a_row], [executor('P', 'M0'), executor('A', 'P:M0')]
            amb = _m03_select(root, both, {'EXEC-E1': 'P:M0'}, ex)
            self.assertEqual((amb['ok'], amb['hold']['code']), (False, 'role_model_binding_ambiguous'))
            rp = _m03_select(root, both, {'EXEC-E1': 'profile:P:M0'}, ex)
            self.assertEqual((rp['ok'], rp['exec_seats'][0]['profile_id']), (True, 'P:M0'))
            ra = _m03_select(root, both, {'EXEC-E1': 'model:P:M0'}, ex)
            self.assertEqual((ra['ok'], ra['exec_seats'][0]['profile_id']), (True, 'A:P:M0'))
            for binding in ('P:M0', 'profile:P:M0'):
                only_p = _m03_select(root, [p_row], {'EXEC-E1': binding}, ex)
                self.assertEqual((only_p['ok'], only_p['exec_seats'][0]['profile_id']), (True, 'P:M0'))
            only_a_auto = _m03_select(root, [a_row], {'EXEC-E1': 'P:M0'}, ex)
            self.assertEqual((only_a_auto['ok'], only_a_auto['hold']['code']), (False, 'role_model_binding_ambiguous'))
            only_a_prof = _m03_select(root, [a_row], {'EXEC-E1': 'profile:P:M0'}, ex)
            self.assertEqual((only_a_prof['ok'], only_a_prof['hold']['code']), (False, 'role_model_binding_unsatisfied'))
            only_a_model = _m03_select(root, [a_row], {'EXEC-E1': 'model:P:M0'}, ex)
            self.assertEqual((only_a_model['ok'], only_a_model['exec_seats'][0]['profile_id']), (True, 'A:P:M0'))

    def test_r24_g01_and_g02_sibling_write_set_revocation_unconditional_slice_profile_and_zero_range_anchor(self):
        self.assertEqual(_extract_write_set("## Allowed Write Set\n- `tests/test_a.py`\n- Do not edit `tests/test_a.py`.\n"), set())
        self.assertEqual(_extract_write_set("## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_a.py` (read-only)\n"), set())
        with tempfile.TemporaryDirectory() as tmp:
            repo, evidence, base_commit = make_repo(Path(tmp))
            make_receipt(evidence, 'direct-1', 'task.md', 'tests/test_a.py')
            entry = add_commit(repo, 'tests/test_a.py', 1, 'direct-1', 'task.md', 'WP-U25-X')
            for key in ('exec_profile', 'authoring_receipt_path', 'work_package'):
                entry.pop(key, None)
            receipt = json.loads((evidence / 'direct-1.json').read_text(encoding='utf-8'))
            receipt['seats']['execution'][0]['profile_id'] = 'profile-a'
            write_json(evidence / 'direct-1.json', receipt)
            manifest = {'schema': 'dispatch-governance-manifest/1', 'commits': [entry], 'slice_id': 'AC-U25',
                        'base_commit': base_commit, 'code_anchor_commit': entry['commit']}
            write_json(evidence / 'dispatch-manifest.json', manifest)
            result = verify_dispatch_governance(repo, base_commit=base_commit, request_dir=evidence)
            self.assertIs(result['ok'], False)
            codes = {v['code'] for v in result['violations']}
            self.assertTrue({'missing_work_package', 'exec_profile_missing'} <= codes, result)
            zero = verify_dispatch_governance(repo, base_commit=entry['commit'], request_dir=evidence)
            self.assertIs(zero['ok'], False)
            self.assertIn('manifest_base_commit_mismatch', {v['code'] for v in zero['violations']})


if __name__ == '__main__':
    unittest.main()
