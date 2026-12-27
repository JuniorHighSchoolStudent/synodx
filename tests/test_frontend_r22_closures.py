"""R22 regressions for paginated reconciliation and honest scan resync states."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.dashboard_control_center_routes import _sync_scan_matrix
from synodx.dashboard_turn_routes import handle_turn_get
from synodx.mobile_task_turn_approval import create_idempotent_turn
from synodx.mobile_task_turn_store import get_task_turn, resolve_turn_store_dir
from synodx.store_locked_json import atomic_write_compact_json
from tests.test_frontend_r16_closures import _replay_dispatch_ledger, _run_full


def _save_turn(root, turn):
    path = resolve_turn_store_dir(root) / (turn['turn_id'] + '.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_compact_json(path, turn)
    return dict(turn)


def _seed_turn(root, index, status):
    turn = {'turn_id': f't-{index}', 'idempotency_key': f'k-{index}', 'created_actor_id': 'owner', 'actor_id': 'owner',
            'request_payload_digest': f'd-{index}', 'created_at': float(index), 'status': status}
    return create_idempotent_turn(
        resolve_turn_store_dir(root), turn_id=turn['turn_id'], payload_digest=turn['request_payload_digest'],
        expected_revision='rev', live_revision='rev',
        read_turn=lambda tid, strict_corrupt=False: get_task_turn(root, tid, strict_corrupt=strict_corrupt),
        write_turn=lambda: _save_turn(root, turn))[0]


def _fill(script, **values):
    for key, value in values.items():
        script = script.replace('__' + key.upper() + '__', json.dumps(value))
    return script


_TURN_PAGE = r"""
let liveRev = REV_A, origKey = '', reconcile = false, delayTurns = false;
const unrelated = Array.from({length:12},(_,i)=>({turn_id:'new-'+i,project_id:'A',idempotency_key:'new-'+i,status:'completed'}));
const original = () => ({turn_id:'t-original',created_actor_id:'owner',project_id:'A',idempotency_key:origKey,prompt:'task',mode:'work',
  route:'approval_gated',approval_required:true,requested_pool:'__follow_default__',expected_revision:REV_A,revision:REV_A,status:__STATUS__});
