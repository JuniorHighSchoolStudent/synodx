"""End-to-end regression closures for the audit-r29 review items."""
import json
import tempfile
import unittest
from pathlib import Path

from synodx.dashboard_snapshot_service import build_dashboard_snapshot, preview_dashboard_config
from synodx.dispatch_governance_gate import _check_audit_seats, _extract_write_set
from synodx.store_project_capability_matrix import resolve_project_matrix_path
from tests.test_frontend_layout_fullpage import _run_full
from tests.test_s6_dispatch_gate_and_carry import _baseline, _seat_audit, _verify
from tests.test_u16_backend_and_gate import write_json
from tests.test_u28_closures import _JS, _model
from tests.test_u29_closures import _audit_models, _preview, _seed_models, _select_u29

_B01 = _JS + r"""
let actorNow='actor-b', keyTask='', keyOther='', tasks=0, resetCalls=0, out={};
const origRun=vm.runInNewContext;
vm.runInNewContext=function(code,ctx,opts){let hv;
  Object.defineProperty(ctx,'__coopMobileRoutingHook',{configurable:true,get(){return hv;},set(v){
    const a=v.attach;v.attach=function(ui){const c=a.call(v,ui),rk=c.resetKey;c.resetKey=function(){resetCalls++;return rk.apply(c,arguments);};return c;};hv=v;}});
  return origRun.call(vm,code,ctx,opts);};
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) { const n=++tasks; if (body.prompt==='task'&&!keyTask) keyTask=body.idempotency_key;
    if (body.prompt==='other'&&!keyOther) keyOther=body.idempotency_key;
    if (n<=2) return response({error:'gateway_timeout'},504);
    return response({ok:true,turn:{turn_id:'t-new',status:'queued',project_id:'A',idempotency_key:body.idempotency_key}}); }
  if (url.includes('/turns')) return response(turnPage(actorNow,keyTask));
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
const patchStorage=(double)=>{
  const st=window.sessionStorage, og=st.getItem, os=st.setItem; let v2Sets=0, arm=false;
  st.setItem=function(k,v){ if(k==='coop_pending_tx_v2'){ v2Sets++; if(double&&v2Sets===2) throw new Error('rollback_fault');
    const r=os.call(st,k,v); if(v2Sets===1) arm=true; return r; } return os.call(st,k,v); };
  st.getItem=function(k){ if(arm&&k==='coop_pending_tx_v2'){ arm=false; throw new Error('readback_fault'); } return og.call(st,k); };
  return ()=>{ st.getItem=og; st.setItem=os; };
};
const keys=()=>Object.values(JSON.parse(store.get('coop_pending_tx_v2')||'{}')).map(t=>t.key).sort();
let restore=patchStorage(false), rkBefore=resetCalls;
document.querySelector('.mob-clear-unattributed-tx').click(); await settle();
out.single={status:$('mob-route-status').textContent,keyReset:resetCalls!==rkBefore,keys:keys()};
restore();
bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle();
out.single.rebootCount=posts().length; out.single.rebootStatus=$('mob-route-status').textContent;
restore=patchStorage(true);
document.querySelector('.mob-clear-unattributed-tx').click(); await settle();
out.double={status:$('mob-route-status').textContent,errFlag:store.get('coop_tx_rollback_err_v1'),keys:keys()};
restore();
$('btn-voice-submit-help').click(); await settle();
out.double.sessionCount=posts().length; out.double.sessionStatus=$('mob-route-status').textContent;
bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle();
out.double.reloadCount=posts().length; out.double.reloadStatus=$('mob-route-status').textContent;
out.keys={keyTask,keyOther}; console.log(JSON.stringify(out));
"""
_M02 = _JS + r"""
const alert={alert_id:'pool_blocked:P',alert_type:'pool_blocked',severity:'high',title:'quota_exhausted',detail:'quota_exhausted',hideable:false};
const zero={permission_request:0,execution_failure:0,pool_blocked:0,executor_failover:0};
let viewA={alerts_state:'ok',safety_alerts:[alert]}, failA=false;
const snap=pid=>response({project_id:pid,projects:['A','B'],config_view:{project_sha256:(pid==='A'?'1':'2').repeat(64),effective_digest:(pid==='A'?'1':'2').repeat(64),effective:{mode:'observe',watchdog_idle_timeout_sec:220,watchdog_wall_timeout_sec:900}},swimlane_topology:{lanes:[],nodes:[],edges:[]},pools:[],simple_mode_view:viewA});
handle=(url,id)=>url.includes('/snapshot')?(id==='B'?response({error:'x'},503):(failA?response({error:'x'},503):snap('A'))):null;
const box=()=>{const el=$('simple-safety-alerts'),html=el.innerHTML;return{empty:el.getAttribute('data-empty'),unverified:html.includes('安全状态暂不可核验'),quota:html.includes('quota_exhausted')};};
bootFullPage(); await settle(8); assert.match($('simple-safety-alerts').innerHTML,/quota_exhausted/);
const out={bad:[]};
for (const bad of [{alerts_state:'ok',safety_alerts:[{}]},{alerts_state:'ok',safety_alerts:[alert,alert]},{alerts_state:'ok',safety_alert_counts:{},safety_alerts:[]}]) {
  viewA=bad; window.dispatchEvent(new CustomEvent('coop:config-applied')); await settle(8); out.bad.push(box());
}
const pick=pid=>{const s=$('project-switcher'); s.value=pid; s.dispatchEvent(new Event('change',{bubbles:true}));};
pick('B'); await settle(10); out.b=box();
failA=true; pick('A'); await settle(10); out.a503=box();
failA=false; viewA={alerts_state:'ok',non_hideable_enforced:true,safety_alert_counts:zero,safety_alerts:[]};
window.dispatchEvent(new CustomEvent('coop:config-applied')); await settle(10); out.cleared=box();
console.log(JSON.stringify(out));
"""


