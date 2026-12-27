"""R14 完整页面装配对抗回归：路由漂移/路由语义、旧事务升级与 V1 故障、配置撤销/跨卡锁/泳道漂移、乱序 STT。"""
import json
import pathlib
import tempfile
import unittest
from synodx.layered_config_manager import apply_config_patch, load_effective_config, preview_config_patch
from tests.test_frontend_layout_fullpage import _replay_dispatch_ledger, _run_full

_SYNC_POOL_JS = r"""
const D = __DATA__, sums = D.sums, prevA = D.prevA, prevB = D.prevB;
let sumIdx = 0, prevMode = "a";
handle = (url, id, body) => {
  if (url.includes("/control-center/summary")) { const s = sums[sumIdx]; return response({project_id:"A", project_sha256:s.sha, discovery:{models:[], pools:[{pool:"P", enabled:sumIdx!==2}]}, effective_config:s.eff}); }
  if (url.includes("/config/preview")) return response(prevMode === "a" ? prevA : prevB);
  if (url.includes("/config/apply")) return response({applied:true, target_scope:"project", previous_sha256:body.expected_sha256, applied_sha256:"e".repeat(64), effective_config:{effective:{project_id:"A"}}});
  return null;
};
bootFullPage(); await wait(); await wait();
const pWeight = () => document.querySelectorAll('#cc-pool-model-matrix input[data-pool-weight]').find(n => n.getAttribute("data-pool") === "P");
const gateP = () => document.querySelectorAll('#cc-pool-model-matrix input[data-pool-gate]').find(n => n.getAttribute("data-pool") === "P");
sumIdx = 1; pWeight().value = "3"; pWeight().emit("input"); $("btn-model-policy-save").click(); await wait(); await wait();
assert.equal(calls.filter(c => c.url.includes("/config/apply")).length, 1);
gateP().checked = false; gateP().emit("change"); gateP().checked = true; gateP().emit("change");
$("cfg-include-models").value = "keep-m"; $("cfg-include-models").emit("input");
sumIdx = 2; prevMode = "b"; window.dispatchEvent(new window.CustomEvent("coop:remote-config-updated", {detail:{project_id:"A"}})); await wait(); await wait();
$("btn-model-policy-save").click(); await wait(); await wait();
console.log(JSON.stringify(calls.filter(c => c.url.includes("/config/apply")).map(c => c.body.patch)));
""".strip("\n")

_SWIMLANE_DRIFT_JS = r"""
handle = (url) => url.includes("/config/preview") ? response({base_sha256:"1".repeat(64), target_scope:"project", next_effective:{project_id:"A"}, changed_fields:[{field:"swimlanes", old_value:[{id:"l1", label:"remote"}]}]}) : null;
bootFullPage(); await wait(); await wait();
$("swimlanes-json").value = '[{"id":"l1","label":"local"}]'; $("swimlanes-json").emit("input");
$("preview").click(); await wait(); await wait(); assert.equal($("apply").disabled, true);
""".strip("\n")

_CROSS_CARD_JS = r"""
let relRt, rtApplies = 0, appliedEvents = 0;
handle = (url, id, body) => {
  if (url.includes("/config/apply") && body?.patch?.watchdog_idle_timeout_sec === 151) { rtApplies++; return new Promise(r => { relRt = () => r(response({applied:true, target_scope:"project", previous_sha256:body.expected_sha256, applied_sha256:"f".repeat(64), effective_config:{effective:{project_id:"A"}}})); }); }
  return null;
};
bootFullPage(); await wait(); await wait();
window.addEventListener("coop:config-applied", () => appliedEvents++);
$("idle").value = "151"; $("idle").emit("input"); $("preview").click(); await wait(); await wait();
$("apply").click(); await wait(); assert.equal(rtApplies, 1);
$("cfg-include-models").value = "new-inc"; $("cfg-include-models").emit("input"); $("btn-model-policy-save").click(); await wait(); await wait();
assert.equal(calls.filter(c => c.url.includes("/config/apply") && c.body?.patch?.include_models?.includes("new-inc")).length, 1); assert.equal(appliedEvents, 1);
switchTo("B"); await wait(); await wait(); switchTo("A"); await wait(); await wait();
assert.equal($("preview").disabled, true); $("apply").click(); await wait();
assert.equal(calls.filter(c => c.url.includes("/config/apply") && c.body?.patch?.watchdog_idle_timeout_sec === 151).length, 1);
relRt(); await wait(); await wait(); await wait(); assert.equal($("preview").disabled, false);
""".strip("\n")

