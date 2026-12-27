"""Wave U26 end-to-end R25 closure regressions."""
import json, tempfile, unittest
from pathlib import Path
from unittest import mock

from synodx import dashboard_scheduler_routes, dispatch_seats
from synodx.capability_discovery_allocator import AllocationHoldError, allocate_diverse_topology
from synodx.capability_evidence_ledger import record_evidence
from synodx.dashboard_control_center_routes import run_control_center_scan
from synodx.dashboard_preview_candidates import build_preview_candidates
from synodx.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.dispatch_governance_gate import _extract_write_set, verify_dispatch_governance
from synodx.project_capability_matrix import sync_project_capability_matrix
from synodx.scheduler_routing_policy import SchedulerRoutingError
from synodx.store_project_capability_matrix import load_project_capability_matrix
from tests.test_frontend_r16_closures import _run_full
from tests.test_frontend_r24_closures import _PAGE
from tests.test_s6_dispatch_gate_and_carry import _seat_audit
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u17_backend_and_gate import add_commit, make_receipt
from tests.test_u18_backend_and_gate import make_repo
from tests.test_u25_closures import _replay_actor_ledger

_AUDIT = ("REVIEW-ARCH-QUALITY", "REVIEW-SPEC", "REVIEW-3", "SUP-1", "SUP-2")

_B01_A = r"""
let aph = 'ok', actorNow = 'actor-a', pending = 0, firstBody = null;
const turnPage = () => ({ok:true, project_id:'A', actor_id:actorNow, actor_verifiable:true, turns:[], pending_approvals:[], total_turns:0, has_more:false, key_lookup:origKey ? {[origKey]:null} : {}, has_unreadable_turns:false});
handle = (url, id, body) => {
  if (url.includes('/scheduler/dispatch')) { firstBody = body; if (!origKey) origKey = body.idempotency_key; return response({error:'gateway_timeout'}, 504); }
  if (url.includes('/turns')) return aph === 'hold' ? new Promise(r => { pending++; relTurn = () => r(response(turnPage())); }) : response(turnPage());
  if (url.includes('/scheduler/routing')) return response({ok:true, project_id:'A', actor_id:actorNow, actor_verifiable:true, projects:projects.map(r => r.project_id === 'A' ? {...r, live_revision:liveRev} : r), project_sha256:'f'.repeat(64), scheduler_routing:sr('approval_gated'), executor_inspection:{available_pools:['pool-A'], executors:[]}});
  return null;
};
bootFullPage(); await settle(3); await waitUntil(() => !$('btn-voice-submit-help').disabled); await settle(2);
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change'); $('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
aph = 'hold'; $('btn-voice-submit-help').click(); await settle(4);
assert.equal(posts().length, 1); assert.equal(firstBody.expected_actor_id, 'actor-a'); assert(origKey);
await waitUntil(() => pending >= 1); await settle(2);
const saved = () => Object.values(JSON.parse(store.get('coop_pending_tx_v2') || '{}'));
assert.equal(saved()[0].actor_id, 'actor-a');
actorNow = 'actor-b'; $('btn-voice-submit-help').click(); await settle(3);
assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1); assert.equal(saved()[0].actor_id, 'actor-a');
console.log(JSON.stringify({posts: posts(), actor: saved()[0].actor_id}));
"""

_B01_B = r"""
let actorNow = 'actor-a', posted = [];
handle = (url, id, body) => {
  if (url.includes('/scheduler/dispatch')) { posted.push(body); if (!origKey) origKey = body.idempotency_key; return actorNow === 'actor-b' && body.expected_actor_id === 'actor-a' ? response({ok:false, error:'actor_conflict'}, 409) : response({error:'gateway_timeout'}, 504); }
  if (url.includes('/turns')) return response({ok:true, project_id:'A', actor_id:actorNow, actor_verifiable:true, turns:[], pending_approvals:[], total_turns:0, has_more:false, key_lookup:origKey ? {[origKey]:null} : {}, has_unreadable_turns:false});
  if (url.includes('/scheduler/routing')) return response({ok:true, project_id:'A', actor_id:actorNow, actor_verifiable:true, projects:projects.map(r => r.project_id === 'A' ? {...r, live_revision:liveRev} : r), project_sha256:'f'.repeat(64), scheduler_routing:sr('approval_gated'), executor_inspection:{available_pools:['pool-A'], executors:[]}});
  return null;
};
await submit(); await settle(5);
const txOf = () => Object.values(JSON.parse(store.get('coop_pending_tx_v2') || '{}')).find(tx => tx.key === origKey);
assert(txOf()); assert.equal(txOf().actor_id, 'actor-a'); assert.equal(posted.length, 1);
actorNow = 'actor-b'; $('btn-voice-submit-help').click(); await settle(6);
assert.equal(posted.length, 2); assert.equal(posted[1].idempotency_key, origKey); assert.equal(posted[1].expected_actor_id, 'actor-a');
assert.match($('mob-route-status').textContent, /⛔/); assert.match($('mob-route-status').textContent, /actor_conflict/);
assert.equal(txOf().actor_id, 'actor-a');
console.log(JSON.stringify({posts: posted, actor: txOf().actor_id, status: $('mob-route-status').textContent}));
"""

