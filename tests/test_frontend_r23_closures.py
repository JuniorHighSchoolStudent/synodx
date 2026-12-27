"""R23 regressions for unreadable turn lookups and actor-scoped reconciliation."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synodx.dashboard_turn_routes import handle_turn_get
from synodx.mobile_task_turn_approval import deterministic_turn_id
from synodx.mobile_task_turn_store import create_task_turn, resolve_turn_store_dir, update_task_turn
from tests.test_frontend_r16_closures import _replay_dispatch_ledger, _run_full


def _fill(script, **values):
    for key, value in values.items():
        script = script.replace('__' + key.upper() + '__', json.dumps(value))
    return script


def _actor_turn(root, actor, key='shared-key', now=0.0):
    turn_id = deterministic_turn_id('A', actor, key)
    extra = {'project_id': 'A', 'created_actor_id': actor, 'idempotency_key': key}
    create_task_turn(root, prompt='task', mode='work', actor_id=actor, turn_id=turn_id,
                     now_ts=now, extra_fields=extra)
    return update_task_turn(root, turn_id, {'status': 'completed'}, now_ts=now + 0.1)


def _newer_turns(root):
    for index in range(1, 14):
        turn_id = f'new-{index}'
        extra = {'project_id': 'A', 'created_actor_id': 'actor-a', 'idempotency_key': turn_id}
        create_task_turn(root, prompt='task', mode='work', actor_id='actor-a', turn_id=turn_id,
                         now_ts=float(index), extra_fields=extra)
        update_task_turn(root, turn_id, {'status': 'completed'}, now_ts=index + 0.1)


def _turn_get(root, keys='k-5', actor='actor-a'):
    sent = {}
    handler = SimpleNamespace(server=SimpleNamespace(coop_state={}),
        _resolve_target=lambda _selector: (root, {'project_id': 'A'}, {}, {}),
        _send=lambda status, payload: sent.update(status=status, payload=payload))
    with mock.patch('synodx.dashboard_mobile_routes.authorize_read', return_value=True), mock.patch(
            'synodx.dashboard_mobile_routes.resolve_actor', return_value={'actor_id': actor}):
        handle_turn_get(handler, '/api/v1/turns', {'limit': ['12'], 'check_keys': [keys]}, None)
    return sent['status'], sent['payload']


def _fail_read(target):
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == target:
            raise OSError('sharing_violation')
        return original(path, *args, **kwargs)

    return read


def _check_b01_backend(test, root):
    _actor_turn(root, 'actor-a', key='k-5')
    _newer_turns(root)
    path = resolve_turn_store_dir(root) / (deterministic_turn_id('A', 'actor-a', 'k-5') + '.json')
    raw = path.read_text(encoding='utf-8')
    with mock.patch.object(Path, 'read_text', autospec=True, side_effect=_fail_read(path)):
        status, payload = _turn_get(root)
    test.assertEqual(status, 200)
    test.assertIs(payload['has_unreadable_turns'], True)
    test.assertEqual(payload['key_lookup']['k-5'], 'unverifiable')
    path.write_text('{bad', encoding='utf-8')
    status, payload = _turn_get(root)
    test.assertEqual((status, payload['has_unreadable_turns']), (200, True))
    test.assertEqual(payload['key_lookup']['k-5'], 'unverifiable')
    path.write_text(raw, encoding='utf-8')
    keys = ','.join(f'key-{index}' for index in range(65))
    status, payload = _turn_get(root, keys=keys)
    test.assertEqual(status, 200)
    test.assertIs(payload['key_lookup_truncated'], True)
    test.assertEqual(len(payload['key_lookup']), 64)


_PAGE = r"""
let liveRev = REV_A, origKey = '', lookupMode = 'unverifiable', delayTurns = false;
const unrelated = Array.from({length:12},(_,i)=>({turn_id:'new-'+i,project_id:'A',
  idempotency_key:'new-'+i,status:'completed'}));
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
const turnPage = () => {
  if (!origKey) return {ok:true,project_id:'A',actor_id:'actor-a',turns:[],pending_approvals:[],
    total_turns:0,has_more:false};
  const value = lookupMode === 'unverifiable' ? 'unverifiable' : null;
  return {ok:true,project_id:'A',actor_id:'actor-a',turns:unrelated,pending_approvals:[],
    total_turns:13,has_more:true,key_lookup:{[origKey]:value},has_unreadable_turns:lookupMode !== 'absent'};
};
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) {
    origKey = body.idempotency_key;
    return response({error:'gateway_timeout'},504);
  }
  if (url.includes('/turns')) {
    if (delayTurns && origKey) return new Promise(() => {});
    return response(turnPage());
  }
  if (url.includes('/scheduler/routing')) {
    const rows = projects.map(row => row.project_id === 'A' ? {...row,live_revision:liveRev} : row);
    return response({ok:true,projects:rows,project_id:'A',project_sha256:'f'.repeat(64),
      scheduler_routing:sr('approval_gated'),executor_inspection:{available_pools:['pool-A'],executors:[]}});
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

_BLOCK = r"""
lookupMode = __MODE__; liveRev = 'c'.repeat(40); bootFullPage();
for (let i = 0; i < 8; i++) await wait();
delayTurns = true;
for (let i = 0; i < 3; i++) {
  $('btn-voice-submit-help').click(); await wait(); await wait();
  assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1);
}
$('mob-route-route').value = 'direct_turn'; $('mob-route-route').emit('change');
for (let i = 0; i < 3; i++) {
  $('btn-voice-submit-help').click(); await wait(); await wait();
  assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1);
}
console.log(JSON.stringify(posts()));
"""

_REVOKE = r"""
lookupMode = 'absent'; liveRev = 'c'.repeat(40); bootFullPage();
for (let i = 0; i < 8; i++) await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.match($('mob-route-status').textContent, /⚠️/); assert.equal(posts().length, 1);
lookupMode = 'unverifiable'; window.dispatchEvent(new CustomEvent('coop:turns-updated'));
for (let i = 0; i < 8; i++) await wait();
$('btn-voice-submit-help').click(); await wait(); await wait();
assert.match($('mob-route-status').textContent, /⛔/); assert.equal(posts().length, 1);
console.log(JSON.stringify(posts()));
"""

_ACTOR_PAGE = r"""
let origKey = '';
const posts = () => calls.filter(c => c.url.includes('/scheduler/dispatch')).map(c => c.body);
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) {
    origKey = body.idempotency_key;
    return response({error:'gateway_timeout'},504);
  }
  if (url.includes('/turns')) {
    const other = {turn_id:'t-other',project_id:'A',created_actor_id:'actor-b',actor_id:'actor-b',
      idempotency_key:origKey,prompt:'task',mode:'work',route:'approval_gated',approval_required:true,
      requested_pool:'__follow_default__',expected_revision:REV_A,revision:REV_A,status:'completed'};
    return response({ok:true,project_id:'A',actor_id:'actor-a',turns:origKey ? [other] : [],
      pending_approvals:[],total_turns:origKey ? 1 : 0,has_more:false});
  }
  if (url.includes('/scheduler/routing')) return response({ok:true,projects,project_id:'A',
    project_sha256:'f'.repeat(64),scheduler_routing:sr('approval_gated'),
    executor_inspection:{available_pools:['pool-A'],executors:[]}});
  return null;
};
bootFullPage(); await wait(); await wait();
$('voice-turn-mode').value = 'work'; $('voice-turn-mode').emit('change');
$('voice-blurt-input').value = 'task'; $('voice-blurt-input').emit('input');
$('btn-voice-submit-help').click(); await wait(); await wait(); await wait();
assert.equal(posts().length, 1); bootFullPage();
for (let i = 0; i < 8; i++) await wait();
assert.equal($('voice-blurt-input').value, 'task');
assert.doesNotMatch($('mob-route-status').textContent, /已对账确认原请求已创建/);
const pending = Object.values(JSON.parse(store.get('coop_pending_tx_v2')));
assert(pending.some(tx => tx.key === origKey && tx.project_id === 'A'));
console.log(JSON.stringify(posts()));
"""


class FrontendR23ClosureTests(unittest.TestCase):
    def test_r23_b01_transient_turn_read_failure_and_corrupt_record_return_unverifiable_and_block_key_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            _check_b01_backend(self, Path(tmp))
        for mode in ('unverifiable', 'unreadable'):
            with self.subTest(mode=mode):
                posts = json.loads(_run_full(_fill(_PAGE + _SUBMIT + _BLOCK, mode=mode)))
                self.assertEqual(len(posts), 1)
                self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)
        posts = json.loads(_run_full(_PAGE + _SUBMIT + _REVOKE))
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r23_m01_actor_scoped_key_lookup_and_reconciliation_never_confirms_other_actors_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _actor_turn(root, 'actor-b')
            status, payload = _turn_get(root, keys='shared-key')
            self.assertEqual((status, payload['actor_id']), (200, 'actor-a'))
            self.assertIsNone(payload['key_lookup']['shared-key'])
            _actor_turn(root, 'actor-a', now=2.0)
            status, payload = _turn_get(root, keys='shared-key')
            self.assertEqual(status, 200)
            self.assertEqual(payload['key_lookup']['shared-key']['created_actor_id'], 'actor-a')
        posts = json.loads(_run_full(_ACTOR_PAGE))
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)


if __name__ == '__main__':
    unittest.main()
