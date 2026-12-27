"""End-to-end regressions for Wave U32 R31 and cross-model audit closures."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.dashboard_preview_candidates import preview_audit_roles
from synodx.dashboard_snapshot_service import build_dashboard_snapshot, preview_dashboard_config
from synodx.dispatch_governance_gate import _extract_write_set, verify_dispatch_governance
from synodx.layered_config_manager import load_effective_config as _real_load
from synodx.store_project_capability_matrix import load_project_capability_matrix, mark_project_model_quota, save_synced_project_matrix
from tests.test_frontend_layout_fullpage import _run_full
from tests.test_s6_dispatch_gate_and_carry import _baseline, _codes, _receipt, _save_receipt, _verify
from tests.test_u16_backend_and_gate import write_json
from tests.test_u28_closures import _JS, _model
from tests.test_u29_closures import _preview, _seed_models
from tests.test_u31_closures import _explicit_preview, _receipt_fixture, _u31_cand

_B01 = _JS + r"""
let actorNow='actor-a', keyTask='', keyOther='', tasks=0, turnsMode='ok', out={};
const truncPage=()=>({ok:true,project_id:'A',actor_id:actorNow,actor_verifiable:true,turns:Array.from({length:100},(_,i)=>({turn_id:'t-old-'+i,project_id:'A',idempotency_key:'k-old-'+i,prompt:'task',mode:'work',route:'approval_gated',approval_required:true,requested_pool:'__follow_default__',expected_revision:REV_A,revision:REV_A,created_actor_id:actorNow,status:'completed'})),pending_approvals:[],total_turns:120,has_more:true,key_lookup:{},has_unreadable_turns:false});
handle=(url,id,body)=>{
  if(url.includes('/scheduler/dispatch')){ const n=++tasks; if(body.prompt==='task'&&!keyTask) keyTask=body.idempotency_key; if(body.prompt==='other'&&!keyOther) keyOther=body.idempotency_key;
    if(n<=2) return response({error:'gateway_timeout'},504);
    return response({ok:true,turn:{turn_id:'t-new',status:'queued',project_id:'A',idempotency_key:body.idempotency_key}}); }
  if(url.includes('/turns')) return response(turnsMode==='trunc'?truncPage():turnPage(actorNow,keyTask));
  if(url.includes('/scheduler/routing')) return routing(actorNow); return null; };
await boot(); $('btn-voice-submit-help').click(); await settle();
$('voice-blurt-input').value='other'; $('voice-blurt-input').emit('input'); $('btn-voice-submit-help').click(); await settle();
assert.equal(posts().length,2); out.keys={keyTask,keyOther};
const pending=JSON.parse(store.get('coop_pending_tx_v2')), vals=Object.values(pending); assert.equal(vals.length,2);
vals.forEach(t=>delete t.actor_id); store.set('coop_pending_tx_v2',JSON.stringify(pending)); store.set('coop_pending_tx_v1',JSON.stringify({A:vals[0],A_other:vals[1]}));
actorNow='actor-b'; bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle();
const patchStorage=()=>{ const st=window.sessionStorage, og=st.getItem, os=st.setItem, or=st.removeItem; let armed=false, hit=false; const boom=()=>{throw new Error('storage_outage');};
  st.removeItem=function(k){ if(hit) boom(); const r=or.call(st,k); if(k==='coop_tx_recovery_wal_v1') armed=true; return r; };
  st.getItem=function(k){ if(armed&&k==='coop_tx_recovery_wal_v1'&&!hit){hit=true; boom();} if(hit) boom(); return og.call(st,k); };
  st.setItem=function(k,v){ if(hit) boom(); return os.call(st,k,v); }; return ()=>{ st.getItem=og; st.setItem=os; st.removeItem=or; }; };
