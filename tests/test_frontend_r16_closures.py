"""R16 full-page regression cases for pending turns and configuration notices."""
import json
import unittest

from tests.test_frontend_layout_fullpage import _replay_dispatch_ledger, _run_full


_RECONCILE = r"""
handle = url => url.includes("/scheduler/dispatch") ? response({error:"timeout"},504) : null;
const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
bootFullPage(); await wait(); await wait();
$("voice-turn-mode").value = "work"; $("voice-turn-mode").emit("change");
$("voice-blurt-input").value = "task"; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(posts().length, 1);
const firstPost = posts()[0];
const turn = {turn_id:"T-1", project_id:"A", idempotency_key:firstPost.idempotency_key,
  status:"queued", route:"direct_turn", mode:"work", prompt:"task", revision:REV_A,
  requested_pool:"__follow_default__"};
bootFullPage(); await wait(); await wait();
if (EDIT) {
  $("mob-route-route").value = "approval_gated"; $("mob-route-route").emit("change");
  for (const text of ["first", "second", "third", "task"]) {
    $("voice-blurt-input").value = text; $("voice-blurt-input").emit("input");
  }
}
window.__coopMobileRoutingHook.syncTurns([turn]); await wait();
if (!EDIT) assert.equal(store.get("coop_pending_tx_v2"), "{}");
else assert.equal(Object.values(JSON.parse(store.get("coop_pending_tx_v2")))[0].reconciled_reason, "draft_kept");
assert.equal($("voice-blurt-input").value, EDIT ? "task" : "");
for (let i = 0; i < 3; i++) {
  bootFullPage(); await wait(); await wait();
  assert.equal($("voice-blurt-input").value, EDIT ? "task" : "");
  if (EDIT) assert.equal($("mob-route-route").value, "approval_gated");
}
if (!EDIT) { $("btn-voice-submit-help").click(); await wait(); await wait(); }
assert.equal(posts().length, 1);
console.log(JSON.stringify(posts()));
"""

_UNKNOWN = r"""
const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
handle = url => url.includes("/scheduler/routing") ? response({ok:true, projects,
  project_id:"A", project_sha256:"f".repeat(64), scheduler_routing:sr("approval_gated"),
  executor_inspection:{available_pools:["pool-A"], executors:[]}}) : null;
const bodySig = JSON.stringify(["A","","work","__follow_default__","prior"]);
store.set("coop_pending_tx_v1", JSON.stringify({A:{key:"k-v1",bodySig,rev:REV_A,prompt:"prior",actor_id:"owner"}}));
bootFullPage(); await wait(); await wait();
$("mob-route-route").value = "direct_turn"; $("mob-route-route").emit("change");
$("mob-route-route").value = "approval_gated"; $("mob-route-route").emit("change");
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(posts().length, 0);
assert.match($("mob-route-status").textContent, /\u5386\u53f2\u672a\u51b3\u4e8b\u52a1\u7f3a\u5c11\u539f\u6709\u6548\u8def\u7531/);
bootFullPage(); await wait(); await wait();
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(posts().length, 0);
assert.match($("mob-route-status").textContent, /\u5386\u53f2\u672a\u51b3\u4e8b\u52a1\u7f3a\u5c11\u539f\u6709\u6548\u8def\u7531/);
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(posts().length, 1);
assert.equal(posts()[0].route, "approval_gated");
assert.equal(posts()[0].idempotency_key, "k-v1");
console.log(JSON.stringify(posts()));
"""

