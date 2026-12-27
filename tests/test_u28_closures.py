"""Wave U28 adversarial regressions for all R27 closures."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.capability_discovery_allocator import allocate_diverse_topology
from synodx.capability_evidence_ledger import record_evidence
from synodx.dashboard_preview_candidates import build_preview_candidates
from synodx.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.dashboard_turn_routes import _lookup_one_key
from synodx.dispatch_governance_gate import _check_audit_seats, _extract_write_set
from synodx.dispatch_seats import select_seats
from synodx.layered_config_manager import GLOBAL_ONLY_CONFIG_FIELDS, preview_config_patch
from synodx.mobile_task_turn_approval import (compute_request_payload_digest,
    create_idempotent_turn, deterministic_session_id, deterministic_turn_id)
from synodx.runtime_model_probe import load_probe_specs
from synodx.store_project_capability_matrix import save_synced_project_matrix
from tests.test_allocator_tier_and_pruning import audit, entry
from tests.test_frontend_layout_fullpage import _run_full
from tests.test_u16_backend_and_gate import executor, write_json

_JS = r"""
const settle = async (n=5) => { for (let i=0;i<n;i++) await wait(); };
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
const fill = () => { $('voice-turn-mode').value='work'; $('voice-turn-mode').emit('change'); $('voice-blurt-input').value='task'; $('voice-blurt-input').emit('input'); };
const boot = async () => { bootFullPage(); await settle(6); fill(); };
const turnPage = (actor,key,rows=[],lookup=null) => ({ok:true,project_id:'A',actor_id:actor,actor_verifiable:true,turns:rows,pending_approvals:[],total_turns:rows.length,has_more:false,key_lookup:key?{[key]:lookup}:{},has_unreadable_turns:false});
const routing = actor => response({ok:true,project_id:'A',actor_id:actor,actor_verifiable:true,projects,project_sha256:'f'.repeat(64),scheduler_routing:sr('approval_gated'),executor_inspection:{available_pools:['pool-A'],executors:[]}});
"""
_B01 = _JS + r"""
let actorNow='actor-a', origKey='', actors=[], blocked=[];
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) { actors.push(actorNow); if (!origKey) origKey=body.idempotency_key; return response({error:'gateway_timeout'},504); }
  if (url.includes('/turns')) return response(turnPage(actorNow,origKey));
  if (url.includes('/scheduler/routing')) return routing(actorNow);
  return null;
};
await boot(); $('btn-voice-submit-help').click(); await settle(); assert.equal(posts().length,1); assert(origKey);
const tx=Object.values(JSON.parse(store.get('coop_pending_tx_v2')))[0]; delete tx.actor_id;
store.set('coop_pending_tx_v1',JSON.stringify({A:tx})); store.set('coop_pending_tx_v2','{}'); actorNow='actor-b';
for (let round=0;round<2;round++) {
  await boot(); $('btn-voice-submit-help').click(); await settle();
  blocked.push({count:posts().length,status:$('mob-route-status').textContent,button:!!document.querySelector('.mob-clear-unattributed-tx')});
  if (round===0) { const v2=JSON.parse(store.get('coop_pending_tx_v2')); Object.values(v2)[0].actor_id=''; store.set('coop_pending_tx_v2',JSON.stringify(v2)); }
}
document.querySelector('.mob-clear-unattributed-tx').click(); $('btn-voice-submit-help').click(); await settle();
assert.equal(posts().length,2); assert.notEqual(posts()[1].idempotency_key,origKey);
console.log(JSON.stringify({posts:posts(),actors,origKey,blocked}));
"""
_M01 = _JS + r"""
let origKey='', probe=false;
const u=()=>({turn_id:'t-unattributed',project_id:'A',idempotency_key:origKey,prompt:'task',mode:'work',route:'approval_gated',approval_required:true,requested_pool:'__follow_default__',expected_revision:REV_A,revision:REV_A,status:'completed'});
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) { origKey=body.idempotency_key; return response({error:'gateway_timeout'},504); }
  if (url.includes('/turns')) { const rows=probe?[...Array.from({length:12},(_,i)=>({...u(),turn_id:'t-fill-'+i,idempotency_key:'k-'+i,created_actor_id:'actor-a'})),u()]:[u()]; return response(turnPage('actor-a',origKey,rows,probe?u():'unverifiable')); }
  if (url.includes('/scheduler/routing')) return routing('actor-a');
  return null;
};
await boot(); $('btn-voice-submit-help').click(); await settle(8);
const kept=Object.values(JSON.parse(store.get('coop_pending_tx_v2')||'{}')).some(t=>t.key===origKey);
const result={kept,draft:$('voice-blurt-input').value,confirmed:$('mob-route-status').textContent.includes('已对账确认原请求已创建')};
probe=true; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await settle(10);
result.pwaRejected=!$('mobile-recent-feedback').innerHTML.includes('t-unattributed');
console.log(JSON.stringify(result));
"""
_MINOR3 = _JS + r"""
let actorNow='actor-a', origKey='', release=null;
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) { const n=posts().length; if (!origKey) origKey=body.idempotency_key; if (n===1) return response({error:'gateway_timeout'},504); if (n===2) return response({error:'actor_conflict'},409); return response({ok:true,turn:{turn_id:'t-new',status:'queued',project_id:'A',idempotency_key:body.idempotency_key}}); }
  if (url.includes('/turns')) return response(turnPage(actorNow,origKey));
  if (url.includes('/scheduler/routing')) return routing(actorNow);
  return null;
};
await boot(); $('btn-voice-submit-help').click(); await settle();
const proto=Object.getPrototypeOf(window.__coopMobileRoutingHook.refresh('A')), originalThen=proto.then; await settle();
proto.then=function(onOk,onErr) { if (String(onOk).includes('mySeq === dispSeq')) return originalThen.call(this,()=>{release=onOk;},onErr); return originalThen.call(this,onOk,onErr); };
$('btn-voice-submit-help').click(); await settle(8); assert.equal(posts().length,2); assert(release);
$('voice-blurt-input').value='newer'; $('voice-blurt-input').emit('input'); $('btn-voice-submit-help').click(); await settle(8);
const newer=$('mob-route-status').textContent; proto.then=originalThen; release(); await settle(8);
console.log(JSON.stringify({newer,status:$('mob-route-status').textContent,count:posts().length}));
"""
_BANNER = _JS + r"""
let mode='ok';
const alert={alert_id:'pool_blocked:P',alert_type:'pool_blocked',severity:'high',title:'quota_exhausted',detail:'quota_exhausted',hideable:false};
handle = url => {
  if (!url.includes('/snapshot')) return null;
  const smv=mode==='ok'?{safety_alerts:[alert]}:mode==='state'?{alerts_state:'error',safety_alerts:[]}:{ok:false,error:'failed',safety_alerts:[]};
  return response({project_id:'A',projects:['A'],config_view:{project_sha256:'1'.repeat(64),effective_digest:'1'.repeat(64),effective:{mode:'observe',watchdog_idle_timeout_sec:220,watchdog_wall_timeout_sec:900}},swimlane_topology:{lanes:[],nodes:[],edges:[]},pools:[],simple_mode_view:smv});
};
bootFullPage(); await settle(8); assert.match($('simple-safety-alerts').innerHTML,/quota_exhausted/);
for (const bad of ['state','error']) {
  mode=bad; window.dispatchEvent(new CustomEvent('coop:config-applied')); await settle(8);
  assert.equal($('simple-safety-alerts').getAttribute('data-empty'),'0'); assert.match($('simple-safety-alerts').innerHTML,/安全状态暂不可核验/); assert.match($('simple-safety-alerts').innerHTML,/quota_exhausted/);
}
console.log(JSON.stringify({ok:true}));
"""


def _ledger(entries):
    with tempfile.TemporaryDirectory() as tmp:
        ledger = {}
        for post, actor in entries:
            sid = deterministic_session_id(actor, post['project_id'], None)
            digest = compute_request_payload_digest(project_id=post['project_id'], actor_id=actor,
                session_id=sid, route=post['route'] or 'direct_turn', mode=post['mode'], prompt=post['prompt'],
                requested_pool=post['requested_pool'], expected_revision=post['expected_revision'])
            tid = deterministic_turn_id(post['project_id'], actor, post['idempotency_key'])
            create_idempotent_turn(tmp, turn_id=tid, payload_digest=digest, expected_revision=post['expected_revision'],
                live_revision=post['expected_revision'], read_turn=lambda t, strict_corrupt=False: ledger.get(t),
                write_turn=lambda t=tid, d=digest: ledger.setdefault(t, {'turn_id': t, 'request_payload_digest': d}))
        return ledger


def _model(pool, model, family, tier):
    return {'pool': pool, 'model_id': model, 'origin_family': family, 'capability_tier': tier}


def _seed(root, models):
    write_json(root / '.synodx' / 'discovered-models.json', {'models': models})
    write_json(root / '.synodx' / 'turn-executors.json', [executor(m['pool'], m['model_id']) for m in models if m['capability_tier'].startswith('tier_e')])
    for row in models:
        evidence = 'verified_isolated_write' if row['capability_tier'].startswith('tier_e') else 'verified_readonly_invocation'
        record_evidence(root, pool=row['pool'], model=row['model_id'], evidence_tier=evidence, now_ts=1000, ttl_seconds=500)


def _select(root, models, config, execs=('EXEC-E1',), audits=(), exhausted=(), prior_audit=None, limits=None):
    quota = {(m['pool'], m['model_id']): {'quota_exhausted': (m['pool'], m['model_id']) in exhausted, 'credit_multiplier': 0.5} for m in models}
    executors = []
    for m in models:
        row = executor(m['pool'], m['model_id'])
        if not m['capability_tier'].startswith('tier_e'):
            row['modes'] = ['ask']
            row['declared_readonly'] = True
        executors.append(row)
    policy = {key: value for key, value in config.items() if key != 'pool_concurrency_limits'}
    return select_seats(root, models=models, selection_policy=policy, executors=executors, exec_roles=execs,
        audit_roles=audits, now_ts=1000, quota_evidence=quota, prior_audit_usage=prior_audit,
        pool_concurrency_limits=limits, wave_scoped_concurrency=True)


def _both(root, models, config, execs=('EXEC-E1',), audits=(), exhausted=(), limits=None):
    global_path = root / 'global.json'
    global_only = {key: value for key, value in config.items() if key in GLOBAL_ONLY_CONFIG_FIELDS}
    project_patch = {key: value for key, value in config.items() if key not in GLOBAL_ONLY_CONFIG_FIELDS}
    if global_only:
        write_json(global_path, {'schema': 'user-global-config/1', **global_only})
    candidates = build_preview_candidates(root, config, now_ts=1000, global_config_path=global_path)
    patch = project_patch if project_patch else config
    scope = 'project' if project_patch else 'global'
    preview = preview_config_patch(root, patch, target_scope=scope, candidates=candidates,
        exec_roles=execs, audit_roles=audits,
        global_config_path=global_path, project_config_path=root / 'project.json')
    return preview['allocation_preview'], _select(root, models, config, execs, audits, exhausted, limits=limits)


def _quota_matrix(root, pool='P', model='M1'):
    rows = {f'{pool}:{model}': {'pool': pool, 'model_id': model, 'quota_exhausted': True, 'quota_source': 'runtime_failure', 'quota_updated_at': 100},
            f'{pool}:M2': {'pool': pool, 'model_id': 'M2', 'quota_exhausted': False, 'quota_source': 'live_probe', 'quota_updated_at': 100, 'quota_verified_at': 100}}
    save_synced_project_matrix(root, project_id='A', config_digest='d', pools={pool: {}}, models=rows, now_ts=100)
    save_synced_project_matrix(root, project_id='A', config_digest='d', pools={pool: {}}, models={f'{pool}:{model}': rows[f'{pool}:{model}']}, now_ts=200)


class U28ClosureTests(unittest.TestCase):
    def test_r27_b01_unattributed_tx_blocks_cross_actor_reuse_until_manual_recovery(self):
        out = json.loads(_run_full(_B01))
        self.assertEqual([row['count'] for row in out['blocked']], [1, 1])
        self.assertTrue(all(row['status'].startswith('⛔') and row['button'] for row in out['blocked']))
        self.assertEqual(len(_ledger([(out['posts'][0], out['actors'][0])])), 1)
        self.assertEqual(len(_ledger(list(zip(out['posts'], out['actors'])))), 2)
        self.assertNotEqual(out['posts'][1]['idempotency_key'], out['origKey'])

    def test_r27_m01_missing_actor_or_unverifiable_lookup_keeps_pending_and_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            turn = {'turn_id': 't', 'project_id': 'A', 'idempotency_key': 'origKey', 'status': 'completed'}
            self.assertEqual(_lookup_one_key(Path(tmp), [turn], 'A', 'actor-a', 'origKey', 0), 'unverifiable')
        out = json.loads(_run_full(_M01))
        self.assertEqual((out['kept'], out['draft'], out['confirmed'], out['pwaRejected']), (True, 'task', False, True))
        stale = json.loads(_run_full(_MINOR3))
        self.assertEqual((stale['count'], stale['status']), (3, stale['newer']))
        self.assertNotIn('actor_conflict', stale['status'])

    def test_r27_m02_wave_pressure_projection_and_empty_prior_audit_preservation(self):
        rows = [entry('codebuddy:M0', 'f0', pool='codebuddy-pool', tier='tier_e1'),
                audit('doubao:M1', 'f1', pool='doubao-pool'), audit('codebuddy:M2', 'f2', pool='codebuddy-pool')]
        out = allocate_diverse_topology(rows, exec_roles=('EXEC-E1',), audit_roles=('R1', 'R2'),
            prior_pool_usage={'codebuddy-pool': 10}, prior_audit_usage={'doubao-pool': 9}, wave_scoped_concurrency=True)
        self.assertEqual(out['cumulative_backend_pool_usage'], {'codebuddy-pool': 11})
        self.assertEqual(out['cumulative_audit_pool_usage'], {'codebuddy-pool': 1, 'doubao-pool': 10})
        with tempfile.TemporaryDirectory() as tmp, mock.patch('synodx.dispatch_seats.allocate_diverse_topology', wraps=allocate_diverse_topology) as alloc:
            root = Path(tmp)
            exec_model = [_model('codebuddy-pool', 'M0', 'f0', 'tier_e1')]
            _seed(root, exec_model)
            prior = {}
            _select(root, exec_model, {}, prior_audit=prior)
            self.assertIs(alloc.call_args.kwargs['prior_audit_usage'], prior)

    def test_r27_m03_and_m04_role_binding_prefilter_catalog_and_preview_wave_parity(self):
        models = [_model('model', 'M0', 'fam-m', 'tier_e1'), _model('A', 'M0', 'fam-a', 'tier_e1')]
        cases = [('model:M0', False, False, 'role_model_binding_ambiguous'), ('model:M0', True, False, 'role_model_binding_ambiguous'),
                 ('model:M0', False, True, 'role_model_binding_ambiguous'), ('profile:model:M0', True, False, 'role_model_binding_unsatisfied')]
        for binding, exhausted, disabled, code in cases:
            with self.subTest(binding=binding, exhausted=exhausted, disabled=disabled), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _seed(root, models)
                config = {'role_model_bindings': {'EXEC-E1': binding}, 'pool_gates': {'model': not disabled}, 'enforce_pool_gates': True}
                if exhausted:
                    _quota_matrix(root, 'model', 'M0')
                preview, selected = _both(root, models, config, exhausted={('model', 'M0')} if exhausted else ())
                self.assertEqual((preview['hold_reason'], selected['hold']['code']), (code, code))
        models = [_model('codebuddy-pool', 'E1', 'fe1', 'tier_e1'), _model('doubao-pool', 'E2', 'fe2', 'tier_e2'),
                  _model('codex-pool', 'A1', 'fa1', 'tier_s1')] + [_model('doubao-pool', f'A{i}', f'fa{i}', 'tier_s1') for i in range(2, 5)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed(root, models)
            preview, selected = _both(root, models, {'pool_concurrency_limits': {'doubao-pool': 3}},
                ('EXEC-E1', 'EXEC-E2'), ('R1', 'R2', 'S1', 'S2'), limits={'doubao-pool': 3})
            self.assertTrue(preview['ok'] and selected['ok'])

    def test_r27_m05_abnormal_simple_projection_and_retired_model_quota_isolation(self):
        self.assertEqual(json.loads(_run_full(_BANNER)), {'ok': True})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _quota_matrix(root)
            config = root / 'project.json'
            write_json(config, {'schema': 'project-coop-config/1', 'enforce_pool_gates': True, 'pool_gates': {'P': False}})
            snap = build_dashboard_snapshot(root, global_config_path=root / 'global.json', project_config_path=config)
            pool = next(row for row in snap['pools'] if row['backend_pool_id'] == 'P')
            alert = next(row for row in snap['simple_mode_view']['safety_alerts'] if row['alert_type'] == 'pool_blocked')
            self.assertTrue(pool['quota_exhausted'] and not alert['hideable'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_json(root / '.synodx' / 'model-probes.json', {'schema': 'model-probes/1', 'probes': [{'pool': 'p1', 'source': None, 'parse': {}}]})
            fallback = root / 'fallback.json'
            spec = {'source': {'kind': 'command'}, 'parse': {'kind': 'lines_regex'}}
            write_json(fallback, {'schema': 'model-probes/1', 'probes': [{'pool': pool, **spec} for pool in ('p1', 'p2')]})
            self.assertEqual([row['pool'] for row in load_probe_specs(root, fallback_paths=(fallback,))], ['p2'])

    def test_r27_g01_and_g02_paragraph_revocation_and_duplicate_audit_profile(self):
        head = '## Allowed Write Set\n- `tests/test_a.py`\n\n'
        for denial in ('Do not edit any of the files listed above.', 'All files above are read-only.', 'Do not edit\n`tests/test_a.py`'):
            self.assertEqual(_extract_write_set(head + denial), set())
        self.assertEqual(_extract_write_set(head + 'Do NOT create, delete, or modify any other files.'), {'tests/test_a.py'})
        seats = [{'role': f'R{i}', 'pool': 'codebuddy-pool', 'model': 'step-5', 'family': family, 'tier': 'tier_s1'}
                 for i, family in enumerate(('stepfun-step', 'minimax'), 1)]
        receipt = {'seats': {'audit': [dict(seats[0])]}}
        violations = []
        _check_audit_seats({'final_audit_seats': seats}, [receipt], set(), violations)
        self.assertTrue({'duplicate_audit_seat_profile', 'audit_seat_family_mismatch'} <= {v['code'] for v in violations})


if __name__ == '__main__':
    unittest.main()