const restore=patchStorage(); document.querySelector('.mob-clear-unattributed-tx').click(); await settle();
out.b01click={status:$('mob-route-status').textContent};
restore(); bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle();
out.b01reload={posts:posts().length,keys:posts().map(p=>p.idempotency_key),flag:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),status:$('mob-route-status').textContent};
store.clear(); calls.length=0; tasks=0; turnsMode='trunc'; store.set('coop_tx_rollback_err_v1','1');
bootFullPage(); await settle(8); fill(); $('btn-voice-submit-help').click(); await settle();
out.lockBtn=!!document.querySelector('.mob-recover-tx-lock'); document.querySelector('.mob-recover-tx-lock').click(); await settle();
out.m05trunc={flag:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),status:$('mob-route-status').textContent};
turnsMode='ok'; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await settle(10); $('btn-voice-submit-help').click(); await settle();
const st=window.sessionStorage, os=st.setItem; st.setItem=function(){ throw new Error('QuotaExceededError'); };
document.querySelector('.mob-recover-tx-lock').click(); await settle();
out.m05quota={flag:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),status:$('mob-route-status').textContent};
st.setItem=os; $('btn-voice-submit-help').click(); await settle(); document.querySelector('.mob-recover-tx-lock').click(); await settle();
out.m05ok={flag:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),status:$('mob-route-status').textContent};
const before=posts().length; $('btn-voice-submit-help').click(); await settle();
out.m05post={before,after:posts().length,status:$('mob-route-status').textContent}; console.log(JSON.stringify(out));
"""
_M04 = _JS + r"""
let phase='c1', getN=0, pending=null, hold=false;
const al=id=>({alert_id:id,alert_type:'pool_blocked',severity:'high',title:'t',detail:'d',hideable:false});
const snap=alerts=>({project_id:'A',projects:['A'],config_view:{project_sha256:'1'.repeat(64),effective_digest:'1'.repeat(64),effective:{mode:'observe',watchdog_idle_timeout_sec:220,watchdog_wall_timeout_sec:900}},swimlane_topology:{lanes:[],nodes:[],edges:[]},pools:[],simple_mode_view:{alerts_state:'ok',non_hideable_enforced:true,safety_alerts:alerts}});
handle=url=>{ if(!url.includes('/snapshot')) return null; const n=++getN;
  if(phase==='c1'){ if(hold&&n===2){hold=false; return new Promise(r=>pending=r);} return response(snap([])); }
  if(n===1) return response(snap([])); if(n===2) return new Promise(r=>pending=r); return response(snap([al('A1')])); };
const empty=()=>$('simple-safety-alerts').getAttribute('data-empty'), rec=()=>window.__coopAlertStore.rec('A');
const push=alerts=>streams.at(-1).dispatchEvent({type:'snapshot',data:JSON.stringify(snap(alerts))}), clk=()=>streams.at(-1).dispatchEvent({type:'caught_up'});
const out={}; bootFullPage(); await settle(8); out.initial=empty();
hold=true; clk(); await wait(); out.c1loading=empty(); push([]); await wait(); out.c1sse=empty();
pending(response(snap([]))); await settle(10); out.c1={empty:empty(),inFlight:rec().inFlightSeq,settled:rec().settledSeq};
phase='c2'; getN=0; pending=null; bootFullPage(); await settle(8); clk(); await wait();
push([al('A1')]); await wait(); pending(response(snap([al('A2')]))); await settle(14);
const r=rec(); out.c2={ids:r.alerts.map(a=>a.alert_id),unverified:r.unverified,inFlight:r.inFlightSeq,settled:r.settledSeq}; console.log(JSON.stringify(out));
"""
_R32_B01 = _JS + r"""
let actorNow='actor-a', keyTask='', keyOther='', tasks=0, truncPhase=false, out={};
const truncPage=()=>({ok:true,project_id:'A',actor_id:actorNow,actor_verifiable:true,turns:Array.from({length:100},(_,i)=>({turn_id:'t-old-'+i,project_id:'A',idempotency_key:'k-old-'+i,prompt:'task',mode:'work',route:'approval_gated',approval_required:true,requested_pool:'__follow_default__',expected_revision:REV_A,revision:REV_A,created_actor_id:actorNow,status:'completed'})),pending_approvals:[],total_turns:120,has_more:true,key_lookup:{},has_unreadable_turns:false});
const emptyB=()=>({ok:true,project_id:'B',actor_id:actorNow,actor_verifiable:true,turns:[],pending_approvals:[],total_turns:0,has_more:false,key_lookup:{},has_unreadable_turns:false});
const projRouting=pid=>response({ok:true,project_id:pid,actor_id:actorNow,actor_verifiable:true,projects,project_sha256:(pid==='A'?'1':'2').repeat(64),scheduler_routing:sr('approval_gated'),executor_inspection:{available_pools:['pool-'+pid],executors:[]}});
handle=(url,id,body)=>{
  if(url.includes('/scheduler/dispatch')){ const n=++tasks; if(body.prompt==='task'&&!keyTask) keyTask=body.idempotency_key; if(body.prompt==='other'&&!keyOther) keyOther=body.idempotency_key;
    if(n<=2) return response({error:'gateway_timeout'},504);
    return response({ok:true,turn:{turn_id:'t-new',status:'queued',project_id:body.project_id,idempotency_key:body.idempotency_key}}); }
  if(url.includes('/turns')) return response((id||'A')==='A'?(truncPhase?truncPage():turnPage(actorNow,keyTask)):emptyB());
  if(url.includes('/scheduler/routing')) return projRouting(id||'A'); return null; };
