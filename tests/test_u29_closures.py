"""End-to-end regression closures for the audit-r28 review items."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.capability_evidence_ledger import record_evidence
from synodx.dashboard_simple_mode import build_simple_mode_projection
from synodx.dashboard_snapshot_service import preview_dashboard_config
from synodx.dispatch_governance_gate import _check_audit_seats, _extract_write_set
from synodx.dispatch_seats import select_seats
from synodx.mobile_task_turn_approval import deterministic_turn_id
from synodx.store_project_capability_matrix import (
    ProjectCapabilityMatrixCorruptError, resolve_project_matrix_path,
    save_synced_project_matrix)
from tests.test_frontend_layout_fullpage import _run_full
from tests.test_u16_backend_and_gate import executor, write_json
from tests.test_u28_closures import _JS, _model

_B01 = _JS + r"""
let actorNow='actor-a', keyTask='', keyOther='', tasks=0, out={};
handle = (url,id,body) => {
  if (url.includes('/scheduler/dispatch')) {
    const n=++tasks; if (body.prompt==='task'&&!keyTask) keyTask=body.idempotency_key;
    if (body.prompt==='other'&&!keyOther) keyOther=body.idempotency_key;
    if (n<=2) return response({error:'gateway_timeout'},504);
    return response({ok:true,turn:{turn_id:'t-new',status:'queued',project_id:'A',idempotency_key:body.idempotency_key}});
  }
  if (url.includes('/turns')) return response(turnPage(actorNow,keyTask));
  if (url.includes('/scheduler/routing')) return routing(actorNow);
  return null;
};
await boot(); $('btn-voice-submit-help').click(); await settle();
$('voice-blurt-input').value='other'; $('voice-blurt-input').emit('input'); $('btn-voice-submit-help').click(); await settle();
assert.equal(posts().length,2);
const pending=JSON.parse(store.get('coop_pending_tx_v2')); const vals=Object.values(pending);
assert.equal(vals.length,2); vals.forEach(t=>delete t.actor_id);
store.set('coop_pending_tx_v2',JSON.stringify(pending));
store.set('coop_pending_tx_v1',JSON.stringify({A:vals[0],A_other:vals[1]}));
actorNow='actor-b'; bootFullPage(); await settle(6); fill(); $('btn-voice-submit-help').click(); await settle();
out.first={count:posts().length,key:document.querySelector('.mob-clear-unattributed-tx')?.dataset.key||''};
quotaBlockKey='coop_pending_tx_v2'; document.querySelector('.mob-clear-unattributed-tx').click(); await settle();
out.quota={status:$('mob-route-status').textContent,
  keys:Object.values(JSON.parse(store.get('coop_pending_tx_v2'))).map(t=>t.key).sort()};
$('btn-voice-submit-help').click(); await settle();
out.quota.count=posts().length; out.quota.blockedStatus=$('mob-route-status').textContent;
quotaBlockKey=''; $('btn-voice-submit-help').click(); await settle();
document.querySelector('.mob-clear-unattributed-tx').click(); await settle();
$('btn-voice-submit-help').click(); await settle();
out.task={count:posts().length,newKey:posts().at(-1).idempotency_key,prompt:posts().at(-1).prompt};
$('voice-blurt-input').value='other'; $('voice-blurt-input').emit('input'); $('btn-voice-submit-help').click(); await settle();
const left=document.querySelector('.mob-clear-unattributed-tx');
out.other={count:posts().length,status:$('mob-route-status').textContent,key:left?left.dataset.key:'',
  remaining:Object.values(JSON.parse(store.get('coop_pending_tx_v2'))).map(t=>t.key)};
