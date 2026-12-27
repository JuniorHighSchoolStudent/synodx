"""End-to-end regression closures for the audit-r30 review items."""
import json
import tempfile
import unittest
from pathlib import Path

from synodx.dashboard_snapshot_service import build_dashboard_snapshot, preview_dashboard_config
from synodx.dispatch_governance_gate import _extract_write_set
from synodx.store_project_capability_matrix import (
    load_project_known_quota, mark_project_model_quota, save_synced_project_matrix)
from tests.test_frontend_layout_fullpage import _run_full
from tests.test_s6_dispatch_gate_and_carry import (
    _baseline, _codes, _receipt, _save_receipt, _seat_audit, _verify)
from tests.test_u16_backend_and_gate import write_json
from tests.test_u28_closures import _JS, _model
from tests.test_u29_closures import _preview, _seed_models

_B01 = _JS + r"""
let actorNow='actor-b', keyTask='', keyOther='', tasks=0, resetCalls=0, turnsFail=false, phase='b01', out={};
const origRun=vm.runInNewContext;
vm.runInNewContext=function(code,ctx,opts){let hv;
  Object.defineProperty(ctx,'__coopMobileRoutingHook',{configurable:true,get(){return hv;},set(v){
    const a=v.attach;v.attach=function(ui){const c=a.call(v,ui),rk=c.resetKey;c.resetKey=function(){resetCalls++;return rk.apply(c,arguments);};return c;};hv=v;}});
  return origRun.call(vm,code,ctx,opts);};
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) { const n=++tasks;
    if (body.prompt==='task'&&!keyTask) keyTask=body.idempotency_key;
    if (body.prompt==='other'&&!keyOther) keyOther=body.idempotency_key;
    if (phase==='b01'&&n<=2) return response({error:'gateway_timeout'},504);
    return response({ok:true,turn:{turn_id:'t-new',status:'queued',project_id:'A',idempotency_key:body.idempotency_key}}); }
  if (url.includes('/turns')) return turnsFail?response({error:'x'},503):response(turnPage(actorNow,keyTask));
  if (url.includes('/scheduler/routing')) return routing(actorNow);
  return null;
};
await boot(); $('btn-voice-submit-help').click(); await settle();
$('voice-blurt-input').value='other'; $('voice-blurt-input').emit('input'); $('btn-voice-submit-help').click(); await settle();
assert.equal(posts().length,2);
const pending=JSON.parse(store.get('coop_pending_tx_v2')), vals=Object.values(pending);
assert.equal(vals.length,2); vals.forEach(t=>delete t.actor_id);
store.set('coop_pending_tx_v2',JSON.stringify(pending)); store.set('coop_pending_tx_v1',JSON.stringify({A:vals[0],A_other:vals[1]}));
bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle();
const patchStorage=()=>{ const st=window.sessionStorage, og=st.getItem, os=st.setItem, or=st.removeItem; let v2Sets=0, dead=false;
  const boom=()=>{ throw new Error('storage_outage'); };
  st.setItem=function(k,v){ if(dead) boom(); const r=os.call(st,k,v); if(k==='coop_pending_tx_v2'&&++v2Sets===1) dead=true; return r; };
  st.getItem=function(k){ if(dead) boom(); return og.call(st,k); };
  st.removeItem=function(k){ if(dead) boom(); return or.call(st,k); };
  return ()=>{ st.getItem=og; st.setItem=os; st.removeItem=or; }; };
const rkBefore=resetCalls, restore=patchStorage();
document.querySelector('.mob-clear-unattributed-tx').click(); await settle();
out.outage={status:$('mob-route-status').textContent,keyReset:resetCalls!==rkBefore};
restore(); bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle();
const keys=Object.values(JSON.parse(window.sessionStorage.getItem('coop_pending_tx_v2')||'{}')).map(t=>t.key).sort();
out.restored={keys,wal:window.sessionStorage.getItem('coop_tx_recovery_wal_v1'),posts:posts().length,status:$('mob-route-status').textContent};
out.keys={keyTask,keyOther};
store.clear(); calls.length=0; tasks=0; actorNow='actor-a'; turnsFail=true; phase='m04';
store.set('coop_tx_rollback_err_v1','1'); bootFullPage(); await settle(8); fill(); $('btn-voice-submit-help').click(); await settle(8);
out.lock={button:document.querySelector('.mob-recover-tx-lock')!=null,status:$('mob-route-status').textContent};
document.querySelector('.mob-recover-tx-lock').click(); await settle();
out.lockFail={status:$('mob-route-status').textContent,flag:window.sessionStorage.getItem('coop_tx_rollback_err_v1')};
turnsFail=false; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await settle(10);
$('btn-voice-submit-help').click(); await settle();
document.querySelector('.mob-recover-tx-lock').click(); await settle();
out.unlocked={status:$('mob-route-status').textContent,flag:window.sessionStorage.getItem('coop_tx_rollback_err_v1')};
$('btn-voice-submit-help').click(); await settle();
out.normal={posts:posts().length,status:$('mob-route-status').textContent};
console.log(JSON.stringify(out));
"""
_M03 = _JS + r"""
let getMode='ok', holdNext=false, pending=null;
const alert={alert_id:'pool_blocked:P',alert_type:'pool_blocked',severity:'high',title:'quota_exhausted',detail:'quota_exhausted',hideable:false};
const snapData=alerts=>({project_id:'A',projects:['A'],config_view:{project_sha256:'1'.repeat(64),effective_digest:'1'.repeat(64),effective:{mode:'observe',watchdog_idle_timeout_sec:220,watchdog_wall_timeout_sec:900}},swimlane_topology:{lanes:[],nodes:[],edges:[]},pools:[],simple_mode_view:{alerts_state:'ok',non_hideable_enforced:true,safety_alerts:alerts}});
const snap=alerts=>response(snapData(alerts));
const box=()=>{const el=$('simple-safety-alerts'),html=el.innerHTML;return{empty:el.getAttribute('data-empty'),unverified:html.includes('安全状态暂不可核验'),quota:html.includes('quota_exhausted')};};
handle=url=>{ if (!url.includes('/snapshot')) return null;
  if (holdNext) { holdNext=false; return new Promise(res=>{ pending=res; }); }
  if (getMode==='503') return response({error:'x'},503);
  if (getMode==='alerts') return snap([alert,{}]);
  return snap([]); };
const push=data=>streams.at(-1).dispatchEvent({type:'snapshot',data:JSON.stringify(data)});
bootFullPage(); await settle(8); const out={initial:box()};
holdNext=true; streams.at(-1).dispatchEvent({type:'caught_up'}); await wait();
out.loading=box(); push(snapData([])); await wait(); out.sseWhilePending=box();
pending(response({error:'x'},503)); await settle(8); out.failed=box();
getMode='ok'; streams.at(-1).dispatchEvent({type:'caught_up'}); await settle(8); out.recovered=box();
holdNext=true; streams.at(-1).dispatchEvent({type:'caught_up'}); await wait();
push(snapData([])); await wait(); getMode='503'; pending(snap([alert,{}])); await settle(12);
out.stale=box(); console.log(JSON.stringify(out));
"""

