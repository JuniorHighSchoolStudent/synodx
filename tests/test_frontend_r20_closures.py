"""R20 full-page adversarial regressions for storage and scan recovery."""
import json
import unittest

from tests.test_frontend_r16_closures import _replay_dispatch_ledger, _run_full


_B01 = r"""
let resolve504, delayTurns = false;
handle = url => {
  if (url.includes('/scheduler/dispatch')) return new Promise(resolve => { resolve504 = resolve; });
  if (delayTurns && url.includes('/turns')) return new Promise(() => {});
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
const post = posts()[0];
const turn = {turn_id:'t-early',project_id:'A',idempotency_key:post.idempotency_key,
  prompt:'task',mode:'work',route:'approval_gated',approval_required:true,
  requested_pool:'__follow_default__',expected_revision:REV_A,revision:REV_A,
  status:'awaiting_approval'};
const storage = window.sessionStorage, normalSet = storage.setItem;
if (FAIL_MODE === 'tx_quota') {
  $('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
  const keys = ['coop_project_drafts_v2','coop_pending_tx_v2'];
  const currentBytes = keys.reduce((n,k) => n + k.length + (store.get(k) || '').length,0);
  const limit = currentBytes + 10;
  storage.setItem = function(k,v) {
    const next = currentBytes - (store.get(k) || '').length + String(v).length;
    if (next > limit) throw new Error('QuotaExceededError');
    return normalSet.call(this,k,v);
  };
} else {
  storage.setItem = function(k,v) {
    if (k === 'coop_project_drafts_v2' || (FAIL_MODE === 'both' && k === 'coop_pending_tx_v2')) {
      throw new Error('QuotaExceededError');
    }
    return normalSet.call(this,k,v);
  };
  $('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
}
for (let i = 0; i < 2; i++) {
  window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
}
for (const project of ['B','A']) {
  $('project-switcher').value = project; $('project-switcher').emit('change');
  await wait(); await wait();
}
resolve504(response({error:'gateway_timeout'},504)); await wait(); await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1);
if (FAIL_MODE !== 'draft_only') assert.match($('mob-route-status').textContent, /⛔/);
storage.setItem = normalSet; delayTurns = true;
bootFullPage(); await wait(); await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
bootFullPage(); await wait(); await wait();
window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
console.log(JSON.stringify(posts()));
"""

_M01 = r"""
handle = url => url.includes('/scheduler/dispatch') ? response({error:'timeout'},504) : null;
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
bootFullPage(); await wait(); await wait();
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await wait(); await wait();
const post = posts()[0];
const turn = {turn_id:'t-1',project_id:'A',idempotency_key:post.idempotency_key,
  prompt:'task',mode:'work',route:post.route,requested_pool:'__follow_default__',
  expected_revision:REV_A,revision:REV_A,status:'queued'};
bootFullPage(); await wait(); await wait();
const storage = window.sessionStorage, normalSet = storage.setItem;
storage.setItem = function(k,v) {
  if (k === 'coop_project_drafts_v2') throw new Error('QuotaExceededError');
  return normalSet.call(this,k,v);
};
window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
let pending = Object.values(JSON.parse(store.get('coop_pending_tx_v2')));
assert.equal(pending[0].reconciled, true);
assert.equal(pending[0].reconciled_reason, 'storage_failed');
storage.setItem = normalSet;
$('voice-turn-mode').value = 'ask'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
for (let i = 0; i < 2; i++) {
  window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
}
assert.equal($('voice-blurt-input').value, 'task');
assert.equal(JSON.parse(store.get('coop_project_drafts_v2')).A.prompt, 'task');
assert.equal(JSON.parse(store.get('coop_project_drafts_v2')).A.mode, 'ask');
assert.equal(store.get('coop_pending_tx_v2'), '{}');
bootFullPage(); await wait(); await wait();
assert.equal($('voice-blurt-input').value, 'task');
assert.equal($('voice-turn-mode').value, 'ask');
"""

_N01 = r"""
handle = url => {
  if (url.includes('/api/v1/discover/scan')) return response({ok:true,models:[],pools:[],probes:{},
    matrix_sync:{status:'stale_scan_superseded',resync_status:'failed',
      resync_error:'project_capability_matrix_corrupt'}});
  return null;
};
bootFullPage(); await wait(); await wait();
$('btn-run-discovery-scan').click();
for (let i = 0; i < 8; i++) await wait();
assert.equal(calls.filter(c => c.url.includes('/api/v1/discover/scan')).length, 1);
assert.match($('cc-scan-status').textContent, /project_capability_matrix_corrupt/);
"""


class FrontendR20ClosureTests(unittest.TestCase):
    def test_r20_b01_confirmation_persistence_failure_blocks_duplicate_across_storage_modes_reload_and_project_switch(self):
        for mode in ('tx_quota', 'draft_only', 'both'):
            with self.subTest(fail_mode=mode):
                posts = json.loads(_run_full(_B01.replace('FAIL_MODE', json.dumps(mode))))
                self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r20_m01_storage_failed_recovery_preserves_newer_user_saved_draft_across_polls_and_reload(self):
        _run_full(_M01)

    def test_r20_n01_stale_scan_superseded_displays_resync_failure_reason_after_summary_reload(self):
        _run_full(_N01)


if __name__ == '__main__':
    unittest.main()