_B01_C = r"""
handle = (url, id, body) => {
  if (url.includes('/scheduler/dispatch')) return response({error:'should_not_post'}, 500);
  if (url.includes('/turns')) return response({ok:true, project_id:'A', turns:[], pending_approvals:[], total_turns:0, has_more:false});
  if (url.includes('/scheduler/routing')) return response({ok:true, project_id:'A', projects:projects.map(r => r.project_id === 'A' ? {...r, live_revision:liveRev} : r), project_sha256:'f'.repeat(64), scheduler_routing:sr('approval_gated'), executor_inspection:{available_pools:['pool-A'], executors:[]}});
  return null;
};
bootFullPage(); await settle(4); await waitUntil(() => !$('btn-voice-submit-help').disabled); await settle(2);
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change'); $('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await settle(4);
assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 0);
console.log(JSON.stringify({posts: posts(), pending: JSON.parse(store.get('coop_pending_tx_v2') || '{}')}));
"""

_BANNER = r"""
let bm = 'ok', balerts = [], brel = null;
const bsnap = pid => ({project_id:pid, projects:['A','B'], config_view:{project_sha256:'1'.repeat(64), effective_digest:'1'.repeat(64), effective:{mode:'observe', watchdog_idle_timeout_sec:220, watchdog_wall_timeout_sec:900}}, swimlane_topology:{lanes:[],nodes:[],edges:[]}, pools:[], simple_mode_view:{safety_alerts:balerts}});
handle = url => !url.includes('/snapshot') ? null : (bm === 'hold' ? new Promise(r => { brel = () => r(response(bsnap('B'))); }) : response(bsnap('A')));
bootFullPage(); await wait(); await wait(); await wait();
const box = $('simple-safety-alerts'), fire = () => window.dispatchEvent(new CustomEvent('coop:config-applied'));
assert.equal(box.getAttribute('data-empty'), '1');
bm = 'hold'; fire(); await wait(); await wait();
assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /正在核验当前项目安全状态…/);
brel(); await wait(); await wait(); await wait();
assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /安全状态暂不可核验/);
balerts = [{alert_id:'pool_blocked:pool-a', alert_type:'pool_blocked', severity:'high', title:'模型源池 pool-a 暂不可用', detail:'原因：quota_exhausted', hideable:false, observed_model_label:'observed_model: unknown'}];
bm = 'ok'; fire(); await wait(); await wait(); await wait(); assert.match(box.innerHTML, /模型源池 pool-a 暂不可用/);
bm = 'hold'; balerts = []; fire(); await wait(); await wait();
assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /正在核验当前项目安全状态…/); assert.match(box.innerHTML, /模型源池 pool-a 暂不可用/);
brel(); await wait(); await wait(); await wait();
assert.equal(box.getAttribute('data-empty'), '0'); assert.match(box.innerHTML, /安全状态暂不可核验/); assert.match(box.innerHTML, /模型源池 pool-a 暂不可用/);
console.log(JSON.stringify({ok:true}));
"""

def _scan(root, cfg):
    with mock.patch('synodx.dashboard_control_center_routes.probe_all_pools', return_value={'P': {'status': 'error', 'models': []}}):
        return run_control_center_scan(root, effective_config=cfg, force_probe=True)