def _u31_cand(model):
    pool, name, tier = model['pool'], model['model_id'], model['capability_tier']
    is_exec = tier.startswith('tier_e')
    return {'profile_id': f'{pool}:{name}', 'runtime_id': pool, 'model_id': name,
            'exact_model_id': name, 'origin_family': model['origin_family'], 'backend_pool_id': pool,
            'permission_set_id': 'verified_isolated_worktree_write' if is_exec else 'readonly_zero_shell_zero_write',
            'model_source': 'official', 'tier': tier, 'expires_at': 100, 'preview_only': True,
            'evidence_tier': 'verified_isolated_write' if is_exec else 'verified_readonly_invocation',
            'handshake_passed': True, 'available': True, 'quota_exhausted': False,
            'credit_multiplier': 0.2 if is_exec else 0.5, 'evidence_verified': False}


def _explicit_preview(root, patch, rows):
    path = root / 'candidates.json'
    write_json(path, rows)
    return preview_dashboard_config(root, patch, global_config_path=root / 'g.json', project_config_path=root / 'p.json', candidates_path=path)['allocation_preview']


def _m02_save(root, models, now_ts):
    save_synced_project_matrix(root, project_id='A', config_digest='d', pools={'P': {}}, models=models, now_ts=now_ts)


def _m02_healthy(model):
    return {'pool': 'P', 'model_id': model, 'quota_exhausted': False, 'quota_source': 'live_probe', 'quota_updated_at': 100, 'quota_verified_at': 100}


