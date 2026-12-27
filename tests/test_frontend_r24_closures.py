"""R24 regressions for stale negative lookups and fail-closed actor identity."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.dashboard_mobile_routes import AuthDenied
from synodx.dashboard_simple_mode import build_simple_mode_projection
from synodx.dashboard_simple_mode_ui import get_simple_mode_css
from synodx.dashboard_snapshot_service import build_dashboard_snapshot
from synodx.dashboard_turn_routes import handle_turn_get
from synodx.mobile_task_turn_approval import deterministic_turn_id
from synodx.mobile_task_turn_store import create_task_turn, resolve_turn_store_dir, update_task_turn
from tests.test_frontend_r16_closures import _replay_dispatch_ledger, _run_full

_PAGE = r"""
let origKey = '', secondKey = '', liveRev = REV_A, turnsMode = 'neg', actorMode = 'actor-a';
let negServed = 0, turnServed = 0, err500 = 0, pendingStarted = 0;
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
const turnOf = (key, actor) => ({turn_id:'t-' + actor, project_id:'A', created_actor_id:actor, actor_id:actor,
  idempotency_key:key, prompt:'task', mode:'work', route:'approval_gated', approval_required:true,
  requested_pool:'__follow_default__', expected_revision:REV_A, revision:REV_A, status:'completed'});