def _seed_corrupt_matrix(root, directory):
    matrix = resolve_project_matrix_path(root)
    matrix.parent.mkdir(parents=True, exist_ok=True)
    if directory:
        matrix.mkdir()
    else:
        matrix.write_text('{corrupt', encoding='utf-8')


def _explicit_candidates(root):
    row = {'profile_id': 'P:M1', 'runtime_id': 'P', 'model_id': 'M1', 'exact_model_id': 'M1',
           'permission_set_id': 'verified_isolated_write', 'origin_family': 'fP',
           'backend_pool_id': 'P', 'model_source': 'official', 'tier': 'tier_e1',
           'evidence_tier': 'verified_isolated_write', 'handshake_passed': True,
           'available': True, 'quota_exhausted': False, 'expires_at': 100,
           'credit_multiplier': 0.2, 'preview_only': True, 'evidence_verified': True}
    path = root / 'candidates.json'
    write_json(path, [row])
    return path


class U30ClosureTests(unittest.TestCase):
    def test_r29_b01_v2_write_succeeds_then_readback_fails_rolls_back_and_blocks_reload(self):
        out = json.loads(_run_full(_B01))
        key_task, key_other = out['keys']['keyTask'], out['keys']['keyOther']
        self.assertTrue(key_task and key_other and key_task != key_other)
        single = out['single']
        self.assertTrue(single['status'].startswith('⛔'))
        self.assertFalse(single['keyReset'])
        self.assertEqual(single['keys'], sorted([key_task, key_other]))
        self.assertEqual(single['rebootCount'], 2)
        self.assertTrue(single['rebootStatus'].startswith('⛔'))
        double = out['double']
        self.assertIn('回滚无法确认', double['status'])
        self.assertEqual(double['errFlag'], '1')
        self.assertEqual(double['keys'], [key_other])
        self.assertEqual(double['sessionCount'], 2)
        self.assertTrue(double['sessionStatus'].startswith('⛔'))
        self.assertEqual(double['reloadCount'], 2)
        self.assertTrue(double['reloadStatus'].startswith('⛔'))

    def test_r29_m01_policy_excluded_and_source_filtered_candidates_do_not_starve_preview(self):
        base = [_model('P', 'M1', 'fP', 'tier_e1'), _model('P', 'M2', 'fP', 'tier_e1'),
                _model('B', 'E2', 'fB', 'tier_e2'), *_audit_models()]
        custom = [{**base[0], 'model_source': 'custom'}, *base[1:]]
        cases = [({'exclude_models': ['M1']}, base),
                 ({'pool_exclude_models': {'P': ['M1']}}, base),
                 ({'pool_include_models': {'P': ['M2']}}, base),
                 ({'allowed_model_sources': ['official']}, custom)]
        for patch, models in cases:
            with self.subTest(patch=patch), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _seed_models(root, models)
                preview = _preview(root, patch)['allocation_preview']
                self.assertIs(preview['ok'], True)
                selected = _select_u29(root, models, patch, ('EXEC-E1', 'EXEC-E2'),
                                       ('REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2'))
                self.assertIs(selected['ok'], True)
                preview_exec = {(row['backend_pool_id'], row['model_id'])
                                for row in preview['allocation']['exec_assignments'].values()}
                selected_exec = {(row['pool'], row['model']) for row in selected['exec_seats']}
                self.assertEqual(preview_exec, {('P', 'M2'), ('B', 'E2')})
                self.assertEqual(selected_exec, {('P', 'M2'), ('B', 'E2')})

    def test_r29_m02_and_m03_malformed_alert_objects_and_cross_project_alert_latch(self):
        out = json.loads(_run_full(_M02))
        self.assertEqual(len(out['bad']), 3)
        for row in out['bad']:
            self.assertEqual(row, {'empty': '0', 'unverified': True, 'quota': True})
        self.assertEqual(out['b'], {'empty': '0', 'unverified': True, 'quota': False})
        self.assertEqual(out['a503'], {'empty': '0', 'unverified': True, 'quota': True})
        self.assertEqual(out['cleared'], {'empty': '1', 'unverified': False, 'quota': False})

    def test_r29_m04_directory_at_matrix_path_unifies_snapshot_and_explicit_candidates_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_corrupt_matrix(root, directory=True)
            config = root / 'project.json'
            for patch in (None, {'pool_gates': {'grok-pool': False}}):
                if patch:
                    write_json(config, {'schema': 'project-coop-config/1', **patch})
                snap = build_dashboard_snapshot(root, global_config_path=root / 'global.json',
                                                project_config_path=config)
                self.assertTrue(any(row.get('gate_status') == 'matrix_corrupt'
                                    and row.get('reason') == 'project_capability_matrix_corrupt'
                                    for row in snap['pools']))
                alerts = [row for row in snap['simple_mode_view']['safety_alerts']
                          if 'project_capability_matrix_corrupt' in row['detail']]
                self.assertTrue(alerts and all(row['hideable'] is False for row in alerts))
        for directory in (False, True):
            with self.subTest(directory=directory), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _seed_corrupt_matrix(root, directory=directory)
                out = preview_dashboard_config(root, {'ranking_preference': 'capability_first'},
                                               candidates_path=_explicit_candidates(root))['allocation_preview']
                self.assertEqual((out['ok'], out['hold_reason']),
                                 (False, 'project_capability_matrix_corrupt'))

    def test_r29_g01_and_g02_contextual_blanket_revocation_and_conflicting_seat_aliases(self):
        head = '## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n\n'
        denials = ('This section is read-only (see `tests/test_a.py` for context).',
                   'Do not edit either file, including tests/test_a.py.',
                   'All changes are forbidden, including tests/test_a.py.',
                   '- This section is read-only\n- Context: `tests/test_a.py`')
        for denial in denials:
            self.assertEqual(_extract_write_set(head + denial), set())
        self.assertEqual(_extract_write_set(
            head + 'Do not edit `tests/test_a.py`.\nSee `tests/test_b.py` for context.'),
            {'tests/test_b.py'})
        conflict = {'role': 'REVIEW-ARCH-QUALITY', 'pool': 'codebuddy-pool', 'model': 'step-5',
                    'family': 'stepfun-step', 'backend_pool_id': 'doubao-pool', 'model_id': 'Qwen 4 Max',
                    'origin_family': 'openai-gpt', 'tier': 'tier_s1'}
        all_seats = _seat_audit()
        seats = [conflict, all_seats[1],
                 {'role': 'REVIEW-3', 'pool': 'doubao-pool', 'model': 'Qwen 4 Max',
                  'family': 'fam-3', 'tier': 'tier_s1'}, *all_seats[3:]]
        violations = []
        _check_audit_seats({'final_audit_seats': seats}, [], {'openai-gpt'}, violations)
        expected = {'audit_seat_identity_inconsistent', 'duplicate_audit_seat_profile',
                    'tainted_audit_family'}
        self.assertTrue(expected <= {row['code'] for row in violations})
        with tempfile.TemporaryDirectory() as tmp:
            fx = _baseline(Path(tmp))
            result = _verify(fx, final_audit_seats=seats, author_families=['openai-gpt'])
            self.assertIs(result['ok'], False)
            self.assertTrue(expected <= {row['code'] for row in result['violations']})


if __name__ == '__main__':
    unittest.main()