def _seats(root, models, extras, policy):
    full = list(models) + list(extras)
    quota = {(m['pool'], m['model_id']): {'quota_exhausted': False, 'credit_multiplier': 0.5} for m in full}
    executors = [executor('E', 'E1')]
    for m in full:
        if (m['pool'], m['model_id']) == ('E', 'E1'):
            continue
        executors.append({**executor(m['pool'], m['model_id']), 'modes': ['ask'], 'declared_readonly': True})
    return dispatch_seats.select_seats(root, models=full, selection_policy=policy, executors=executors, exec_roles=('EXEC-E1',), audit_roles=_AUDIT, now_ts=1000, quota_evidence=quota)


def _tier_fixture(root):
    catalog = root / '.synodx' / 'discovered-models.json'
    write_json(catalog, {'models': [{'pool': 'P', 'model_id': 'M1', 'origin_family': 'old', 'observed_model_id': 'Old-M1', 'capability_tier': 'tier_s1'}]})
    extras = [{'pool': 'E', 'model_id': 'E1', 'origin_family': 'fam-e', 'capability_tier': 'tier_e1'}] + [{'pool': f'Q{i}', 'model_id': f'A{i}', 'origin_family': f'fam-{i}', 'capability_tier': 'tier_s1'} for i in range(4)]
    record_evidence(root, pool='P', model='M1', evidence_tier='verified_readonly_invocation', now_ts=1000, ttl_seconds=500)
    record_evidence(root, pool='E', model='E1', evidence_tier='verified_isolated_write', now_ts=1000, ttl_seconds=500)
    for i in range(4):
        record_evidence(root, pool=f'Q{i}', model=f'A{i}', evidence_tier='verified_readonly_invocation', now_ts=1000, ttl_seconds=500)
    return catalog, extras


def _tier_seed(tier, family='new', observed='Real-M1'):
    return {'pool': 'P', 'model_id': 'M1', 'origin_family': family, 'observed_model_id': observed, 'capability_tier': tier, 'source': 'live_probe'}


def _tier_sync(root, cfg, seed_models=None):
    kw = {'scanned_models': seed_models} if seed_models is not None else {}
    return sync_project_capability_matrix(root, effective_config=cfg, allow_live_probe=False, use_global_fallbacks=False, now_ts=100, **kw)