const seedUnknown=async()=>{ await boot(); $('btn-voice-submit-help').click(); await settle();
  $('voice-blurt-input').value='other'; $('voice-blurt-input').emit('input'); $('btn-voice-submit-help').click(); await settle(); assert.equal(posts().length,2);
  const pending=JSON.parse(store.get('coop_pending_tx_v2')), vals=Object.values(pending); assert.equal(vals.length,2);
  vals.forEach(t=>delete t.actor_id); store.set('coop_pending_tx_v2',JSON.stringify(pending)); store.set('coop_pending_tx_v1',JSON.stringify({A:vals[0],A_other:vals[1]}));
  actorNow='actor-b'; bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle(); assert(document.querySelector('.mob-clear-unattributed-tx')); };
const patchWalFault=()=>{ const st=window.sessionStorage, og=st.getItem, os=st.setItem, or=st.removeItem; let armed=false, hit=false; const boom=()=>{throw new Error('storage_outage');};
  st.removeItem=function(k){ if(hit) boom(); const r=or.call(st,k); if(k==='coop_tx_recovery_wal_v1') armed=true; return r; };
  st.getItem=function(k){ if(armed&&k==='coop_tx_recovery_wal_v1'&&!hit){hit=true; boom();} if(hit) boom(); return og.call(st,k); };
  st.setItem=function(k,v){ if(hit) boom(); return os.call(st,k,v); }; return ()=>{ st.getItem=og; st.setItem=os; st.removeItem=or; }; };
await seedUnknown();
let restore=patchWalFault(); document.querySelector('.mob-clear-unattributed-tx').click(); await settle(); restore();
out.s1lock={status:$('mob-route-status').textContent,err:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),scope:!!window.sessionStorage.getItem('coop_tx_rollback_scope_v1')}; truncPhase=true; bootFullPage(); await settle(8); switchTo('B'); await settle(10); fill(); $('btn-voice-submit-help').click(); await settle();
const btnB=document.querySelector('.mob-recover-tx-lock'); out.s1btn=!!btnB; btnB.click(); await settle();
out.s1cross={status:$('mob-route-status').textContent,err:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),scope:!!window.sessionStorage.getItem('coop_tx_rollback_scope_v1')};
switchTo('A'); await settle(10); fill(); $('btn-voice-submit-help').click(); await settle();
out.s1back={posts:posts().length,status:$('mob-route-status').textContent};
store.clear(); calls.length=0; tasks=0; keyTask=''; keyOther=''; actorNow='actor-a'; truncPhase=false; await seedUnknown();
const patchFlagDeleteOutage=()=>{ const st=window.sessionStorage, og=st.getItem, os=st.setItem, or=st.removeItem; let armed=false; const boom=()=>{throw new Error('storage_outage');};
  st.getItem=function(k){ if(armed) boom(); return og.call(st,k); };
  st.setItem=function(k,v){ if(armed) boom(); return os.call(st,k,v); };
  st.removeItem=function(k){ if(armed) boom(); const r=or.call(st,k); if(k==='coop_tx_rollback_err_v1') armed=true; return r; };
  return ()=>{ st.getItem=og; st.setItem=os; st.removeItem=or; }; };