const page = () => ({ok:true,actor_id:'owner',actor_verifiable:true,project_id:'A',turns:unrelated,pending_approvals:[],total_turns:13,has_more:true});
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) { origKey = body.idempotency_key; return response({error:'gateway_timeout'},504); }
  if (url.includes('/turns')) {
    if (!origKey) return response({ok:true,actor_id:'owner',actor_verifiable:true,project_id:'A',turns:[],pending_approvals:[],total_turns:0,has_more:false});
    if (delayTurns) return new Promise(() => {});
    const p = page();
    if (reconcile && __MODE__ === 'hit') p.key_lookup = {[origKey]:original()};
    if (reconcile && __MODE__ === 'absent') p.key_lookup = {[origKey]:null};
    if (reconcile && __MODE__ === 'fallback' && url.includes('limit=100')) {
      p.turns = [...unrelated,original()]; p.has_more = false;
    }
    return response(p);
  }
  if (url.includes('/scheduler/routing')) {
    const rows = projects.map(row => row.project_id === 'A' ? {...row,live_revision:liveRev} : row);
    return response({ok:true,actor_id:'owner',actor_verifiable:true,projects:rows,project_id:'A',project_sha256:'f'.repeat(64),scheduler_routing:sr('approval_gated'),
      executor_inspection:{available_pools:['pool-A'],executors:[]}});
  }
  return null;
};
"""

_SUBMIT = r"""
bootFullPage(); await wait(); await wait();
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await wait(); await wait(); await wait();
assert.equal(posts().length, 1); assert(origKey);
"""

_POSITIVE = r"""
liveRev = 'c'.repeat(40); reconcile = true;
if (__ACTION__ === 'reload') bootFullPage();
else {
  window.dispatchEvent(new CustomEvent('coop:remote-config-updated',{detail:{project_id:'A'}}));
  window.dispatchEvent(new CustomEvent('coop:turns-updated'));
}
for (let i = 0; i < 8; i++) await wait();
assert.equal(store.get('coop_pending_tx_v2'), '{}');
$('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.equal(posts().length, 1); console.log(JSON.stringify(posts()));
"""

_TRUNCATED = r"""
liveRev = 'c'.repeat(40); reconcile = true;
if (__ACTION__ === 'reload') bootFullPage();
else window.dispatchEvent(new CustomEvent('coop:turns-updated'));
for (let i = 0; i < 8; i++) await wait();
if (__DIRECT__) { $('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change'); }
for (let i = 0; i < 3; i++) {
  $('btn-voice-submit-help').click(); await wait(); await wait();
  assert.match($('mob-route-status').textContent, /⛔/);
  if (!__DIRECT__) assert.match($('mob-route-status').textContent, /尚未完成当前项目列表对账核实/);
  assert.equal(posts().length, 1);
}
console.log(JSON.stringify(posts()));
"""

_REARM = r"""
liveRev = 'c'.repeat(40); reconcile = true; bootFullPage();
for (let i = 0; i < 8; i++) await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.match($('mob-route-status').textContent, /⚠️/); assert.equal(posts().length, 1);
const clean = () => Object.values(JSON.parse(store.get('coop_pending_tx_v2'))).every(tx =>
  !Object.hasOwn(tx,'rearmedRev') && !Object.hasOwn(tx,'list_checked'));
assert(clean()); delayTurns = __DELAY__; bootFullPage();
for (let i = 0; i < 8; i++) await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.match($('mob-route-status').textContent, __DELAY__ ? /⛔/ : /⚠️/);
assert.equal(posts().length, 1); assert(clean());
"""

_STORAGE_RECOVERY = r"""
$('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
const storage = window.sessionStorage, normalSet = storage.setItem;
storage.setItem = function(k,v) {
  if (k === 'coop_pending_tx_v2') throw new Error('QuotaExceededError');
  return normalSet.call(this,k,v);
};
window.__coopMobileRoutingHook.syncTurns([original()]); await wait();
assert.match($('mob-route-status').textContent, /⛔.*本地事务存储写入失败/);
storage.setItem = normalSet;
window.__coopMobileRoutingHook.syncTurns([original()]); await wait();
assert.doesNotMatch($('mob-route-status').textContent, /⛔|本地事务存储写入失败/);
"""

_SCAN_MISSING = r"""
let failSummary = false;
handle = url => {
  if (url.includes('/api/v1/discover/scan')) return response({ok:true,models:[],pools:[],probes:{},
    matrix_sync:{status:'stale_scan_superseded'}});
  if (failSummary && url.includes('/api/v1/control-center/summary')) return response({error:'summary_unavailable'},503);
  return null;
};
bootFullPage(); await wait(); await wait(); failSummary = true; $('btn-run-discovery-scan').click();
for (let i = 0; i < 8; i++) await wait();
const status = $('cc-scan-status').textContent;
assert.match(status, /能力矩阵未执行重同步/); assert.match(status, /summary_unavailable/);
assert.doesNotMatch(status, /能力矩阵已重同步/);
"""

_SCAN_RACE = r"""
let oldSummary, delaySummary = false;
handle = url => {
  if (url.includes('/api/v1/discover/scan')) return response({ok:true,models:[],pools:[],probes:{},
    matrix_sync:{status:'stale_scan_superseded',resync_status:'synced'}});
  if (delaySummary && url.includes('/api/v1/control-center/summary')) {
    delaySummary = false; return new Promise(resolve => { oldSummary = resolve; });
  }
  return null;
};
bootFullPage(); await wait(); await wait(); delaySummary = true; $('btn-run-discovery-scan').click();
for (let i = 0; i < 5; i++) await wait(); assert(oldSummary);
window.dispatchEvent(new CustomEvent('coop:remote-config-updated',{detail:{project_id:'A'}}));
for (let i = 0; i < 8; i++) await wait(); assert.equal($('cc-scan-status').textContent,'已加载');
oldSummary(response({error:'summary_unavailable'},503));
for (let i = 0; i < 8; i++) await wait();
assert.equal($('cc-scan-status').textContent,'已加载');
assert.doesNotMatch($('cc-scan-status').textContent, /最新配置基线加载失败：已加载/);
"""


class FrontendR22ClosureTests(unittest.TestCase):
    def test_r22_b01_turns_route_check_keys_resolves_beyond_recent_page_and_missing_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            statuses = ('running', 'queued', 'completed', 'awaiting_approval')
            for index in range(15):
                _seed_turn(root, index, statuses[index % len(statuses)])
            sent = {}
            handler = SimpleNamespace(server=SimpleNamespace(coop_state={}),
                _resolve_target=lambda _selector: (root, None, {}, {}),
                _send=lambda status, payload: sent.update(status=status, payload=payload))
            with mock.patch('synodx.dashboard_mobile_routes.authorize_read', return_value=True), mock.patch(
                    'synodx.dashboard_mobile_routes.resolve_actor', return_value={'actor_id': 'owner'}):
                handle_turn_get(handler, '/api/v1/turns', {'limit': ['12'], 'check_keys': ['k-2,k-absent']}, None)
        payload = sent['payload']
        self.assertEqual((sent['status'], len(payload['turns']), payload['total_turns']), (200, 12, 15))
        self.assertIs(payload['has_more'], True)
        self.assertEqual(payload['key_lookup']['k-2']['idempotency_key'], 'k-2')
        self.assertIsNone(payload['key_lookup']['k-absent'])

    def test_r22_b01_paginated_turns_position_12_vs_13_truncated_and_reload_rearm_matrix(self):
        for status in ('completed', 'running', 'queued'):
            for mode in ('hit', 'fallback'):
                for action in ('reload', 'revision'):
                    with self.subTest(status=status, mode=mode, action=action):
                        script = _fill(_TURN_PAGE + _SUBMIT + _POSITIVE, status=status, mode=mode, action=action)
                        posts = json.loads(_run_full(script))
                        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)
        for action, direct in (('reload', False), ('revision', True)):
            with self.subTest(truncated=True, action=action):
                script = _fill(_TURN_PAGE + _SUBMIT + _TRUNCATED, status='completed', mode='truncated', action=action, direct=direct)
                posts = json.loads(_run_full(script))
                self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)
        for delay in (False, True):
            with self.subTest(rearm_reload_pending=delay):
                _run_full(_fill(_TURN_PAGE + _SUBMIT + _REARM, status='completed', mode='absent', delay=delay))

    def test_r22_spec_minor1_persist_recovery_clears_stale_storage_error_banner(self):
        _run_full(_fill(_TURN_PAGE + _SUBMIT + _STORAGE_RECOVERY, status='completed', mode='hit'))

    def test_r22_m06_and_n01_lock_race_resync_missing_status_honesty_and_superseded_summary(self):
        for second in ('synced', 'failed'):
            with self.subTest(resync=second):
                stale = ValueError('stale_config_digest')
                stale.code = 'stale_config_digest'
                effect = [stale, {} if second == 'synced' else RuntimeError('resync_failed')]
                with mock.patch('synodx.dashboard_control_center_routes.load_effective_config',
                                return_value={'effective_digest': 'new'}), mock.patch(
                                    'synodx.dashboard_control_center_routes.sync_project_capability_matrix',
                                    side_effect=effect) as sync:
                    result = {}
                    _sync_scan_matrix('.', {'root': '.'}, {}, {'effective_digest': 'old'}, result,
                                      latest_view={'effective_digest': 'old'})
                self.assertEqual(sync.call_count, 2)
                self.assertEqual(result['matrix_sync']['status'], 'stale_scan_superseded')
                self.assertEqual(result['matrix_sync']['resync_status'], second)
        _run_full(_SCAN_MISSING)
        _run_full(_SCAN_RACE)


if __name__ == '__main__':
    unittest.main()