_STRICT_JS = r"""
let sumMode = "empty", prevMode = "ok", appMode = "ok";
handle = (url, id, body) => {
  if (url.includes("/control-center/summary") && sumMode === "empty") return response({project_id:"A", project_sha256:"1".repeat(64), discovery:{models:[], pools:[]}, effective_config:{}});
  if (url.includes("/config/preview")) return response(prevMode === "badHash" ? {base_sha256:"?"} : prevMode === "badScope" ? {base_sha256:"1".repeat(64), target_scope:"global", next_effective:{project_id:"A"}, changed_fields:[]} : prevMode === "badProj" ? {base_sha256:"1".repeat(64), target_scope:"project", next_effective:{project_id:"B"}, changed_fields:[]} : {base_sha256:"1".repeat(64), target_scope:"project", next_effective:{project_id:"A"}, changed_fields:[]});
  if (url.includes("/config/apply")) return response(appMode === "noSha" ? {applied:true} : appMode === "badScope" ? {applied:true, applied_sha256:"1".repeat(64), target_scope:"global"} : {applied:true, target_scope:"project", previous_sha256:body.expected_sha256, applied_sha256:"2".repeat(64), effective_config:{effective:{project_id:"A"}}});
  return null;
};
bootFullPage(); await wait(); await wait(); assert.equal($("btn-model-policy-save").disabled, true);
sumMode = "ok"; window.dispatchEvent(new window.CustomEvent("coop:remote-config-updated", {detail:{project_id:"A"}})); await wait(); await wait();
assert.equal($("btn-model-policy-save").disabled, false);
$("cfg-include-models").value = "draft-m"; $("cfg-include-models").emit("input");
for (const m of ["badHash", "badScope", "badProj"]) {
  prevMode = m; $("btn-model-policy-save").click(); await wait(); await wait();
  assert.equal($("cfg-include-models").value, "draft-m"); assert.equal($("btn-model-policy-apply").disabled, true); assert.doesNotMatch($("cc-model-policy-output").textContent, /已保存并生效/);
}
for (const m of ["noSha", "badScope"]) {
  prevMode = "ok"; appMode = m; $("btn-model-policy-save").click(); await wait(); await wait();
  assert.equal($("cfg-include-models").value, "draft-m"); assert.match($("cc-model-policy-output").textContent, /保存失败/); assert.doesNotMatch($("cc-model-policy-output").textContent, /已保存并生效/);
}
""".strip("\n")


def _assert_replayed_routes(test, routes):
    for route, posts in routes.items():
        test.assertEqual([post["route"] for post in posts], [route, route])
        test.assertEqual(posts[0]["idempotency_key"], posts[1]["idempotency_key"])
        test.assertEqual(len(_replay_dispatch_ledger(posts)), 1)