restore=patchFlagDeleteOutage(); document.querySelector('.mob-clear-unattributed-tx').click(); await settle(); out.s2click={status:$('mob-route-status').textContent}; restore();
bootFullPage(); await settle(8); fill(); $('btn-voice-submit-help').click(); await settle();
out.s2reload={posts:posts().length,err:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),scope:!!window.sessionStorage.getItem('coop_tx_rollback_scope_v1'),status:$('mob-route-status').textContent,lockBtn:!!document.querySelector('.mob-recover-tx-lock')};
switchTo('B'); await settle(10); fill(); $('btn-voice-submit-help').click(); await settle();
document.querySelector('.mob-recover-tx-lock').click(); await settle();
out.s2cross={status:$('mob-route-status').textContent,err:window.sessionStorage.getItem('coop_tx_rollback_err_v1'),scope:!!window.sessionStorage.getItem('coop_tx_rollback_scope_v1')};
console.log(JSON.stringify(out));
"""
_AUDIT_ROLES = ('REVIEW-ARCH-QUALITY', 'REVIEW-SPEC', 'REVIEW-3', 'SUP-1', 'SUP-2')
_AUDIT_FAMS = ('fam-1', 'fam-2', 'fam-3', 'fam-4', 'fam-5')
_EXEC_ASSIGN = {'EXEC-E1': {'backend_pool_id': 'pool-ok', 'model_id': 'm',
                            'profile_id': 'pool-ok:m', 'origin_family': 'fam-exec'}}


def _seed_set(root, pools=('PS', 'PS', 'PS', 'PS', 'PS')):
    models = [_model('PX', 'E1', 'fe1', 'tier_e1'), _model('PY', 'E2', 'fe2', 'tier_e2')]
    models += [_model(pool, f'A{i}', f'fa{i}', 'tier_s1') for i, pool in enumerate(pools, 1)]
    _seed_models(root, models)
    return models


def _m01_preview(root):
    g_path, p_path = root / 'g.json', root / 'p.json'
    _seed_set(root)
    real, calls = _real_load, []

    def fake(project_root, **kwargs):
        n = len(calls) + 1
        calls.append(n)
        rv, sv = (2, 2) if n == 1 else (3, 2)
        write_json(p_path, {'schema': 'project-coop-config/1',
                            'quorum_min_reviewers': rv, 'quorum_min_supervisors': sv})
        return real(project_root, **kwargs)

    with mock.patch('synodx.layered_config_manager.load_effective_config', side_effect=fake):
        res = preview_dashboard_config(root, {'watchdog_idle_timeout_sec': 120},
                                       global_config_path=g_path, project_config_path=p_path)
    return res, calls


def _m03_snapshot(root, config):
    snap = build_dashboard_snapshot(root, global_config_path=root / 'g.json', project_config_path=config)
    pool = next(row for row in snap['pools'] if row['backend_pool_id'] == 'P')
    alerts = [row for row in snap['simple_mode_view']['safety_alerts']
              if row['alert_id'] == 'pool_blocked:P']
    return pool, alerts

def _audit_assignments(mutate=None, roles=_AUDIT_ROLES, families=_AUDIT_FAMS):
    out = {}
    for idx, (role, fam) in enumerate(zip(roles, families), 1):
        entry = {'role': role, 'pool': 'pool-ok', 'model_id': f'model-{idx}',
                 'profile_id': f'pool-ok:model-{idx}', 'family': fam, 'tier': 'tier_s1',
                 'evidence_tier': 'verified_readonly_invocation', 'available': True,
                 'quota_exhausted': False, 'handshake_passed': True, 'expires_at': 2000000000}
        if mutate:
            mutate(idx, entry)
        out[role] = entry
    return out


def _assign_receipt(mutate=None, roles=_AUDIT_ROLES, families=_AUDIT_FAMS):
    def apply(receipt):
        receipt['allocation'] = {'audit_assignments': _audit_assignments(mutate, roles, families)}
    return _receipt_fixture(apply)


def _verify_quorum_policy(roles, families):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        fx = _baseline(root)
        policy = root / 'policy.json'
        write_json(policy, {'quorum_min_reviewers': 2, 'quorum_min_supervisors': 2})
        receipt = _receipt(fx)
        receipt['allocation'] = {'audit_assignments': _audit_assignments(roles=roles, families=families)}
        _save_receipt(fx, receipt)
        fx['manifest']['final_audit_seats'] = [
            {'role': role, 'family': fam, 'tier': 'tier_s1', 'pool': 'pool-ok',
             'profile_id': f'pool-ok:model-{idx}'}
            for idx, (role, fam) in enumerate(zip(roles, families), 1)]
        write_json(fx['request'] / 'dispatch-manifest.json', fx['manifest'])
        return verify_dispatch_governance(fx['repo'], base_commit=fx['base'],
                                          request_dir=fx['request'], policy_path=policy)


def _exec_fixture(where):
    def mutate(receipt):
        if where == 'ran':
            receipt['execution']['ran_seat_role'] = 'EXEC-E2'
        elif where == 'role':
            receipt['seats']['execution'][0]['role'] = 'EXEC-E2'
        elif where == 'missing_role':
            receipt['execution']['ran_seat_role'] = 'EXEC-E1'
            receipt['seats']['execution'][0].pop('role', None)
        receipt['allocation'] = {'exec_assignments': [] if where == 'array' else _EXEC_ASSIGN}
    return _receipt_fixture(mutate)


class U32ClosureTests(unittest.TestCase):
    def test_r31_b01_and_m05_wal_remove_readback_fault_and_truncated_list_lock_guard(self):
        out = json.loads(_run_full(_B01))
        self.assertEqual(out['keys'], {'keyTask': 'k-5', 'keyOther': 'k-10'})
        self.assertTrue(out['b01click']['status'].startswith('⛔'))
        reloaded = out['b01reload']
        self.assertEqual((reloaded['posts'], reloaded['keys'], reloaded['flag']),
                         (2, ['k-5', 'k-10'], '1'))
        self.assertTrue(reloaded['status'].startswith('⛔'))
        self.assertTrue(out['lockBtn'])
        for name in ('m05trunc', 'm05quota'):
            self.assertEqual((out[name]['flag'], out[name]['status'].startswith('⛔')), ('1', True))
        unlocked = out['m05ok']
        self.assertIsNone(unlocked['flag'])
        self.assertTrue(unlocked['status'].startswith('✅'))
        self.assertEqual(out['m05post']['after'], out['m05post']['before'] + 1)

    def test_r31_m01_and_m02_single_snapshot_preview_and_quorum_aware_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            res, calls = _m01_preview(Path(tmp))
        roles = preview_audit_roles(res['next_effective'])
        self.assertEqual((calls, len(roles)), ([1], 4))
        self.assertEqual(sorted(res['allocation_preview']['allocation']['audit_assignments']), sorted(roles))
        self.assertEqual((res['next_effective']['quorum_min_reviewers'],
                          res['next_effective']['quorum_min_supervisors']), (2, 2))
        patch = {'quorum_min_reviewers': 3, 'quorum_min_supervisors': 2}
        for explicit in (False, True):
            with self.subTest(explicit=explicit), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = _seed_set(root, ('P', 'P', 'P', 'P', 'Q'))
                if explicit:
                    out = _explicit_preview(root, patch, [_u31_cand(model) for model in models])
                else:
                    out = _preview(root, patch)['allocation_preview']
                self.assertEqual((out['ok'], len(out['allocation']['audit_assignments'])), (True, 5))

    def test_r31_m03_historical_models_survive_whole_pool_exit_and_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'project.json'
            write_json(config, {'schema': 'project-coop-config/1', 'pool_gates': {'P': False}})
            unknown = lambda model: {'pool': 'P', 'model_id': model, 'quota_exhausted': None}
            save_synced_project_matrix(root, project_id='A', config_digest='d', pools={'P': {}},
                                       models={'P:M1': unknown('M1'), 'P:M2': unknown('M2')}, now_ts=100)
            mark_project_model_quota(root, 'P', 'M1', quota_exhausted=True,
                                     source='runtime_failure', now_ts=150)
            for idx, pools in enumerate(({'P': {}}, {}, {'P': {}})):
                save_synced_project_matrix(root, project_id='A', config_digest='d',
                                           pools=pools, models={}, now_ts=200 + idx)
                pool, alerts = _m03_snapshot(root, config)
                self.assertEqual((pool['quota_exhausted'], pool['partial_quota_exhausted']),
                                 (False, True))
                self.assertEqual(alerts, [])
                if idx == 2:
                    doc = load_project_capability_matrix(root)
                    self.assertEqual(doc['pools']['P']['known_models'], ['M1', 'M2'])
            mark_project_model_quota(root, 'P', 'M2', quota_exhausted=True,
                                     source='runtime_failure', now_ts=300)
            pool, alerts = _m03_snapshot(root, config)
            self.assertIs(pool['quota_exhausted'], True)
            self.assertEqual([(row['alert_id'], row['hideable']) for row in alerts],
                             [('pool_blocked:P', False)])

    def test_r31_m04_and_gemini_m1_interleaved_get_sse_settles_and_reconciles_alert_ids(self):
        out = json.loads(_run_full(_M04))
        self.assertEqual(out['initial'], '1')
        self.assertEqual((out['c1loading'], out['c1sse']), ('0', '0'))
        c1 = out['c1']
        self.assertEqual(c1['empty'], '1')
        self.assertEqual(c1['inFlight'], c1['settled'])
        c2 = out['c2']
        self.assertEqual(c2['ids'], ['A1'])
        self.assertIs(c2['unverified'], False)
        self.assertEqual(c2['inFlight'], c2['settled'])

    def test_r31_g01_g02_g03_nested_restrictions_expiry_handshake_and_role_tainted_parity(self):
        head = '## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n\n'
        self.assertEqual(_extract_write_set(
            head + '## Restrictions\n### Python\n- Do not edit `tests/test_a.py`.'), {'tests/test_b.py'})
        self.assertEqual(_extract_write_set(head + '## Forbidden Files\n- README.md'),
                         {'tests/test_a.py', 'tests/test_b.py'})
        self.assertEqual(_codes(_assign_receipt()), set())
        bads = (lambda i, e: e.update(handshake_passed=False) if i == 1 else None,
                lambda i, e: e.update(expires_at=100) if i == 1 else None,
                lambda i, e: e.update(pool='pool-x') if i == 1 else None)
        for mutate in bads:
            self.assertIn('audit_seat_unverified', _codes(_assign_receipt(mutate)))
        quorum_ok = _verify_quorum_policy(('REVIEW-1', 'REVIEW-2', 'SUP-1', 'SUP-2'),
                                          ('fam-1', 'fam-2', 'fam-3', 'fam-4'))
        self.assertEqual(_codes(quorum_ok), set())
        quorum_bad = _verify_quorum_policy(('REVIEW-1', 'REVIEW-2', 'SUP-1'),
                                           ('fam-1', 'fam-2', 'fam-3'))
        self.assertIn('audit_roles_incomplete', _codes(quorum_bad))
        for where in ('ran', 'role', 'array', 'missing_role'):
            self.assertIn('execution_seat_identity_inconsistent', _codes(_exec_fixture(where)))
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            result = _verify(fx, cumulative_tainted_families=[])
            self.assertIn('tainted_families_mismatch', _codes(result))

    def test_r32_b01_cross_project_lock_isolation_and_final_remove_fault(self):
        out = json.loads(_run_full(_R32_B01))
        lock = out['s1lock']
        self.assertTrue(lock['status'].startswith('⛔'))
        self.assertEqual(lock['err'], '1')
        self.assertTrue(lock['scope'])
        self.assertTrue(out['s1btn'])
        cross = out['s1cross']
        self.assertTrue(cross['status'].startswith('⛔'))
        self.assertEqual(cross['err'], '1')
        self.assertTrue(cross['scope'])
        back = out['s1back']
        self.assertEqual(back['posts'], 2)
        self.assertTrue(back['status'].startswith('⛔'))
        self.assertTrue(out['s2click']['status'].startswith('⛔'))
        reloaded = out['s2reload']
        self.assertEqual(reloaded['posts'], 2)
        self.assertIsNone(reloaded['err'])
        self.assertTrue(reloaded['scope'])
        self.assertTrue(reloaded['status'].startswith('⛔'))
        self.assertTrue(reloaded['lockBtn'])
        cross2 = out['s2cross']
        self.assertTrue(cross2['status'].startswith('⛔'))
        self.assertIsNone(cross2['err'])
        self.assertTrue(cross2['scope'])


if __name__ == '__main__':
    unittest.main()