class U26ClosureTests(unittest.TestCase):
    def tearDown(self):
        from synodx import runtime_model_probe
        runtime_model_probe._CACHE.clear()

    def test_r25_b01_inflight_reconciliation_actor_switch_server_expected_actor_cas_and_missing_identity_fullpage(self):
        out = json.loads(_run_full(_PAGE + _B01_A))
        self.assertEqual((len(out['posts']), out['actor']), (1, 'actor-a'))
        out = json.loads(_run_full(_PAGE + _B01_B))
        self.assertEqual(len(out['posts']), 2)
        self.assertEqual((out['posts'][1]['idempotency_key'], out['posts'][1]['expected_actor_id']), (out['posts'][0]['idempotency_key'], 'actor-a'))
        self.assertIn('⛔', out['status'])
        self.assertIn('actor_conflict', out['status'])
        self.assertEqual(out['actor'], 'actor-a')
        self.assertEqual(_replay_actor_ledger([{'post': p, 'actor': 'actor-a'} for p in out['posts']]), 1)
        with self.assertRaises(SchedulerRoutingError) as caught:
            dashboard_scheduler_routes._check_expected_actor({'expected_actor_id': 'actor-a'}, {'actor_id': 'actor-b'})
        self.assertEqual((caught.exception.code, caught.exception.status_code), ('actor_conflict', 409))
        out = json.loads(_run_full(_PAGE + _B01_C))
        self.assertEqual((out['posts'], out['pending']), ([], {}))

    def test_r25_b02_capability_tier_precedence_downgrade_upgrade_unknown_and_override_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog, extras = _tier_fixture(root)
            _tier_sync(root, {}, [_tier_seed('tier_s2')])
            scan = _scan(root, {})
            self.assertEqual(next(m for m in scan['models'] if m['model_id'] == 'M1')['capability_tier'], 'tier_s3')
            self.assertEqual(_seats(root, scan['models'], extras, {})['hold']['code'], 'insufficient_distinct_audit_families')
            overrides = {'model_tier_overrides': {'M1': 'tier_s1'}}
            _tier_sync(root, overrides)
            row = load_project_capability_matrix(root)['models']['P:M1']
            self.assertEqual((row['capability_tier'], row['probed_capability_tier']), ('tier_s1', 'tier_s3'))
            self.assertIs(_seats(root, _scan(root, overrides)['models'], extras, overrides)['ok'], True)
            _tier_sync(root, {})
            scan = _scan(root, {})
            row = load_project_capability_matrix(root)['models']['P:M1']
            self.assertEqual((row['capability_tier'], row['probed_capability_tier']), ('tier_s3', 'tier_s3'))
            self.assertEqual(next(m for m in scan['models'] if m['model_id'] == 'M1')['capability_tier'], 'tier_s3')
            self.assertEqual(_seats(root, scan['models'], extras, {})['hold']['code'], 'insufficient_distinct_audit_families')
            _tier_sync(root, {}, [_tier_seed(None)])
            scan = _scan(root, {})
            self.assertIsNone(next(m for m in scan['models'] if m['model_id'] == 'M1')['capability_tier'])
            held = _seats(root, scan['models'], extras, {})
            self.assertEqual(held['skipped']['tier_unknown'], [{'pool': 'P', 'model': 'M1', 'probed_tier': None}])
            self.assertEqual(held['hold']['code'], 'insufficient_distinct_audit_families')
            write_json(catalog, {'models': [{'pool': 'P', 'model_id': 'M1', 'origin_family': 'old', 'observed_model_id': 'Old-M1', 'capability_tier': 'tier_s2'}]})
            _tier_sync(root, {}, [_tier_seed('tier_s1')])
            scan = _scan(root, {})
            self.assertEqual(next(m for m in scan['models'] if m['model_id'] == 'M1')['capability_tier'], 'tier_s1')
            ok = _seats(root, scan['models'], extras, {})
            self.assertIs(ok['ok'], True)
            self.assertEqual(len(ok['audit_seats']), 5)

    def test_r25_m01_safety_banner_uncollapses_during_inflight_refresh_and_on_wrong_project_response(self):
        self.assertEqual(json.loads(_run_full(_BANNER)), {'ok': True})

    def test_r25_m02_atomic_single_doc_quota_snapshot_and_unsuppressed_matrix_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g = root / 'g.json'
            doc_a = {'pools': {'P': {}}, 'models': {'P:M1': {'pool': 'P', 'model_id': 'M1', 'quota_exhausted': None}}}
            doc_b = {'pools': {'P': {}}, 'models': {'P:M1': {'pool': 'P', 'model_id': 'M1', 'quota_exhausted': True, 'quota_source': 'runtime_failure', 'quota_updated_at': 10}, 'P:M2': {'pool': 'P', 'model_id': 'M2', 'quota_exhausted': None}}}
            with mock.patch('synodx.dashboard_snapshot_service.load_project_capability_matrix', side_effect=[doc_a, doc_b]) as load:
                snap = build_dashboard_snapshot(root, global_config_path=g)
            self.assertEqual(load.call_count, 1)
            pool = next(row for row in snap['pools'] if row['backend_pool_id'] == 'P')
            self.assertIs(pool['quota_exhausted'], False)
            self.assertFalse(any(a['alert_id'] == 'pool_blocked:P' for a in snap['simple_mode_view']['safety_alerts']))
            write_json(root / '.synodx' / 'project-capability-matrix.json', '{broken')
            for gates in ({'P': False}, {}):
                with self.subTest(gates=gates):
                    cfg = root / ('cfg-' + str(len(gates)) + '.json')
                    write_json(cfg, {'schema': 'project-coop-config/1', 'pool_gates': gates})
                    snap = build_dashboard_snapshot(root, global_config_path=g, project_config_path=cfg)
                    alert = next(a for a in snap['simple_mode_view']['safety_alerts'] if a['alert_type'] == 'pool_blocked')
                    self.assertIs(alert['hideable'], False)
                    self.assertIn('project_capability_matrix_corrupt', alert['detail'])

    def test_r25_m03_preview_candidates_and_allocator_share_role_binding_prefixes_encoded_keys_and_model_pool_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, root2 = Path(tmp) / 'a', Path(tmp) / 'b'
            models = [{'pool': 'P', 'model_id': 'M1', 'origin_family': 'fam-p', 'capability_tier': 'tier_e1'}, {'pool': 'P:X', 'model_id': 'M1', 'origin_family': 'fam-x', 'capability_tier': 'tier_e1'}]
            guard = [{'pool': 'model', 'model_id': 'M0', 'origin_family': 'fam-m', 'capability_tier': 'tier_e1'}, {'pool': 'A', 'model_id': 'M0', 'origin_family': 'fam-a', 'capability_tier': 'tier_e1'}]
            for rootx, rows in ((root, models), (root2, guard)):
                write_json(rootx / '.synodx' / 'discovered-models.json', {'models': rows})
                write_json(rootx / '.synodx' / 'turn-executors.json', [executor(r['pool'], r['model_id']) for r in rows])
                for r in rows:
                    record_evidence(rootx, pool=r['pool'], model=r['model_id'], evidence_tier='verified_isolated_write', now_ts=1000, ttl_seconds=500)
            def alloc(rootx, binding):
                cfg = {'role_model_bindings': {'EXEC-E1': binding}}
                preview = build_preview_candidates(rootx, cfg, now_ts=1000)
                return allocate_diverse_topology(preview, exec_roles=('EXEC-E1',), audit_roles=(), now_ts=0, role_model_bindings=cfg['role_model_bindings'])
            def seats(rootx, rows, binding):
                quota = {(r['pool'], r['model_id']): {'quota_exhausted': False, 'credit_multiplier': 0.5} for r in rows}
                return dispatch_seats.select_seats(rootx, models=rows, selection_policy={'role_model_bindings': {'EXEC-E1': binding}}, executors=[executor(r['pool'], r['model_id']) for r in rows], exec_roles=('EXEC-E1',), audit_roles=(), now_ts=1000, quota_evidence=quota)
            for binding in ('model:M1', 'profile:P:M1', 'profile:P%3AX:M1'):
                with self.subTest(binding=binding):
                    a, s = alloc(root, binding), seats(root, models, binding)
                    self.assertIs(s['ok'], True, s)
                    self.assertEqual(a['exec_assignments']['EXEC-E1']['profile_id'], s['exec_seats'][0]['profile_id'])
            with self.assertRaises(AllocationHoldError) as caught:
                alloc(root2, 'model:M0')
            self.assertEqual(caught.exception.code, 'role_model_binding_ambiguous')
            amb = seats(root2, guard, 'model:M0')
            self.assertEqual((amb['ok'], amb['hold']['code']), (False, 'role_model_binding_ambiguous'))
            a, s = alloc(root2, 'profile:model:M0'), seats(root2, guard, 'profile:model:M0')
            self.assertEqual(a['exec_assignments']['EXEC-E1']['profile_id'], 'model:M0')
            self.assertIs(s['ok'], True, s)
            self.assertEqual(s['exec_seats'][0]['profile_id'], 'model:M0')

    def test_r25_g01_and_g02_blankline_bold_write_set_revocation_and_strict_missing_exec_or_unknown_audit_family(self):
        self.assertEqual(_extract_write_set('## Allowed Write Set\n- `tests/test_a.py`\n\n- Do not edit `tests/test_a.py`.\n'), set())
        self.assertEqual(_extract_write_set('## Allowed Write Set\n- `tests/test_a.py`\n- **Do not edit `tests/test_a.py`.**\n'), set())
        with tempfile.TemporaryDirectory() as tmp:
            repo, evidence, base = make_repo(Path(tmp))
            make_receipt(evidence, 'direct-1', 'task.md', 'tests/test_a.py')
            entry = add_commit(repo, 'tests/test_a.py', 1, 'direct-1', 'task.md', 'WP-U26-X')
            receipt = json.loads((evidence / 'direct-1.json').read_text(encoding='utf-8'))
            receipt['seats']['execution'] = []
            write_json(evidence / 'direct-1.json', receipt)
            seats = _seat_audit()
            seats[0]['family'] = 'unknown'
            write_json(evidence / 'dispatch-manifest.json', {'schema': 'dispatch-governance-manifest/1', 'commits': [entry], 'slice_id': 'AC-U26', 'base_commit': base, 'code_anchor_commit': entry['commit'], 'final_audit_seats': seats})
            result = verify_dispatch_governance(repo, base_commit=base, request_dir=evidence)
            self.assertIs(result['ok'], False)
            codes = {v['code'] for v in result['violations']}
            self.assertTrue({'execution_seat_missing', 'exec_profile_missing', 'audit_family_unknown'} <= codes, result)


if __name__ == '__main__':
    unittest.main()