class FrontendR14ClosureTests(unittest.TestCase):
    def test_r14_default_route_drift_both_directions_and_route_semantics(self):
        out = json.loads(_run_full(r"""
        const dirs = {};
        const reset = () => { store.clear(); calls.length=0; streams.length=0; timers.length=0; timeouts.length=0; };
        async function runDir(initial, next) {
          reset(); let cur = initial, first = true;
          handle = (url, id, body) => {
            if (url.includes("/scheduler/routing")) return response({ok:true, projects, project_id:"A", project_sha256:"f".repeat(64), scheduler_routing:sr(cur), executor_inspection:{available_pools:["pool-A"], executors:[]}});
            if (url.includes("/scheduler/dispatch")) { if (first) { first = false; cur = next; return response({error:"gw_timeout"}, 504); } return response({ok:true, turn:{turn_id:"T-"+cur, project_id:"A", idempotency_key:body.idempotency_key, status:"queued"}}); }
            return null;
          };
          bootFullPage(); await wait(); await wait();
          assert.equal($("mob-route-route").value, initial);
          assert.equal($("btn-voice-submit-help").textContent, initial === "approval_gated" ? "提交审批" : "发送问题");
          $("voice-turn-mode").value="work"; $("voice-turn-mode").emit("change"); $("voice-blurt-input").value="do A"; $("voice-blurt-input").emit("input");
          $("btn-voice-submit-help").click(); await wait(); await wait();
          const firstPost = calls.filter(c => c.url.includes("/scheduler/dispatch"))[0].body; assert.equal(firstPost.route, initial); assert.equal(cur, next);
          bootFullPage(); await wait(); await wait(); $("btn-voice-submit-help").click(); await wait(); await wait();
          const posts = calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body); assert.equal(posts.length,2);
          assert.equal(posts[1].idempotency_key, posts[0].idempotency_key); assert.equal(posts[1].route, initial); dirs[initial] = posts;
        }
        await runDir("approval_gated","direct_turn"); await runDir("direct_turn","approval_gated");
        console.log(JSON.stringify(dirs));
        """))
        _assert_replayed_routes(self, out)

    def test_r14_route_response_semantics(self):
        _run_full(r"""
        let respMode="top";
        handle=(url, id, body)=>{
          if (url.includes("/scheduler/routing")) return response({ok:true, projects, project_id:"A", project_sha256:"e".repeat(64), scheduler_routing:sr("approval_gated"), executor_inspection:{available_pools:["pool-A"], executors:[]}});
          if (url.includes("/scheduler/dispatch")) return respMode==="top" ? response({ok:true, route:"direct_turn", turn:{project_id:"A",turn_id:"T-top",idempotency_key:body.idempotency_key,status:"queued",approval_required:false}}) : response({ok:true, route:"approval_gated", turn:{project_id:"A",turn_id:"T-appr",idempotency_key:body.idempotency_key,status:"queued",approval_required:false}});
          return null;
        };
        bootFullPage(); await wait(); await wait();
        $("voice-turn-mode").value="work"; $("voice-turn-mode").emit("change"); $("voice-blurt-input").value="gate task"; $("voice-blurt-input").emit("input");
        const preserved = () => { const tx=Object.values(JSON.parse(store.get("coop_pending_tx_v2")||"{}"))[0]; assert.equal($("voice-blurt-input").value,"gate task"); assert(tx && tx.key && tx.eff_route==="approval_gated"); assert(!/已对账确认|已排队/.test($("mob-route-status").textContent)); return tx.key; };
        $("btn-voice-submit-help").click(); await wait(); await wait(); const gateKey=preserved();
        respMode="turn"; $("btn-voice-submit-help").click(); await wait(); await wait(); assert.equal(preserved(), gateKey);
        window.__coopMobileRoutingHook.syncTurns([{turn_id:"T-sync", project_id:"A", idempotency_key:gateKey, status:"queued", approval_required:false, prompt:"gate task", mode:"work", route:"approval_gated", revision:REV_A, requested_pool:"__follow_default__"}]); await wait();
        assert.equal(preserved(), gateKey);
        """)

    def test_r14_legacy_v2_upgrade_and_project_isolation(self):
        _run_full(r"""
        store.set("coop_pending_tx_v2", JSON.stringify({[JSON.stringify(["A","","ask","__follow_default__","prior"])]:{project_id:"A",key:"k-r12",prompt:"prior",mode:"ask",route:"",pool:"__follow_default__",rev:REV_A,unknown:true,actor_id:"owner",bodySig:JSON.stringify(["A","","ask","__follow_default__","prior"])}}));
        bootFullPage(); await wait(); await wait();
        assert.equal($("voice-blurt-input").value,"prior");
        $("btn-voice-submit-help").click(); await wait();
        const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
        assert.equal(posts().length,0); assert.match($("mob-route-status").textContent,/历史未决事务缺少原有效路由.*direct_turn/);
        $("btn-voice-submit-help").click(); await wait(); assert.deepEqual(posts().map(b => [b.idempotency_key,b.route]),[["k-r12","direct_turn"]]);
        store.set("coop_pending_tx_v2", JSON.stringify({[JSON.stringify(["A","broken"])]:{project_id:"A",key:"broken",bogus:true}}));
        calls.length=0; bootFullPage(); await wait(); await wait();
        $("voice-blurt-input").value="task A"; $("voice-blurt-input").emit("input"); $("btn-voice-submit-help").click(); await wait();
        assert.equal(posts().length,0); assert.match($("mob-route-status").textContent,/损坏事务/); assert(document.querySelector(".mob-clear-corrupt-tx"));
        switchTo("B"); await wait(); await wait(); await wait();
        $("voice-blurt-input").value="task B"; $("voice-blurt-input").emit("input"); $("btn-voice-submit-help").click(); await wait();
        assert.deepEqual([posts().length,posts()[0].project_id],[1,"B"]);
        switchTo("A"); await wait(); await wait(); await wait();
        $("voice-blurt-input").value="task A2"; $("voice-blurt-input").emit("input"); $("btn-voice-submit-help").click(); await wait();
        assert.equal(posts().length,1);
        const clear=document.querySelector(".mob-clear-corrupt-tx"); assert(clear); clear.emit("click"); await wait();
        assert.equal($("mob-route-status").textContent,"已清除该项目损坏事务，请重新提交");
        $("btn-voice-submit-help").click(); await wait();
        assert.deepEqual([posts().length,posts().at(-1).project_id],[2,"A"]);
        """)

    def test_r14_v1_migration_faults_and_confirmation(self):
        _run_full(r"""
        const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
        const rawV1=JSON.stringify({A:{key:"v1bad",bodySig:JSON.stringify(["A","","ask","__follow_default__","bad task"]),rev:"bad",prompt:"bad task"}});
        store.set("coop_pending_tx_v1",rawV1); bootFullPage(); await wait(); await wait();
        $("voice-blurt-input").value="bad task"; $("voice-blurt-input").emit("input"); $("btn-voice-submit-help").click(); await wait();
        assert.equal(posts().length,0); assert.equal(store.get("coop_pending_tx_v1"),rawV1);
        store.clear(); calls.length=0; removeBlockKey="coop_pending_tx_v1";
        const rawOk=JSON.stringify({A:{key:"v1ok",bodySig:JSON.stringify(["A","","ask","__follow_default__","v1 task"]),rev:REV_A,prompt:"v1 task",actor_id:"owner"}});
        store.set("coop_pending_tx_v1",rawOk); bootFullPage(); await wait(); await wait();
        $("btn-voice-submit-help").click(); await wait(); await wait();
        assert.equal(posts().length,0); assert.match($("mob-route-status").textContent,/历史未决事务缺少原有效路由.*direct_turn/);
        $("btn-voice-submit-help").click(); await wait(); assert.deepEqual(posts().map(b => [b.idempotency_key,b.route]),[["v1ok","direct_turn"]]);
        bootFullPage(); await wait(); await wait();
        $("voice-blurt-input").value="v1 task"; $("voice-blurt-input").emit("input"); $("btn-voice-submit-help").click(); await wait();
        const keys=posts().map(b => b.idempotency_key); assert.equal(keys.length,2); assert.notEqual(keys[1],"v1ok"); assert(keys[1]);
        """)

    def test_r14_consecutive_recordings_out_of_order_stt(self):
        _run_full(r"""
        const tracks=[], stt=[];
        extraWin={isSecureContext:true, Blob:class{constructor(p){this.p=p;}}, FileReader:class{readAsDataURL(){Promise.resolve().then(()=>this.onload?.());} get result(){return "data:audio/webm;base64,AAA";}}, navigator:{mediaDevices:{getUserMedia:async()=>{const tr={stopped:false,stop(){this.stopped=true;}}; tracks.push(tr); return {getTracks:()=>[tr]};}}}, MediaRecorder:class{constructor(s){this.stream=s;this.state="inactive";this.mimeType="audio/webm";} start(){this.state="recording";} stop(){this.state="inactive"; this.ondataavailable?.({data:{size:3}}); this.onstop?.();}}};
        handle=(url)=>url.includes("/voice/transcribe") ? new Promise(r => stt.push(r)) : null;
        bootFullPage(); await wait(); await wait();
        $("btn-voice-record").click(); await wait(); await wait();
        $("btn-voice-record").click(); await wait(); await wait(); assert.equal(stt.length,1);
        $("btn-voice-record").click(); await wait(); await wait();
        $("btn-voice-record").click(); await wait(); await wait(); assert.equal(stt.length,2);
        stt[0](response({raw_transcript:"first"})); await wait(); await wait();
        assert.equal($("voice-blurt-input").value,"");
        stt[1](response({raw_transcript:"second"})); await wait(); await wait();
        assert.equal($("voice-blurt-input").value,"second");
        assert.deepEqual(tracks.map(t => t.stopped),[true,true]);
        """)

    def test_r14_revert_edit_discovered_pool_and_swimlane_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, g_path, p_path = pathlib.Path(tmp) / "A", pathlib.Path(tmp) / "g.json", pathlib.Path(tmp) / "p.json"
            a_g, a_p = pathlib.Path(tmp) / "ag.json", pathlib.Path(tmp) / "ap.json"
            seed = {"mode": "observe", "watchdog_idle_timeout_sec": 100, "watchdog_wall_timeout_sec": 900, "include_models": ["old-inc"]}
            apply_config_patch(root, seed, require_cas=False, global_config_path=g_path, project_config_path=p_path)
            prev_a = preview_config_patch(root, {"pool_usage_weights": {"P": 3}}, global_config_path=g_path, project_config_path=p_path)
            v0 = load_effective_config(root, global_config_path=g_path, project_config_path=p_path)
            apply_config_patch(root, seed, require_cas=False, global_config_path=a_g, project_config_path=a_p)
            apply_config_patch(root, {"pool_usage_weights": {"P": 3}}, require_cas=False, global_config_path=a_g, project_config_path=a_p)
            v1 = load_effective_config(root, global_config_path=a_g, project_config_path=a_p)
            apply_config_patch(root, {"pool_gates": {"P": False}}, require_cas=False, global_config_path=a_g, project_config_path=a_p)
            prev_b = preview_config_patch(root, {"include_models": ["keep-m"]}, global_config_path=a_g, project_config_path=a_p)
            v2 = load_effective_config(root, global_config_path=a_g, project_config_path=a_p)
            data = {"sums": [{"sha": v["project_sha256"], "eff": v["effective"]} for v in (v0, v1, v2)], "prevA": prev_a, "prevB": prev_b}
            patches = json.loads(_run_full(_SYNC_POOL_JS.replace("__DATA__", json.dumps(data))))
            self.assertEqual(patches, [{"pool_usage_weights": {"P": 3}}, {"include_models": ["keep-m"]}])
            for patch in (patches[0], {"pool_gates": {"P": False}}, patches[1]):
                prev = preview_config_patch(root, patch, global_config_path=g_path, project_config_path=p_path)
                apply_config_patch(root, patch, expected_sha256=prev["base_sha256"], global_config_path=g_path, project_config_path=p_path)
            eff = load_effective_config(root, global_config_path=g_path, project_config_path=p_path)["effective"]
            self.assertIs(eff["pool_gates"]["P"]["enabled"], False)
            self.assertEqual(eff["include_models"], ["keep-m"])
        _run_full(_SWIMLANE_DRIFT_JS)

    def test_r14_cross_card_apply_ownership_and_strict_contract_checks(self):
        _run_full(_CROSS_CARD_JS)
        _run_full(_STRICT_JS)


if __name__ == "__main__":
    unittest.main()