_MATRIX = r"""
handle = (url,id,body) => {
  if (url.includes("/config/preview")) return response({base_sha256:"a".repeat(64),
    target_scope:"project", next_effective:{project_id:"A"}, changed_fields:[]});
  if (url.includes("/config/apply")) return response({applied:true, target_scope:"project",
    previous_sha256:body.expected_sha256, applied_sha256:"b".repeat(64),
    effective_config:{effective:{project_id:"A"}},
    matrix_sync:{status:"failed", error:"matrix_corrupt"}});
  return null;
};
bootFullPage(); await wait(); await wait();
const specs = {
  model:["cfg-include-models", "draft-m", "input", "btn-model-policy-preview",
         "btn-model-policy-apply", "cc-model-policy-output"],
  runtime:["idle", "151", "input", "preview", "apply", "impact"],
  scheduler:["sched-max-projects", "5", "input", "sched-routing-preview",
             "sched-routing-apply", "sched-routing-status"]
};
const [field,value,event,preview,apply,status] = specs[CARD];
$(field).value = value; $(field).emit(event); $(preview).click(); await wait(); await wait();
assert.equal($(apply).disabled, false);
$(apply).click(); await wait(); await wait(); await wait(); await wait();
assert.equal(calls.filter(c => c.url.includes("/config/apply")).length, 1);
assert.match($(status).textContent, /\u5df2\u4fdd\u5b58\u5e76\u751f\u6548|\u5df2\u5e94\u7528/);
assert.match($(status).textContent, /\u80fd\u529b\u77e9\u9635\u540c\u6b65\u5931\u8d25/);
assert.match($(status).textContent, /matrix_corrupt/);
"""

_COLLISION = r"""
const records = {};
for (const [pool,key] of [["pool-A","k-old-1"],["pinned:pool-A","k-old-2"]]) {
  const bodySig = JSON.stringify(["A","direct_turn","work",pool,"same"]);
  records[bodySig] = {project_id:"A",key,bodySig,pool,prompt:"same",mode:"work",
    route:"direct_turn",rev:REV_A};
}
store.set("coop_pending_tx_v2", JSON.stringify(records));
bootFullPage(); await wait(); await wait();
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(calls.filter(c => c.url.includes("/scheduler/dispatch")).length, 0);
assert(document.querySelector(".mob-clear-corrupt-tx"));
const saved = JSON.parse(store.get("coop_pending_tx_v2"));
assert(Object.keys(saved).some(k => k.startsWith("v2_conflict:")));
assert.deepEqual(Object.values(saved).map(x => x.key).sort(), ["k-old-1","k-old-2"]);
bootFullPage(); await wait(); await wait();
assert(Object.keys(JSON.parse(store.get("coop_pending_tx_v2"))).some(k => k.startsWith("v2_conflict:")));
"""


_LEGACY_DRAFT = r"""
const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
const sig = JSON.stringify(["A","direct_turn","work","__follow_default__","task"]);
store.set("coop_pending_tx_v2", JSON.stringify({[sig]:{ver:3,project_id:"A",key:"k-5",
  bodySig:sig,prompt:"task",mode:"work",route:"",eff_route:"direct_turn",
  route_source:"default",pool:"__follow_default__",rev:REV_A,edit_seq:2,ts:1000,unknown:true,actor_id:"owner"}}));
store.set("coop_project_drafts_v2", JSON.stringify({A:{prompt:"task",mode:"work",route:"",
  pool:"__follow_default__",route_source:"default",ts:1005}}));
bootFullPage(); await wait(); await wait();
window.__coopMobileRoutingHook.syncTurns([{turn_id:"T-5",project_id:"A",idempotency_key:"k-5",
  status:"queued",route:"direct_turn",mode:"work",prompt:"task",revision:REV_A}]); await wait();
assert.equal($("voice-blurt-input").value, "");
assert.equal(store.get("coop_pending_tx_v2"), "{}");
bootFullPage(); await wait(); await wait(); $("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(posts().length, 0); console.log(JSON.stringify(posts()));
"""