const pageOf = () => {
  const keyed = origKey ? {[origKey]: null} : {};
  if (actorMode === 'unverifiable') return {ok:true, project_id:'A', actor_id:null, actor_verifiable:false,
    turns: origKey ? [turnOf(origKey, 'actor-b')] : [], pending_approvals:[], total_turns:0, has_more:false,
    key_lookup: origKey ? {[origKey]:'unverifiable'} : {}, has_unreadable_turns:false};
  if (actorMode === 'actor-b') return {ok:true, project_id:'A', actor_id:'actor-b', actor_verifiable:true,
    turns:[], pending_approvals:[], total_turns:0, has_more:false, key_lookup:keyed, has_unreadable_turns:false};
  if (actorMode === 'actor-a-own') {
    const own = turnOf(origKey, 'actor-a');
    return {ok:true, project_id:'A', actor_id:'actor-a', actor_verifiable:true, turns:[own],
      pending_approvals:[], total_turns:1, has_more:false, key_lookup:{[origKey]:own}, has_unreadable_turns:false};
  }
  return {ok:true, project_id:'A', actor_id:'actor-a', actor_verifiable:true, turns:[],
    pending_approvals:[], total_turns:0, has_more:false, key_lookup:keyed, has_unreadable_turns:false};
};
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) {
    const k = body && body.idempotency_key;
    if (k) { if (!origKey) origKey = k; else secondKey = k; }
    return response({error:'gateway_timeout'}, 504);
  }
  if (url.includes('/turns')) {
    if (turnsMode === '500') { err500++; return response({error:'internal_error'}, 500); }
    if (turnsMode === 'pending') { pendingStarted++; return new Promise(() => {}); }
    if (origKey && turnsMode === 'neg') negServed++;
    turnServed++;
    return response(pageOf());
  }
  if (url.includes('/scheduler/routing')) {
    const rows = projects.map(row => row.project_id === 'A' ? {...row, live_revision:liveRev} : row);
    return response({ok:true, projects:rows, project_id:'A', project_sha256:'f'.repeat(64),
      scheduler_routing:sr('approval_gated'), executor_inspection:{available_pools:['pool-A'], executors:[]}});
  }
  return null;
};
const settle = async (n=4) => { for (let i = 0; i < n; i++) await wait(); };
const waitUntil = async (fn, n=60) => { for (let i = 0; i < n; i++) { if (fn()) return; await wait(); } assert(fn()); };
const submit = async () => {
  bootFullPage(); await settle(3);
  $('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
  $('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
  $('btn-voice-submit-help').click(); await settle(4);
  assert.equal(posts().length, 1); assert(origKey);
};
const clickBlocked = async n => {
  for (let i = 0; i < n; i++) {
    $('btn-voice-submit-help').click(); await settle(2);
    assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1);
  }
};
const switchRoute = () => { $('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change'); };
const syncNow = async (n=5) => { const seen = turnServed; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await waitUntil(() => turnServed > seen); await settle(n); };
const negativeRound = async () => { await waitUntil(() => negServed >= 2); await settle(4); };
"""

_M_500 = r"""
await submit(); await negativeRound();
liveRev = 'c'.repeat(40); await window.__coopMobileRoutingHook.refresh('A'); await settle(4);
turnsMode = '500'; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await waitUntil(() => err500 >= 1); await settle(4);
assert.equal($('voice-blurt-input').value, '');
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
await clickBlocked(2); switchRoute(); await clickBlocked(2);
console.log(JSON.stringify(posts()));
"""

_M_PENDING = r"""
await submit(); await negativeRound();
liveRev = 'c'.repeat(40); await window.__coopMobileRoutingHook.refresh('A'); await settle(4);
turnsMode = 'pending'; window.dispatchEvent(new CustomEvent('coop:turns-updated'));
await waitUntil(() => pendingStarted >= 1); await settle(2);
assert.equal($('voice-blurt-input').value, '');
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
await clickBlocked(2); switchRoute(); await clickBlocked(2);
console.log(JSON.stringify(posts()));
"""

_M_500_CROSS = r"""
await submit(); await negativeRound();
turnsMode = '500'; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await waitUntil(() => err500 >= 1); await settle(4);
assert.equal($('voice-blurt-input').value, '');
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
switchRoute(); await clickBlocked(2);
console.log(JSON.stringify(posts()));
"""

_M_SYNC_NO_META = r"""
bootFullPage(); await settle(3);
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
turnsMode = 'pending'; $('btn-voice-submit-help').click(); await settle(4);
assert.equal(posts().length, 1); assert(origKey);
window.__coopMobileRoutingHook.syncTurns([]);
liveRev = 'c'.repeat(40); await window.__coopMobileRoutingHook.refresh('A'); await settle(4);
await waitUntil(() => pendingStarted >= 1); await settle(2);
await clickBlocked(2); switchRoute(); await clickBlocked(2);
console.log(JSON.stringify(posts()));
"""

_M_RECOVER = r"""
await submit(); await negativeRound();
liveRev = 'c'.repeat(40); await window.__coopMobileRoutingHook.refresh('A'); await settle(4);
turnsMode = '500'; window.dispatchEvent(new CustomEvent('coop:turns-updated')); await waitUntil(() => err500 >= 1); await settle(4);
assert.equal($('voice-blurt-input').value, '');
turnsMode = 'neg'; await syncNow(6);
assert.equal($('voice-blurt-input').value, '');
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await settle(3);
assert.match($('mob-route-status').textContent, /⚠️/); assert.equal(posts().length, 1);
$('btn-voice-submit-help').click(); await settle(5);
assert.equal(posts().length, 2); assert.notEqual(secondKey, origKey);
console.log(JSON.stringify(posts()));
"""

_ACTOR = r"""
await submit();
actorMode = 'unverifiable'; await syncNow(5);
assert.equal($('voice-blurt-input').value, '');
assert.doesNotMatch($('mob-route-status').textContent, /已对账确认原请求已创建/);
const saved = Object.values(JSON.parse(store.get('coop_pending_tx_v2'))).find(tx => tx.key === origKey);
assert(saved); assert.equal(saved.actor_id, 'actor-a');
liveRev = 'c'.repeat(40); await window.__coopMobileRoutingHook.refresh('A'); await settle(4);
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await settle(4);
assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1);
actorMode = 'actor-b'; await syncNow(5);
assert.equal($('voice-blurt-input').value, '');
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await settle(3);
assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1);
assert.equal(Object.values(JSON.parse(store.get('coop_pending_tx_v2'))).find(tx => tx.key === origKey).actor_id, 'actor-a');
actorMode = 'actor-a-own'; await syncNow(6);
assert.equal(store.get('coop_pending_tx_v2'), '{}');
assert.equal($('voice-blurt-input').value, '');
assert.match($('mob-route-status').textContent, /已对账确认原请求已创建/);
console.log(JSON.stringify(posts()));
"""


def _completed_turn(root, actor, key, *, turn_id=None, legacy=False):
    tid = turn_id or deterministic_turn_id('A', actor, key)
    extra = {'project_id': 'A', 'idempotency_key': key}
    if not legacy:
        extra['created_actor_id'] = actor
    create_task_turn(root, prompt='task', mode='work', actor_id=actor, turn_id=tid, now_ts=0.0, extra_fields=extra)
    update_task_turn(root, tid, {'status': 'completed'}, now_ts=0.1)
    if legacy:
        path = resolve_turn_store_dir(root) / f'{tid}.json'
        row = json.loads(path.read_text(encoding='utf-8'))
        row.pop('actor_id', None)
        row.pop('created_actor_id', None)
        path.write_text(json.dumps(row), encoding='utf-8')


def _turn_get(root, keys, resolve=None):
    sent = {}
    handler = SimpleNamespace(server=SimpleNamespace(coop_state={}),
        _resolve_target=lambda _selector: (root, {'project_id': 'A'}, {}, {}),
        _send=lambda status, payload: sent.update(status=status, payload=payload))
    answer = resolve or {'return_value': {'actor_id': 'actor-a'}}
    with mock.patch('synodx.dashboard_mobile_routes.authorize_read', return_value=True), mock.patch(
            'synodx.dashboard_mobile_routes.resolve_actor', **answer):
        handle_turn_get(handler, '/api/v1/turns', {'limit': ['12'], 'check_keys': [keys]}, None)
    return sent['status'], sent['payload']


def _assert_identity_backend(test):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _completed_turn(root, 'actor-b', 'shared-key')
        for resolve in ({'side_effect': AuthDenied('forbidden_csrf_token')}, {'return_value': {'role': 'viewer'}}):
            with test.subTest(identity=resolve):
                status, payload = _turn_get(root, 'shared-key', resolve)
                test.assertEqual(status, 200)
                test.assertIsNone(payload['actor_id'])
                test.assertIs(payload['actor_verifiable'], False)
                test.assertEqual(payload['key_lookup']['shared-key'], 'unverifiable')
        _completed_turn(root, None, 'legacy-key', turn_id='legacy-turn', legacy=True)
        status, payload = _turn_get(root, 'legacy-key')
        test.assertEqual(status, 200)
        test.assertEqual(payload['key_lookup']['legacy-key'], 'unverifiable')


_BANNER_SCENARIO = r"""
let snapMode = "503", snapAlerts = [];
handle = (url) => {
  if (!url.includes("/snapshot")) return null;
  if (snapMode === "503") return response({error:"unavailable"}, 503);
  return response({project_id:"A", projects:["A","B"], swimlane_topology:{lanes:[], nodes:[], edges:[]}, pools:[],
    config_view:{project_sha256:"1".repeat(64), effective_digest:"1".repeat(64), effective:{mode:"observe", watchdog_idle_timeout_sec:220, watchdog_wall_timeout_sec:900}},
    simple_mode_view:{safety_alerts:snapAlerts}});
};
bootFullPage(); await wait(); await wait(); await wait();
const box = $("simple-safety-alerts"), reload = () => window.dispatchEvent(new CustomEvent("coop:config-applied"));
assert.equal(box.getAttribute("data-empty"), "0"); assert.match(box.innerHTML, /安全状态暂不可核验/);
snapMode = "ok"; snapAlerts = []; reload(); await wait(); await wait(); await wait();
assert.equal(box.getAttribute("data-empty"), "1"); assert.match(box.innerHTML, /当前没有安全警示/);
snapAlerts = [{alert_id:"pool_blocked:pool-a", alert_type:"pool_blocked", severity:"high", title:"模型源池 pool-a 暂不可用", detail:"原因：暂停", hideable:false, observed_model_label:"observed_model: unknown"}];
reload(); await wait(); await wait(); await wait();
assert.equal(box.getAttribute("data-empty"), "0"); assert.match(box.innerHTML, /模型源池 pool-a 暂不可用/);
"""

class FrontendR24ClosureTests(unittest.TestCase):
    def test_r24_b01_stale_negative_lookup_revoked_on_revision_drift_http500_and_inflight_refresh_across_routes(self):
        for mode, script in (('http500', _M_500), ('pending', _M_PENDING),
                             ('http500-cross', _M_500_CROSS), ('sync-no-meta', _M_SYNC_NO_META)):
            with self.subTest(mode=mode):
                posts = json.loads(_run_full(_PAGE + script))
                self.assertEqual(len(posts), 1)
                self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)
        posts = json.loads(_run_full(_PAGE + _M_RECOVER))
        self.assertEqual(len(posts), 2)
        self.assertNotEqual(posts[0]['idempotency_key'], posts[1]['idempotency_key'])
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 2)

    def test_r24_m01_missing_caller_identity_legacy_ownerless_turn_and_operator_switch_recovery(self):
        _assert_identity_backend(self)
        posts = json.loads(_run_full(_PAGE + _ACTOR))
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_user_disabled_pool_gates_suppressed_and_empty_safety_banner_collapsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'project.json'
            config.write_text(json.dumps({'pool_gates': {
                'pool-off-a': False, 'pool-off-b': {'enabled': False, 'reason': 'paused'}, 'pool-on': True}}),
                encoding='utf-8')
            snapshot = build_dashboard_snapshot(root, global_config_path=root / 'global.json',
                                                project_config_path=config)
        self.assertEqual(snapshot['simple_mode_view']['safety_alerts'], [])
        cases = (
            {'pools': [{'backend_pool_id': 'pool-quota', 'allowed': False, 'gate_status': 'blocked_by_pool_gate', 'quota_exhausted': True}]},
            {'pools': [{'backend_pool_id': 'pool-unknown', 'allowed': False, 'gate_status': 'blocked_by_pool_gate', 'reason': 'unknown_backend_pool'}]},
            {'pools': [{'backend_pool_id': 'pool-closed', 'allowed': False, 'gate_status': 'closed', 'reason': 'gate closed'}]},
            {'scheduler_safety': {'blocked_errors': ['pool_disabled_by_gate']}},
        )
        for case in cases:
            with self.subTest(case=case):
                alerts = build_simple_mode_projection(case)['safety_alerts']
                self.assertEqual([(a['alert_type'], a['hideable']) for a in alerts],
                                 [('pool_blocked', False)])
        self.assertIn('#simple-safety-alerts[data-empty="1"] { display: none !important; }',
                      get_simple_mode_css())
        _run_full(_BANNER_SCENARIO)


if __name__ == '__main__':
    unittest.main()