def _m02_snapshot(root, config):
    snap = build_dashboard_snapshot(root, global_config_path=root / 'g.json', project_config_path=config)
    pool = next(row for row in snap['pools'] if row['backend_pool_id'] == 'P')
    alerts = [row for row in snap['simple_mode_view']['safety_alerts'] if row['alert_id'] == 'pool_blocked:P']
    return pool, alerts


def _receipt_fixture(mutate):
    with tempfile.TemporaryDirectory() as tmp:
        fx = _baseline(Path(tmp))
        receipt = _receipt(fx)
        mutate(receipt)
        _save_receipt(fx, receipt)
        return _verify(fx)


class U31ClosureTests(unittest.TestCase):
    def test_r30_b01_and_m04_wal_sustained_storage_outage_and_controlled_lock_recovery(self):
        out = json.loads(_run_full(_B01))
        key_task, key_other = out['keys']['keyTask'], out['keys']['keyOther']
        self.assertTrue(key_task and key_other and key_task != key_other)
        outage = out['outage']
        self.assertTrue(outage['status'].startswith('⛔'))
        self.assertFalse(outage['keyReset'])
        restored = out['restored']
        self.assertEqual(restored['keys'], sorted([key_task, key_other]))
        self.assertIsNone(restored['wal'])
        self.assertEqual(restored['posts'], 2)
        self.assertTrue(restored['status'].startswith('⛔'))
        lock = out['lock']
        self.assertTrue(lock['button'])
        self.assertTrue(lock['status'].startswith('⛔'))
        lock_fail = out['lockFail']
        self.assertTrue(lock_fail['status'].startswith('⛔'))
        self.assertEqual(lock_fail['flag'], '1')
        unlocked = out['unlocked']
        self.assertIsNone(unlocked['flag'])
        self.assertTrue(unlocked['status'].startswith('✅'))
        self.assertEqual(out['normal']['posts'], 1)
        self.assertNotIn('⛔', out['normal']['status'])

    def test_r30_m01_explicit_candidates_preview_respects_effective_quorum(self):
        patch = {'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2}
        execs = [_model('PX', 'E1', 'fe1', 'tier_e1'), _model('PY', 'E2', 'fe2', 'tier_e2')]
        for count, ok, hold in ((3, False, 'insufficient_cross_family_audit_pool'), (5, True, None)):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = execs + [_model(f'S{i}', f'A{i}', f'fa{i}', 'tier_s1')
                                  for i in range(1, count + 1)]
                _seed_models(root, models)
                rows = [_u31_cand(row) for row in models]
                auto = _preview(root, patch)['allocation_preview']
                explicit = _explicit_preview(root, patch, rows)
                for result in (auto, explicit):
                    self.assertIs(result['ok'], ok)
                    self.assertEqual(result['hold_reason'], hold)
                    if ok:
                        self.assertEqual(len(result['allocation']['audit_assignments']), 5)

    def test_r30_m02_empty_discovery_uses_full_historical_model_universe_for_pool_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'project.json'
            write_json(config, {'schema': 'project-coop-config/1', 'pool_gates': {'P': False}})
            _m02_save(root, {'P:M1': _m02_healthy('M1'), 'P:M2': _m02_healthy('M2')}, 100)
            mark_project_model_quota(root, 'P', 'M1', quota_exhausted=True,
                                     source='runtime_failure', now_ts=150)
            _m02_save(root, {}, 200)
            pool, alerts = _m02_snapshot(root, config)
            self.assertEqual((pool['quota_exhausted'], pool['partial_quota_exhausted']), (False, True))
            self.assertEqual(alerts, [])
            rows = {'P:M1': {'pool': 'P', 'model_id': 'M1', 'quota_exhausted': True,
                             'quota_source': 'runtime_failure', 'quota_updated_at': 150,
                             'quota_verified_at': 100},
                    'P:M3': {'pool': 'P', 'model_id': 'M3', 'quota_exhausted': None}}
            _m02_save(root, rows, 210)
            _m02_save(root, {}, 220)
            pool, alerts = _m02_snapshot(root, config)
            self.assertEqual((pool['quota_exhausted'], alerts), (False, []))
            known = load_project_known_quota(root)
            self.assertIs(known.get(('P', 'M1'), {}).get('quota_exhausted'), True)
            self.assertIs(known.get(('P', 'M2'), {}).get('quota_exhausted'), False)
            self.assertNotIn(('P', 'M3'), known)
            for index, model in enumerate(('M1', 'M2', 'M3'), 1):
                mark_project_model_quota(root, 'P', model, quota_exhausted=True,
                                         source='runtime_failure', now_ts=300 + index)
            _m02_save(root, {}, 400)
            pool, alerts = _m02_snapshot(root, config)
            self.assertIs(pool['quota_exhausted'], True)
            self.assertEqual([(row['alert_id'], row['hideable']) for row in alerts],
                             [('pool_blocked:P', False)])

    def test_r30_m03_get_sse_interleaving_keeps_banner_open_and_preserves_valid_alerts(self):
        out = json.loads(_run_full(_M03))
        self.assertEqual(out['initial'], {'empty': '1', 'unverified': False, 'quota': False})
        self.assertEqual(out['loading']['empty'], '0')
        self.assertEqual(out['sseWhilePending']['empty'], '0')
        self.assertEqual(out['failed'], {'empty': '0', 'unverified': True, 'quota': False})
        self.assertEqual(out['recovered']['empty'], '1')
        self.assertEqual(out['stale'], {'empty': '0', 'unverified': True, 'quota': True})

    def test_r30_g01_g02_g03_restriction_sections_audit_attestation_and_exec_allocation_parity(self):
        head = '## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n\n'
        cases = (('No changes permitted.', set()),
                 ('This entire write set is revoked, starting with tests/test_a.py.', set()),
                 ('## Restrictions\n- Do not edit `tests/test_a.py`.', {'tests/test_b.py'}),
                 ('## Forbidden Files\n- `tests/test_a.py`', {'tests/test_b.py'}))
        for suffix, expected in cases:
            self.assertEqual(_extract_write_set(head + suffix), expected, suffix)
        for field, value in (('pool', ' grok-pool '), ('profile_id', ' grok-pool:m ')):
            with self.subTest(disabled_field=field), tempfile.TemporaryDirectory() as tmp:
                fx = _baseline(Path(tmp))
                seats = _seat_audit()
                seats[0][field] = value
                result = _verify(fx, disabled_pools=['grok-pool'], final_audit_seats=seats)
                self.assertIs(result['ok'], False)
                self.assertIn('disabled_pool_used', _codes(result))

        def unattested(receipt):
            receipt['allocation'] = {'audit_assignments': {'REVIEW-SPEC': {
                'pool': 'pool-ok', 'profile_id': 'pool-ok:model-1', 'family': 'fam-1',
                'tier': 'tier_s1', 'evidence_tier': 'verified_readonly_invocation'}}}

        result = _receipt_fixture(unattested)
        self.assertIs(result['ok'], False)
        self.assertIn('audit_seat_unverified', _codes(result))

        def mutated(receipt):
            receipt['seats']['execution'][0]['model'] = 'mutated'
            receipt['allocation'] = {'exec_assignments': {'EXEC-E1': {
                'backend_pool_id': 'pool-ok', 'model_id': 'm', 'profile_id': 'pool-ok:m',
                'origin_family': 'fam-exec'}}}

        result = _receipt_fixture(mutated)
        self.assertIs(result['ok'], False)
        self.assertIn('execution_seat_identity_inconsistent', _codes(result))


if __name__ == '__main__':
    unittest.main()
