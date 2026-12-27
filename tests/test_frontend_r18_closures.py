"""R18 full-page regressions for reconciliation and matrix digest binding."""
import json
import unittest

from tests.test_frontend_layout_fullpage import _replay_dispatch_ledger, _run_full


_POLL = r"""
handle = url => url.includes('/scheduler/dispatch') ? response({error:'timeout'}, 504) : null;
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
bootFullPage(); await wait(); await wait();
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1);
const turn = {turn_id:'T-1', project_id:'A', idempotency_key:posts()[0].idempotency_key,
  status:'queued', route:'direct_turn', mode:'work', prompt:'task', revision:REV_A};
bootFullPage(); await wait(); await wait();
const storage = window.sessionStorage, normalSet = storage.setItem;
storage.setItem = function(k,v) {
  if (k === 'coop_project_drafts_v2') throw new Error('QuotaExceededError');
  return normalSet.call(this,k,v);
};
for (let i = 0; i < 3; i++) { window.__coopMobileRoutingHook.syncTurns([turn]); await wait(); }
const pending = Object.values(JSON.parse(store.get('coop_pending_tx_v2')));
assert(pending.length > 0); assert.equal(pending[0].reconciled, true);
assert.equal(JSON.parse(store.get('coop_project_drafts_v2')).A.prompt, 'task');
storage.setItem = normalSet;
bootFullPage(); await wait(); await wait();
assert.equal($('voice-blurt-input').value, '');
assert.equal(store.get('coop_pending_tx_v2'), '{}');
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1); console.log(JSON.stringify(posts()));
"""

_UNKNOWN = r"""
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
const bodySig = JSON.stringify(['A','','work','__follow_default__','prior']);
store.set('coop_pending_tx_v1', JSON.stringify({A:{key:'k-v1',bodySig,rev:REV_A,prompt:'prior',actor_id:'owner'}}));
bootFullPage(); await wait(); await wait();
$('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
$('mob-route-route').value = 'approval_gated'; $('mob-route-route').emit('change');
$('mob-route-route').value = ROUTE; $('mob-route-route').emit('change');
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 0);
const turn = {turn_id:'T-v1',project_id:'A',idempotency_key:'k-v1',
  status:ROUTE === 'approval_gated' ? 'awaiting_approval' : 'queued', route:ROUTE,
  approval_required:ROUTE === 'approval_gated',mode:'work',prompt:'prior',revision:REV_A};
window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
if (NAV === 'reload') { bootFullPage(); await wait(); await wait(); }
else {
  $('project-switcher').value = 'B'; $('project-switcher').emit('change'); await wait(); await wait();
  $('project-switcher').value = 'A'; $('project-switcher').emit('change'); await wait(); await wait();
}
window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
assert.equal(Object.values(JSON.parse(store.get('coop_pending_tx_v2')))[0].reconciled_reason, 'draft_kept');
$('btn-voice-submit-help').click(); await wait(); await wait(); assert.equal(posts().length, 0);
const before = posts().slice();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1); assert.notEqual(posts()[0].idempotency_key, 'k-v1');
console.log(JSON.stringify(before));
"""

_MATRIX = r"""
let curSha = 'a'.repeat(64), curDigest = '1'.repeat(64), scans = 0;
handle = (url,id,body) => {
  if (url.includes('/snapshot')) return response({project_id:'A',projects:['A','B'],
    config_view:{project_sha256:curSha,effective_digest:curDigest,effective:{mode:'observe',
    watchdog_idle_timeout_sec:220,watchdog_wall_timeout_sec:900}},
    swimlane_topology:{lanes:[],nodes:[],edges:[]},pools:[],simple_mode_view:{safety_alerts:[]}});
  if (url.includes('/control-center/summary')) return response({project_id:'A',project_sha256:curSha,
    global_sha256:'3'.repeat(64),discovery:{models:[],pools:[],probes:{}},
    effective_config:{include_models:['old-inc'],exclude_models:['exclude-old'],pool_gates:{P:true,Q:true},pool_usage_weights:{P:1,Q:1}}});
  if (url.includes('/scheduler/routing')) return response({ok:true,projects,project_id:'A',
    project_sha256:curSha,scheduler_routing:sr('direct_turn'),
    executor_inspection:{available_pools:['pool-A'],executors:[]}});
  if (url.includes('/config/preview')) return response({base_sha256:curSha,target_scope:'project',
    next_effective:{project_id:'A'},changed_fields:[]});
  if (url.includes('/config/apply')) { curSha = 'b'.repeat(64); curDigest = '2'.repeat(64); return response({applied:true,
    target_scope:'project',previous_sha256:body.expected_sha256,applied_sha256:curSha,
    effective_config:{effective_digest:curDigest,effective:{project_id:'A'}},matrix_sync:{status:'failed',error:'matrix_corrupt'}}); }
  if (url.includes('/discover/scan')) { scans++; const stale = scans === 1;
    return response({ok:true,models:[],pools:[],probes:{},matrix_sync:{status:'synced',
      config_digest:(stale?'1':'2').repeat(64),project_sha256:(stale?'a':'b').repeat(64)}}); }
  return null;
};
bootFullPage(); await wait(); await wait();
const specs = {
  model:['cfg-include-models','draft-m','btn-model-policy-preview','btn-model-policy-apply','cc-model-policy-output'],
  runtime:['idle','151','preview','apply','impact'],
  scheduler:['sched-max-projects','5','sched-routing-preview','sched-routing-apply','sched-routing-status']
};
const [field,value,preview,apply,status] = specs[CARD];
$(field).value = value; $(field).emit('input'); $(preview).click(); await wait(); await wait();
assert.equal($(apply).disabled, false); $(apply).click(); await wait(); await wait(); await wait(); await wait();
assert.equal(curSha, 'b'.repeat(64)); assert.match($(status).textContent, /matrix_corrupt/);
$('btn-run-discovery-scan').click(); await wait(); await wait(); await wait(); await wait();
assert.equal(scans, 1); assert.match($(status).textContent, /matrix_corrupt/);
$('btn-run-discovery-scan').click(); await wait(); await wait(); await wait(); await wait();
assert.equal(scans, 2); assert.doesNotMatch($(status).textContent, /matrix_corrupt/);
"""


class FrontendR18ClosureTests(unittest.TestCase):
    def test_r18_b01_repeated_sync_polls_and_refresh_during_draft_storage_failure_keep_tombstone_and_prevent_duplicate(self):
        posts = json.loads(_run_full(_POLL))
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r18_b02_unknown_route_reconciled_draft_survives_project_roundtrip_and_reload_across_both_routes(self):
        for route in ('approval_gated', 'direct_turn'):
            for nav in ('reload', 'switch_aba'):
                with self.subTest(srv_route=route, nav_kind=nav):
                    script = _UNKNOWN.replace('ROUTE', json.dumps(route)).replace('NAV', json.dumps(nav))
                    posts = json.loads(_run_full(script))
                    existing = {'project_id': 'A', 'idempotency_key': 'k-v1', 'prompt': 'prior',
                                'mode': 'work', 'route': route, 'requested_pool': '__follow_default__',
                                'expected_revision': 'a' * 40}
                    self.assertEqual(len(_replay_dispatch_ledger([existing] + posts)), 1)

    def test_r18_m01_stale_scan_digest_does_not_clear_newer_failed_matrix_notice_across_all_three_cards(self):
        for card in ('model', 'runtime', 'scheduler'):
            with self.subTest(card=card):
                _run_full(_MATRIX.replace('CARD', json.dumps(card)))


if __name__ == '__main__':
    unittest.main()
