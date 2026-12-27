"""R19 对账墓碑、异步响应和配置矩阵恢复的对抗回归。"""
import json
import unittest

from tests.test_frontend_r16_closures import _replay_dispatch_ledger, _run_full
from tests.test_frontend_r18_closures import _MATRIX


_DRAFT = r"""
handle = url => url.includes('/scheduler/dispatch') ? response({error:'timeout'}, 504) : null;
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
bootFullPage(); await wait(); await wait();
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1);
assert.equal(JSON.parse(store.get('coop_project_drafts_v2')).A.prompt, 'task');
assert.equal(JSON.parse(store.get('coop_project_drafts_v2')).A.mode, 'work');
const post = posts()[0];
const turn = {turn_id:'t-1',project_id:'A',idempotency_key:post.idempotency_key,
  prompt:'task',mode:'work',route:post.route,requested_pool:'__follow_default__',
  expected_revision:REV_A,revision:REV_A,status:'queued'};
if (STAGE === 'after_draft_kept') {
  $('mob-route-route').value = 'approval_gated'; $('mob-route-route').emit('change');
  window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
  assert.equal(Object.values(JSON.parse(store.get('coop_pending_tx_v2')))[0].reconciled_reason, 'draft_kept');
}
const storage = window.sessionStorage, normalSet = storage.setItem;
storage.setItem = function(k,v) {
  if (k === 'coop_project_drafts_v2') throw new Error('QuotaExceededError');
  return normalSet.call(this,k,v);
};
if (MUTATION === 'edit_prompt') {
  $('voice-blurt-input').value = 'edited'; $('voice-blurt-input').emit('input');
} else { $('voice-turn-mode').value = 'ask'; $('voice-turn-mode').emit('change'); }
for (let i = 0; i < 2; i++) { window.__coopMobileRoutingHook.syncTurns([turn]); await wait(); }
assert.notEqual(store.get('coop_pending_tx_v2'), '{}');
const pending = Object.values(JSON.parse(store.get('coop_pending_tx_v2')));
assert.equal(pending[0].reconciled, true); assert.equal(pending[0].reconciled_reason, 'draft_kept');
storage.setItem = normalSet;
bootFullPage(); await wait(); await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1); console.log(JSON.stringify(posts()));
"""

_EARLY = r"""
let resolve504;
handle = url => {
  if (url.includes('/scheduler/dispatch')) return new Promise(resolve => { resolve504 = resolve; });
  if (url.includes('/scheduler/routing')) return response({ok:true,projects,project_id:'A',
    project_sha256:'f'.repeat(64),scheduler_routing:sr('approval_gated'),
    executor_inspection:{available_pools:['pool-A'],executors:[]}});
  return null;
};
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
bootFullPage(); await wait(); await wait();
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1); assert.equal(posts()[0].route, 'approval_gated');
$('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
const post = posts()[0];
window.__coopMobileRoutingHook.syncTurns([{turn_id:'t-early',project_id:'A',
  idempotency_key:post.idempotency_key,prompt:'task',mode:post.mode,route:'approval_gated',
  approval_required:true,requested_pool:'__follow_default__',expected_revision:REV_A,
  revision:REV_A,status:'awaiting_approval'}]); await wait();
assert.match($('mob-route-status').textContent, /完成对账/);
let pending = Object.values(JSON.parse(store.get('coop_pending_tx_v2')));
assert.equal(pending[0].reconciled, true); assert.equal(pending[0].reconciled_reason, 'draft_kept');
resolve504(response({error:LATE_STATUS === 504 ? 'gateway_timeout' : 'bad_request'},LATE_STATUS));
await wait(); await wait();
assert.match($('mob-route-status').textContent, /✅ 原未决事务（t-early）已在服务端完成对账/);
assert(!/\?{3,}/.test($('mob-route-status').textContent));
assert.doesNotMatch($('mob-route-status').textContent, /已保留原幂等键与草稿，请安全重试/);
pending = Object.values(JSON.parse(store.get('coop_pending_tx_v2')));
assert.equal(pending[0].reconciled, true);
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1); console.log(JSON.stringify(posts()));
"""

_SCHEMA = r"""
const sig = JSON.stringify(['A','direct_turn','work','__follow_default__','task']);
store.set('coop_pending_tx_v2', JSON.stringify({[sig]:{ver:3,project_id:'A',key:'k-5',
  bodySig:sig,prompt:'task',mode:'work',route:'',eff_route:'direct_turn',
  route_source:'default',pool:'__follow_default__',rev:REV_A,edit_seq:2,ts:1000,
  unknown:true,reconciled:true}}));
store.set('coop_project_drafts_v2', JSON.stringify({A:{prompt:'task',mode:'work',route:'',
  pool:'__follow_default__',route_source:'default',ts:1005}}));
bootFullPage(); await wait(); await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert(document.querySelector('.mob-clear-corrupt-tx'));
assert.equal(calls.filter(c => c.url.includes('/scheduler/dispatch')).length, 0);
"""


def _matrix_scenario():
    script = _MATRIX.replace("(stale?'1':'2')", "(stale?'2':'4')")
    script = script.replace("(stale?'a':'b')", "(stale?'b':'d')")
    marker = "$('btn-run-discovery-scan').click();"
    advance = """
const beforeRefresh = calls.length;
curSha = 'd'.repeat(64); curDigest = '4'.repeat(64);
window.dispatchEvent(new window.CustomEvent('coop:remote-config-updated', {detail:{project_id:'A'}}));
await wait(); await wait(); await wait(); await wait();
assert(calls.slice(beforeRefresh).some(c => c.url.includes('/snapshot') || c.url.includes('/control-center/summary') || c.url.includes('/scheduler/routing')));
assert.match($(status).textContent, /matrix_corrupt/);
"""
    return script.replace(marker, advance + marker, 1)


class FrontendR19ClosureTests(unittest.TestCase):
    def test_r19_b01_edit_or_mode_switch_during_draft_storage_failure_keeps_tombstone_and_prevents_duplicate(self):
        for mutation in ('edit_prompt', 'switch_mode'):
            for stage in ('before_reconcile', 'after_draft_kept'):
                with self.subTest(mutation=mutation, stage=stage):
                    script = _DRAFT.replace('MUTATION', json.dumps(mutation)).replace('STAGE', json.dumps(stage))
                    posts = json.loads(_run_full(script))
                    self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r19_b02_list_reconciles_before_http_504_preserves_monotonic_confirmation_and_blocks_retry(self):
        for status in (504, 400):
            with self.subTest(late_status=status):
                posts = json.loads(_run_full(_EARLY.replace('LATE_STATUS', str(status))))
                self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r19_m04_superseded_matrix_sync_failure_recovers_after_remote_config_advance_and_scan_across_all_three_cards(self):
        for card in ('model', 'runtime', 'scheduler'):
            with self.subTest(card=card):
                _run_full(_matrix_scenario().replace('CARD', json.dumps(card)))

    def test_r19_tombstone_schema_rejects_unpaired_reconciled_reason(self):
        _run_full(_SCHEMA)


if __name__ == '__main__':
    unittest.main()