_UNKNOWN_RECONCILE = r"""
const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
handle = url => url.includes("/scheduler/routing") ? response({ok:true,projects,project_id:"A",
  project_sha256:"f".repeat(64),scheduler_routing:sr("approval_gated"),
  executor_inspection:{available_pools:["pool-A"],executors:[]}}) : null;
const bodySig = JSON.stringify(["A","","work","__follow_default__","prior"]);
store.set("coop_pending_tx_v1", JSON.stringify({A:{key:"k-v1",bodySig,rev:REV_A,prompt:"prior",actor_id:"owner"}}));
bootFullPage(); await wait(); await wait();
$("mob-route-route").value = "direct_turn"; $("mob-route-route").emit("change");
$("mob-route-route").value = "approval_gated"; $("mob-route-route").emit("change");
$("btn-voice-submit-help").click(); await wait(); await wait(); assert.equal(posts().length, 0);
assert.match($("mob-route-status").textContent, /\u4f7f\u7528\u539f\u5e42\u7b49\u952e\u91cd\u8bd5/);
window.__coopMobileRoutingHook.syncTurns([{turn_id:"T-v1",project_id:"A",idempotency_key:"k-v1",
  status:"awaiting_approval",route:"approval_gated",approval_required:true,mode:"work",
  prompt:"prior",revision:REV_A}]); await wait();
assert.doesNotMatch($("mob-route-status").textContent, /\u4f7f\u7528\u539f\u5e42\u7b49\u952e\u91cd\u8bd5/);
assert.match($("mob-route-status").textContent, /\u5bf9\u8d26/);
$("btn-voice-submit-help").click(); await wait(); await wait(); assert.equal(posts().length, 0);
"""

_DRAFT_FAILURE = r"""
handle = url => url.includes("/scheduler/dispatch") ? response({error:"timeout"},504) : null;
const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
bootFullPage(); await wait(); await wait();
$("voice-turn-mode").value = "work"; $("voice-turn-mode").emit("change");
$("voice-blurt-input").value = "task"; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await wait(); await wait(); assert.equal(posts().length, 1);
const first = posts()[0];
bootFullPage(); await wait(); await wait();
const storage = window.sessionStorage, normalSet = storage.setItem;
storage.setItem = function(k,v) { if (k === "coop_project_drafts_v2") throw new Error("QuotaExceededError"); return normalSet.call(this,k,v); };
window.__coopMobileRoutingHook.syncTurns([{turn_id:"T-1",project_id:"A",idempotency_key:first.idempotency_key,
  status:"queued",route:"direct_turn",mode:"work",prompt:"task",revision:REV_A}]); await wait();
storage.setItem = normalSet;
bootFullPage(); await wait(); await wait(); $("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(posts().length, 1); console.log(JSON.stringify(posts()));
"""

_MATRIX_FLIP_SETUP = r"""
let curSha = "a".repeat(64), flips = 0, remoteUpdates = 0;
"""

_MATRIX_FLIP_HANDLER = r"""
  if (url.includes("/snapshot")) return response({project_id:"A",projects:["A","B"],
    config_view:{project_sha256:curSha,effective_digest:curSha,effective:{mode:"observe",
    watchdog_idle_timeout_sec:220,watchdog_wall_timeout_sec:900}},
    swimlane_topology:{lanes:[],nodes:[],edges:[]},pools:[],simple_mode_view:{safety_alerts:[]}});
  if (url.includes("/control-center/summary")) return response({project_id:"A",project_sha256:curSha,
    global_sha256:"3".repeat(64),discovery:{models:[],pools:[],probes:{}},
    effective_config:{include_models:["old-inc"],exclude_models:["exclude-old"],pool_gates:{P:true,Q:true},pool_usage_weights:{P:1,Q:1}}});
  if (url.includes("/scheduler/routing")) return response({ok:true,projects,project_id:"A",project_sha256:curSha,
    scheduler_routing:sr("direct_turn"),executor_inspection:{available_pools:["pool-A"],executors:[]}});
  if (url.includes("/discover/scan")) return response({ok:true,models:[],pools:[],probes:{},matrix_sync:{status:"synced",updated_at:123}});
"""

