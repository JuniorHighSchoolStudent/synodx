"""R21 full-page regressions for project-bound list verification and scan failures."""
import json
import unittest

from tests.test_frontend_r16_closures import _replay_dispatch_ledger, _run_full


_B01_CROSS_PROJECT = r"""
let resolve504, releaseA, delayA = false;
const emptyB = {ok:true,project_id:'B',actor_id:'owner',actor_verifiable:true,inbox_revision:1,help_requests:[],
  git_diff:{files:[]},turns:[],pending_approvals:[]};
handle = url => {
  if (url.includes('/scheduler/dispatch')) return new Promise(resolve => { resolve504 = resolve; });
  if (delayA && url.includes('/turns') && url.includes('project=A')) {
    return new Promise(resolve => { releaseA = () => resolve(response({ok:true,project_id:'A',actor_id:'owner',actor_verifiable:true,
      turns:[turn],pending_approvals:[turn]})); });
  }
  if (url.includes('project=B') && (url.includes('/turns') || url.includes('/inbox'))) {
    return response(emptyB);
  }
  if (url.includes('/scheduler/routing')) return response({ok:true,projects,project_id:'A',actor_id:'owner',actor_verifiable:true,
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
const turn = {turn_id:'t-cross',created_actor_id:'owner',project_id:'A',idempotency_key:post.idempotency_key,
  prompt:'task',mode:'work',route:'approval_gated',approval_required:true,
  requested_pool:'__follow_default__',expected_revision:REV_A,revision:REV_A,
  status:'awaiting_approval'};
$('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
assert.equal(JSON.parse(store.get('coop_project_drafts_v2')).A.route, 'direct_turn');
const storage = window.sessionStorage, normalSet = storage.setItem;
storage.setItem = function(k,v) {
  if (k === 'coop_pending_tx_v2') throw new Error('QuotaExceededError');
  return normalSet.call(this,k,v);
};
window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
resolve504(response({error:'gateway_timeout'},504)); await wait(); await wait();
assert.match($('mob-route-status').textContent, /⛔/);
storage.setItem = normalSet; delayA = true;
bootFullPage(); await wait(); await wait();
for (const project of ['B','A']) {
  $('project-switcher').value = project; $('project-switcher').emit('change');
  await wait(); await wait(); await wait();
  if (project === 'B') {
    assert(calls.some(c => c.id === 'B' && c.url.includes('/turns')));
    assert.match($('mobile-inbox-list').textContent, /暂无待处理审批/);
    assert.match($('mobile-recent-feedback').textContent, /暂无最近提交/);
  }
}
for (let i = 0; i < 3; i++) {
  $('btn-voice-submit-help').click(); await wait(); await wait();
  assert.match($('mob-route-status').textContent, /⛔/);
  assert.equal(posts().length, 1);
}
releaseA(); for (let i = 0; i < 5; i++) await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1);
console.log(JSON.stringify(posts()));
"""

_B01_LIVE_REVISION = r"""
let liveRev = REV_A, delayA = false;
const emptyB = {ok:true,project_id:'B',actor_id:'owner',actor_verifiable:true,inbox_revision:1,help_requests:[],
  git_diff:{files:[]},turns:[],pending_approvals:[]};
handle = url => {
  if (url.includes('/scheduler/dispatch')) return response({error:'gateway_timeout'},504);
  if (delayA && url.includes('/turns') && url.includes('project=A')) return new Promise(() => {});
  if (url.includes('project=B') && (url.includes('/turns') || url.includes('/inbox'))) {
    return response(emptyB);
  }
  if (url.includes('/scheduler/routing')) {
    const rows = projects.map(row => row.project_id === 'A' ? {...row,live_revision:liveRev} : row);
    return response({ok:true,projects:rows,project_id:'A',actor_id:'owner',actor_verifiable:true,project_sha256:'f'.repeat(64),
      scheduler_routing:sr('approval_gated'),
      executor_inspection:{available_pools:['pool-A'],executors:[]}});
  }
  return null;
};
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
bootFullPage(); await wait(); await wait();
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1);
window.__coopMobileRoutingHook.syncTurns([]); await wait();
const persisted = Object.values(JSON.parse(store.get('coop_pending_tx_v2')));
assert(persisted.length > 0);
assert(persisted.every(tx => !Object.hasOwn(tx, 'list_checked')));
liveRev = 'c'.repeat(40); delayA = true;
bootFullPage(); await wait(); await wait();
for (const project of ['B','A']) {
  $('project-switcher').value = project; $('project-switcher').emit('change');
  await wait(); await wait(); await wait();
}
assert.equal($('mob-route-route').value, 'approval_gated');
for (let i = 0; i < 3; i++) {
  $('btn-voice-submit-help').click(); await wait(); await wait();
  assert.match($('mob-route-status').textContent, /⛔/);
  assert.match($('mob-route-status').textContent, /正在同步当前操作者与回合列表/);
  assert.equal(posts().length, 1);
}
console.log(JSON.stringify(posts()));
"""

_N01_SUMMARY_FAILURE = r"""
let failSummary = false;
handle = url => {
  if (failSummary && url.includes('/api/v1/control-center/summary')) {
    return response({error:'summary_unavailable'},503);
  }
  if (url.includes('/api/v1/discover/scan')) return response({ok:true,models:[],pools:[],probes:{},
    matrix_sync:{status:'stale_scan_superseded',resync_status:RESYNC,
      resync_error:RESYNC === 'failed' ? 'project_capability_matrix_corrupt' : undefined}});
  return null;
};
bootFullPage(); await wait(); await wait();
failSummary = true; $('btn-run-discovery-scan').click();
for (let i = 0; i < 8; i++) await wait();
const status = $('cc-scan-status').textContent;
assert.match(status, /最新配置基线加载失败/);
assert.match(status, /summary_unavailable/);
if (RESYNC === 'failed') assert.match(status, /project_capability_matrix_corrupt/);
assert.doesNotMatch(status, /并同步最新基线|并加载最新基线/);
"""


class FrontendR21ClosureTests(unittest.TestCase):
    def test_r21_b01_other_project_empty_turns_never_unlocks_cross_route_duplicate_dispatch(self):
        posts = json.loads(_run_full(_B01_CROSS_PROJECT))
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r21_b01_live_revision_change_and_reload_never_rotate_key_before_project_list_verified(self):
        posts = json.loads(_run_full(_B01_LIVE_REVISION))
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r21_n01_stale_scan_superseded_reports_summary_reload_failure_honestly(self):
        for resync_status in ('synced', 'failed'):
            with self.subTest(resync_status=resync_status):
                script = _N01_SUMMARY_FAILURE.replace('RESYNC', json.dumps(resync_status))
                _run_full(script)


if __name__ == '__main__':
    unittest.main()