out.keys={keyTask,keyOther}; console.log(JSON.stringify(out));
"""

_M04 = _JS + r"""
let mode='init';
const alert={alert_id:'pool_blocked:P',alert_type:'pool_blocked',severity:'high',title:'quota_exhausted',detail:'quota_exhausted',hideable:false};
const counts={permission_request:0,execution_failure:0,pool_blocked:0,executor_failover:0};
const view=()=>mode==='init'?{safety_alerts:[alert]}
  :mode==='zero'?{alerts_state:'ok',non_hideable_enforced:true,safety_alert_counts:counts,safety_alerts:[]}
  :mode==='stale'?{alerts_state:'stale',safety_alerts:[]}
  :mode==='unknown'?{alerts_state:'unknown',safety_alerts:[]}
  :mode==='counts'?{alerts_state:'ok',safety_alert_counts:{pool_blocked:1},safety_alerts:[]}
  :{alerts_state:'ok',non_hideable_enforced:false,safety_alerts:[]};
handle = url => url.includes('/snapshot') ? response({project_id:'A',projects:['A'],
  config_view:{project_sha256:'1'.repeat(64),effective_digest:'1'.repeat(64),
    effective:{mode:'observe',watchdog_idle_timeout_sec:220,watchdog_wall_timeout_sec:900}},
  swimlane_topology:{lanes:[],nodes:[],edges:[]},pools:[],simple_mode_view:view()}) : null;