_MATRIX_FLIP = (_MATRIX_FLIP_SETUP + _MATRIX.replace(
    '  if (url.includes("/config/preview"))', _MATRIX_FLIP_HANDLER + '  if (url.includes("/config/preview"))'
).replace(
    '  if (url.includes("/config/apply")) return response(',
    '  if (url.includes("/config/apply")) { curSha = "b".repeat(64); flips++; return response('
).replace(
    'bootFullPage(); await wait(); await wait();\nconst specs =',
    'bootFullPage(); await wait(); await wait(); window.addEventListener("coop:remote-config-updated", () => remoteUpdates++);\nconst specs ='
).replace(
    '    matrix_sync:{status:"failed", error:"matrix_corrupt"}});',
    '    matrix_sync:{status:"failed", error:"matrix_corrupt"}}); }'
) + r"""
assert.equal(flips, 1); assert.equal(curSha, "b".repeat(64)); assert(remoteUpdates > 0);
$("btn-run-discovery-scan").click(); await wait(); await wait(); await wait(); await wait();
assert.equal(calls.filter(c => c.url.includes("/discover/scan")).length, 1);
assert.doesNotMatch($(status).textContent, /matrix_corrupt|\u80fd\u529b\u77e9\u9635\u540c\u6b65\u5931\u8d25/);
assert.match($(status).textContent, /\u80fd\u529b\u77e9\u9635.*(?:\u6062\u590d\u540c\u6b65|\u540c\u6b65\u6062\u590d)/);
""")


class FrontendR16ClosureTests(unittest.TestCase):
    def test_r17_b01_u15_legacy_draft_without_edit_seq_reconciles_and_clears_without_duplicate_turn(self):
        posts = json.loads(_run_full(_LEGACY_DRAFT))
        existing = {"project_id": "A", "idempotency_key": "k-5", "prompt": "task",
                    "mode": "work", "route": "", "requested_pool": "__follow_default__",
                    "expected_revision": "a" * 40}
        self.assertEqual(len(_replay_dispatch_ledger([existing] + posts)), 1)

    def test_r17_b02_unknown_route_async_reconcile_between_clicks_cancels_retry_and_blocks_new_key(self):
        _run_full(_UNKNOWN_RECONCILE)

    def test_r17_b03_draft_storage_failure_during_reconcile_latches_tx_and_prevents_reload_duplicate(self):
        posts = json.loads(_run_full(_DRAFT_FAILURE))
        self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r17_m02_matrix_sync_failure_survives_real_digest_flip_and_clears_on_discovery_scan(self):
        for card in ("model", "runtime", "scheduler"):
            with self.subTest(card=card):
                _run_full(_MATRIX_FLIP.replace("CARD", json.dumps(card)))

    def test_r16_b01_cross_reload_turn_reconciliation_clears_draft_and_prevents_duplicate_turn(self):
        for edit in (False, True):
            with self.subTest(edited=edit):
                posts = json.loads(_run_full(_RECONCILE.replace("EDIT", str(edit).lower())))
                self.assertEqual(len(_replay_dispatch_ledger(posts)), 1)

    def test_r16_b02_unknown_route_cannot_be_bypassed_by_route_toggle_and_resets_arm_on_reload(self):
        posts = json.loads(_run_full(_UNKNOWN))
        self.assertEqual(len(_replay_dispatch_ledger([posts[0], posts[0]])), 1)

    def test_r16_m02_all_three_config_cards_surface_matrix_sync_failure_without_hiding_save(self):
        for card in ("model", "runtime", "scheduler"):
            with self.subTest(card=card):
                _run_full(_MATRIX.replace("CARD", json.dumps(card)))

    def test_r16_m03_legacy_v2_pool_normalization_collision_blocks_and_preserves_records(self):
        _run_full(_COLLISION)


if __name__ == "__main__":
    unittest.main()