bootFullPage(); await settle(8); assert.match($('simple-safety-alerts').innerHTML,/quota_exhausted/);
const results={};
for (const m of ['stale','unknown','counts','unenforced']) {
  mode=m; window.dispatchEvent(new CustomEvent('coop:config-applied')); await settle(8);
  const el=$('simple-safety-alerts'), html=el.innerHTML;
  results[m]={empty:el.getAttribute('data-empty'),unverified:html.includes('安全状态暂不可核验'),quota:html.includes('quota_exhausted')};
}
mode='zero'; window.dispatchEvent(new CustomEvent('coop:config-applied')); await settle(8);
results.zero={empty:$('simple-safety-alerts').getAttribute('data-empty')};
console.log(JSON.stringify(results));
"""


def _audit_models():
    return [_model(f'S{i}', f'A{i}', f'fa{i}', 'tier_s1') for i in range(1, 6)]


def _seed_models(root, models):
    write_json(root / '.synodx' / 'discovered-models.json', {'models': models})
    executors = [executor(m['pool'], m['model_id']) for m in models
                 if (m.get('capability_tier') or '').startswith('tier_e')]
    write_json(root / '.synodx' / 'turn-executors.json', executors)
    for row in models:
        tier = row.get('capability_tier') or ''
        evidence = 'verified_isolated_write' if tier.startswith('tier_e') else 'verified_readonly_invocation'
        record_evidence(root, pool=row['pool'], model=row['model_id'],
                        evidence_tier=evidence, now_ts=1000, ttl_seconds=500)


def _preview(root, patch):
    return preview_dashboard_config(
        root, patch, global_config_path=root / 'g.json', project_config_path=root / 'p.json')


def _audit_executor(pool, model):
    """正常模拟的审监执行器：显式 ask 模式与只读申报。"""
    row = executor(pool, model)
    row['modes'] = ['ask']
    row['declared_readonly'] = True
    return row


def _select_u29(root, models, policy, execs, audits, exhausted=()):
    executors = []
    for model in models:
        tier = model.get('capability_tier') or ''
        if tier.startswith('tier_e'):
            executors.append(executor(model['pool'], model['model_id']))
        elif tier.startswith('tier_s'):
            executors.append(_audit_executor(model['pool'], model['model_id']))
    quota = {(m['pool'], m['model_id']): {'quota_exhausted': (m['pool'], m['model_id']) in exhausted,
              'credit_multiplier': 0.5} for m in models}
    return select_seats(
        root, models=models, selection_policy=policy, executors=executors, exec_roles=execs,
        audit_roles=audits, now_ts=1000, quota_evidence=quota, wave_scoped_concurrency=True)


def _quota_rows():
    healthy = {'quota_exhausted': False, 'quota_source': 'live_probe',
               'quota_updated_at': 100, 'quota_verified_at': 100}
    return {
        'P:M1': {'pool': 'P', 'model_id': 'M1', 'quota_exhausted': True,
                 'quota_source': 'runtime_failure', 'quota_updated_at': 100},
        'P:M2': {'pool': 'P', 'model_id': 'M2', **healthy},
        'B:E2': {'pool': 'B', 'model_id': 'E2', **healthy}}


def _preview_hold(root, patch):
    out = _preview(root, patch)['allocation_preview']
    return out['ok'], out['allocation'], out['hold_reason']


class U29ClosureTests(unittest.TestCase):
    def test_r28_b01_multi_tx_exact_recovery_and_storage_failure_rollback(self):
        out = json.loads(_run_full(_B01))
        key_task, key_other = out['keys']['keyTask'], out['keys']['keyOther']
        self.assertTrue(key_task and key_other and key_task != key_other)
        self.assertEqual((out['first']['count'], out['first']['key']), (2, key_task))
        self.assertTrue(out['quota']['status'].startswith('⛔'))
        self.assertEqual(set(out['quota']['keys']), {key_task, key_other})
        self.assertEqual(out['quota']['count'], 2)
        self.assertTrue(out['quota']['blockedStatus'].startswith('⛔'))
        self.assertEqual((out['task']['count'], out['task']['prompt']), (3, 'task'))
        self.assertNotEqual(out['task']['newKey'], key_task)
        self.assertEqual(out['other']['count'], 3)
        self.assertTrue(out['other']['status'].startswith('⛔'))
        self.assertEqual(out['other']['key'], key_other)
        self.assertEqual(out['other']['remaining'], [key_other])
        self.assertNotEqual(
            deterministic_turn_id('A', 'actor-a', key_other),
            deterministic_turn_id('A', 'actor-a', 'new-key'))

    def test_r28_m01_exhausted_candidate_does_not_displace_healthy_preview_survivor(self):
        models = [_model('P', 'M1', 'fm', 'tier_e1'), _model('P', 'M2', 'fm', 'tier_e1'),
                  _model('B', 'E2', 'fb', 'tier_e2'), *_audit_models()]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_models(root, models)
            save_synced_project_matrix(root, project_id='A', config_digest='d',
                pools={'P': {}, 'B': {}}, models=_quota_rows(), now_ts=100)
            patch = {'ranking_preference': 'capability_first'}
            preview = _preview(root, patch)['allocation_preview']
            self.assertIs(preview['ok'], True)
            selected = _select_u29(root, models, patch, ('EXEC-E1', 'EXEC-E2'),
                ('REVIEW-1', 'REVIEW-2', 'REVIEW-3', 'SUP-1', 'SUP-2'), exhausted={('P', 'M1')})
            self.assertIs(selected['ok'], True)
            preview_exec = {(row['backend_pool_id'], row['model_id'])
                            for row in preview['allocation']['exec_assignments'].values()}
            selected_exec = {(row['pool'], row['model']) for row in selected['exec_seats']}
            self.assertEqual(preview_exec, {('P', 'M2'), ('B', 'E2')})
            self.assertEqual(selected_exec, {('P', 'M2'), ('B', 'E2')})

    def test_r28_m02_and_m03_prefilter_catalog_parity_and_corrupt_matrix_preview_hold(self):
        base = [_model('A', 'M0', 'fa', 'tier_e1'), _model('B', 'E2', 'fb', 'tier_e2'),
                *_audit_models()]
        legacy = [
            {'pool': 'model', 'model_id': 'M0', 'origin_family': 'unknown',
             'capability_tier': 'tier_e1'},
            {'pool': 'model', 'model_id': 'M0', 'origin_family': 'fm0',
             'capability_tier': None},
        ]
        patch = {'role_model_bindings': {'EXEC-E1': 'model:M0'}}
        for extra in legacy:
            with self.subTest(model=extra), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                models = [*base, extra]
                _seed_models(root, models)
                preview = _preview(root, patch)['allocation_preview']
                selected = _select_u29(root, models, patch, ('EXEC-E1',),
                                       ('R1', 'R2', 'R3', 'S1', 'S2'))
                self.assertEqual((preview['hold_reason'], selected['hold']['code']),
                                 ('role_model_binding_ambiguous',) * 2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_models(root, base)
            patch = {'ranking_preference': 'capability_first'}
            self.assertIs(_preview_hold(root, patch)[0], True)
            matrix = resolve_project_matrix_path(root)
            matrix.parent.mkdir(parents=True, exist_ok=True)
            matrix.write_text('{corrupt', encoding='utf-8')
            expected = (False, None, 'project_capability_matrix_corrupt')
            self.assertEqual(_preview_hold(root, patch), expected)
            with mock.patch('synodx.dashboard_preview_candidates.load_exhausted_models',
                            side_effect=ProjectCapabilityMatrixCorruptError()):
                self.assertEqual(_preview_hold(root, patch), expected)

    def test_r28_m04_strict_simple_mode_projection_preserves_prior_alerts(self):
        self.assertEqual(build_simple_mode_projection({})['alerts_state'], 'ok')
        out = json.loads(_run_full(_M04))
        for name in ('stale', 'unknown', 'counts', 'unenforced'):
            self.assertEqual(out[name],
                {'empty': '0', 'unverified': True, 'quota': True}, name)
        self.assertEqual(out['zero'], {'empty': '1'})

    def test_r28_g01_and_g02_mixed_revocation_and_profile_only_audit_identity(self):
        head = '## Allowed Write Set\n- `tests/test_a.py`\n- `tests/test_b.py`\n\n'
        self.assertEqual(_extract_write_set(
            head + 'All files above are read-only.\nSee `tests/test_a.py` for context.'), set())
        self.assertEqual(_extract_write_set(
            head + 'Do not edit any files above or any other files.'), set())
        self.assertEqual(_extract_write_set(
            head + 'This section is read-only, and do not edit any other files.'), set())
        self.assertEqual(_extract_write_set(
            head + 'Do not edit `tests/test_a.py`.\nSee `tests/test_b.py` for context.'),
            {'tests/test_b.py'})
        self.assertEqual(_extract_write_set(
            '## Allowed Write Set\n1. `synodx/a.py`\n   - `tests/b.py` is a reference only, do not edit.'),
            {'synodx/a.py'})
        roles = ('REVIEW-ARCH-QUALITY', 'REVIEW-SPEC', 'REVIEW-3', 'SUP-1', 'SUP-2')
        families = ('stepfun-step', 'minimax', 'fam-3', 'fam-4', 'fam-5')
        seats = []
        for idx, (role, family) in enumerate(zip(roles, families)):
            profile = 'codebuddy-pool:step-5' if idx < 2 else f'pool-{idx}:model-{idx}'
            seats.append({'role': role, 'pool': profile.split(':')[0],
                          'profile_id': profile, 'family': family, 'tier': 'tier_s1'})
        receipt = {'seats': {'execution': [{'pool': 'codebuddy-pool',
            'profile_id': 'codebuddy-pool:step-5', 'family': 'stepfun-step'}]}}
        violations = []
        _check_audit_seats({'final_audit_seats': seats}, [receipt], set(), violations)
        self.assertTrue({'duplicate_audit_seat_profile', 'audit_seat_family_mismatch'}
                        <= {v['code'] for v in violations})
        for seat, code in (
            ({'role': 'R', 'pool': 'codebuddy-pool', 'model': 'step-5',
              'profile_id': 'doubao-pool:step-5', 'family': 'fam', 'tier': 'tier_s1'},
             'audit_seat_identity_inconsistent'),
            ({'role': 'R', 'pool': 'codebuddy-pool', 'profile_id': 'unparseable_no_colon',
              'family': 'fam', 'tier': 'tier_s1'}, 'audit_seat_identity_incomplete')):
            violations = []
            _check_audit_seats({'final_audit_seats': [seat]}, [], set(), violations)
            self.assertIn(code, {v['code'] for v in violations})


if __name__ == '__main__':
    unittest.main()