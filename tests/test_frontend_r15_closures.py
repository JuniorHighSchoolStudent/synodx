"""R15 全页交互反例"""
import json
import tempfile
import unittest
from pathlib import Path

from synodx.layered_config_manager import apply_config_patch
from tests.test_frontend_layout_fullpage import _run_full


_B01 = r"""
let release;
handle = (url, id) => url.includes("/config/preview") && id === "A"
  ? new Promise(r => { release = r; }) : null;
bootFullPage(); await wait(); await wait();
$("cfg-include-models").value = "m-A"; $("cfg-include-models").emit("input");
$("btn-model-policy-save").click(); await wait(); assert(release);
switchTo("B"); await wait(); await wait();
$("cfg-include-models").value = "m-B"; $("cfg-include-models").emit("input");
$("btn-model-policy-preview").click(); await wait(); await wait();
assert.equal($("btn-model-policy-apply").disabled, false);
assert.equal($("btn-model-policy-save").textContent, "保存并应用");
release(response({base_sha256:"a".repeat(64), target_scope:"project",
  next_effective:{project_id:"A"}, changed_fields:[]}));
await wait(); await wait(); await wait();
assert.equal(calls.filter(c => c.url.includes("/config/apply")).length, 0);
"""

_B02 = r"""
let current = INITIAL, first = true;
handle = (url, id, body) => {
  if (url.includes("/scheduler/routing")) return response({ok:true, projects,
    project_id:"A", project_sha256:"f".repeat(64), scheduler_routing:sr(current),
    executor_inspection:{available_pools:["pool-A"], executors:[]}});
  if (url.includes("/scheduler/dispatch") && first) {
    first = false; current = NEXT; return response({error:"timeout"}, 504);
  }
  return null;
};
bootFullPage(); await wait(); await wait();
$("voice-turn-mode").value = "work"; $("voice-turn-mode").emit("change");
$("voice-blurt-input").value = "task 1"; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await wait(); await wait();
bootFullPage(); await wait(); await wait();
assert.equal($("mob-route-route").value, INITIAL);
assert.equal($("btn-voice-submit-help").textContent,
  INITIAL === "approval_gated" ? "提交审批" : "🚀 提交任务");
$("voice-blurt-input").value = "task 2"; $("voice-blurt-input").emit("input");
assert.equal($("mob-route-route").value, NEXT);
assert.equal($("btn-voice-submit-help").textContent,
  NEXT === "approval_gated" ? "提交审批" : "🚀 提交任务");
$("btn-voice-submit-help").click(); await wait(); await wait();
const posts = calls.filter(c => c.url.includes("/scheduler/dispatch"));
assert.equal(posts.length, 2); assert.equal(posts[1].body.route, NEXT);
console.log(JSON.stringify(posts[1].body));
"""

_LEGACY_SETUP = r"""
const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch"))
  .map(c => c.body);
const sig = prompt => JSON.stringify(["A","","work","__follow_default__",prompt]);
handle = url => url.includes("/scheduler/routing") ? response({ok:true, projects,
  project_id:"A", project_sha256:"f".repeat(64), scheduler_routing:sr("approval_gated"),
  executor_inspection:{available_pools:["pool-A"], executors:[]}}) : null;
"""

_UNKNOWN = _LEGACY_SETUP + r"""
const v1 = KIND === "v1", key = v1 ? "k-v1" : "k-r12", prompt = "prior";
if (v1) store.set("coop_pending_tx_v1", JSON.stringify({A:{key,
  bodySig:sig(prompt), rev:REV_A, prompt, actor_id:"owner"}}));
else store.set("coop_pending_tx_v2", JSON.stringify({[sig(prompt)]:{
  project_id:"A", key, prompt, mode:"work", route:"", pool:"__follow_default__",
  rev:REV_A, unknown:true, bodySig:sig(prompt), actor_id:"owner"}}));
bootFullPage(); await wait(); await wait();
assert.equal($("btn-voice-submit-help").textContent, "提交审批");
$("btn-voice-submit-help").click(); await wait();
assert.equal(posts().length, 0);
assert.match($("mob-route-status").textContent, /历史未决事务缺少原有效路由/);
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.deepEqual(posts().map(p => [p.route,p.idempotency_key]), [["approval_gated",key]]);
assert.equal(posts().filter(p => p.route === "direct_turn").length, 0);
"""

_PIN = _LEGACY_SETUP + r"""
removeBlockKey = "coop_pending_tx_v1";
store.set("coop_pending_tx_v1", JSON.stringify({A:{key:"old1",
  bodySig:sig("old prompt"), rev:REV_A, prompt:"old prompt", actor_id:"owner"}}));
bootFullPage(); await wait(); await wait();
$("btn-voice-submit-help").click(); await wait();
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal(posts()[0].idempotency_key, "old1");
for (let i=0; i<70; i++) {
  $("voice-blurt-input").value = "p-" + i; $("voice-blurt-input").emit("input");
  $("btn-voice-submit-help").click(); await wait(); await wait();
  assert.equal(posts().length, i+2);
}
bootFullPage(); await wait(); await wait();
$("voice-blurt-input").value = "old prompt"; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.notEqual(posts().at(-1).idempotency_key, "old1");
assert.equal(posts().length, 72);
"""

_COLLISION = _LEGACY_SETUP + r"""
const prompt = "collision", bodySig = sig(prompt);
store.set("coop_pending_tx_v2", JSON.stringify({[bodySig]:{project_id:"A",
  key:"k-v2", prompt, mode:"work", route:"", pool:"__follow_default__",
  rev:REV_A, unknown:true, bodySig}}));
const raw = JSON.stringify({A:{key:"k-v1-diff", bodySig, rev:"c".repeat(40), prompt}});
store.set("coop_pending_tx_v1", raw);
bootFullPage(); await wait(); await wait();
$("voice-turn-mode").value="work"; $("voice-turn-mode").emit("change");
$("voice-blurt-input").value=prompt; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await wait();
assert.equal(posts().length, 0);
assert(document.querySelector(".mob-clear-corrupt-tx"));
assert.equal(store.get("coop_pending_tx_v1"), raw);
"""

_REVERT = r"""
let mode = "active", route = "direct_turn";
handle = (url, id, body) => {
  if (url.includes("/snapshot")) return response({project_id:"A", projects:["A","B"],
    config_view:{project_sha256:"1".repeat(64), effective_digest:"1".repeat(64),
      effective:{mode, watchdog_idle_timeout_sec:100, watchdog_wall_timeout_sec:900}},
    swimlane_topology:{lanes:[],nodes:[],edges:[]}, pools:[],
    simple_mode_view:{safety_alerts:[]}});
  if (url.includes("/scheduler/routing")) return response({ok:true, projects,
    project_id:"A", project_sha256:"1".repeat(64), scheduler_routing:sr(route),
    executor_inspection:{available_pools:["pool-A"], executors:[]}});
  return null;
};
bootFullPage(); await wait(); await wait();
const field = $(CARD === "runtime" ? "mode" : "sched-default-route");
field.value = CARD === "runtime" ? "observe" : "approval_gated"; field.emit("change");
field.value = CARD === "runtime" ? "active" : "direct_turn"; field.emit("change");
mode = "observe"; route = "approval_gated";
window.dispatchEvent(new window.CustomEvent("coop:remote-config-updated",
  {detail:{project_id:"A"}})); await wait(); await wait();
const edit = $(CARD === "runtime" ? "idle" : "sched-max-projects");
edit.value = CARD === "runtime" ? "151" : "4"; edit.emit("input");
$(CARD === "runtime" ? "preview" : "sched-routing-preview").click();
await wait(); await wait();
$(CARD === "runtime" ? "apply" : "sched-routing-apply").click();
await wait(); await wait();
const applies = calls.filter(c => c.url.includes("/config/apply"));
assert.equal(applies.length, 1); console.log(JSON.stringify(applies[0].body.patch));
"""

_LATE = r"""
let release;
handle = url => url.includes("/scheduler/dispatch") ? new Promise(r => { release=r; }) : null;
bootFullPage(); await wait(); await wait();
$("voice-blurt-input").value="task"; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await wait(); assert(release);
const post = calls.filter(c => c.url.includes("/scheduler/dispatch"))[0].body;
$("mob-route-route").value="approval_gated"; $("mob-route-route").emit("change");
release(response({ok:true, route:"direct_turn", turn:{turn_id:"t", project_id:"A",
  idempotency_key:post.idempotency_key, status:"queued"}}));
await wait(); await wait();
assert.equal(store.get("coop_pending_tx_v2"), "{}");
assert.equal($("voice-blurt-input").value, "task");
assert.equal($("mob-route-route").value, "approval_gated");
"""

_BOOL = _LEGACY_SETUP + r"""
const routing = handle;
handle = (url, id, body) => url.includes("/scheduler/dispatch")
  ? response({ok:true, route:"approval_gated", turn:{turn_id:"t", project_id:"A",
    idempotency_key:body.idempotency_key, status:"queued", approval_required:"false"}})
  : routing(url,id,body);
bootFullPage(); await wait(); await wait();
$("voice-turn-mode").value="work"; $("voice-turn-mode").emit("change");
$("voice-blurt-input").value="task"; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await wait(); await wait();
assert.equal($("voice-blurt-input").value, "task");
assert(Object.keys(JSON.parse(store.get("coop_pending_tx_v2") || "{}")).length);
"""

_SHA = r"""
let hash = HASH, badApply = APPLY;
handle = (url,id,body) => {
  if (url.includes("/config/preview")) return response({base_sha256:hash,
    target_scope:"project", next_effective:{project_id:"A"}, changed_fields:[]});
  if (url.includes("/config/apply")) return response({applied:true, target_scope:"project",
    previous_sha256:body.expected_sha256, applied_sha256:"z",
    effective_config:{effective:{project_id:"A"}}});
  return null;
};
bootFullPage(); await wait(); await wait();
$("cfg-include-models").value="draft-m"; $("cfg-include-models").emit("input");
$(badApply ? "btn-model-policy-save" : "btn-model-policy-preview").click();
await wait(); await wait();
if (badApply) assert.match($("cc-model-policy-output").textContent, /保存失败/);
else assert.equal($("btn-model-policy-apply").disabled, true);
assert.equal($("cfg-include-models").value, "draft-m");
"""


class FrontendR15ClosureTests(unittest.TestCase):
    def test_r15_b01_stale_save_on_project_a_never_applies_project_b_preview(self):
        _run_full(_B01)

    def test_r15_b02_prompt_edit_after_default_route_drift_syncs_button_and_plan(self):
        for initial, next_route in (("approval_gated", "direct_turn"),
                                    ("direct_turn", "approval_gated")):
            with self.subTest(initial=initial):
                script = _B02.replace("INITIAL", json.dumps(initial))
                script = script.replace("NEXT", json.dumps(next_route))
                post = json.loads(_run_full(script))
                self.assertEqual(post["route"] == "approval_gated",
                                 next_route == "approval_gated")

    def test_r15_m01_m02_unknown_route_under_approval_gated_and_v1_pinning_collision(self):
        for kind in ("v1", "v2"):
            with self.subTest(kind=kind):
                _run_full(_UNKNOWN.replace("KIND", json.dumps(kind)))
        for name, script in (("pinning", _PIN), ("collision", _COLLISION)):
            with self.subTest(case=name):
                _run_full(script)

    def test_r15_m03_runtime_and_scheduler_revert_edits_preserve_remote_updates(self):
        cases = (("runtime", {"watchdog_idle_timeout_sec": 151}),
                 ("scheduler", {"scheduler_routing": {"max_concurrent_projects": 4}}))
        for card, expected in cases:
            with self.subTest(card=card), tempfile.TemporaryDirectory() as tmp:
                patch = json.loads(_run_full(_REVERT.replace("CARD", json.dumps(card))))
                self.assertEqual(patch, expected)
                root = Path(tmp)
                paths = {"global_config_path": root / "g.json",
                         "project_config_path": root / "p.json"}
                seed = {"mode": "observe", "scheduler_routing":
                        {"default_route": "approval_gated"}}
                apply_config_patch(root / "A", seed, require_cas=False, **paths)
                result = apply_config_patch(root / "A", patch, require_cas=False, **paths)
                effective = result["effective_config"]["effective"]
                self.assertEqual(effective["mode"], "observe")
                self.assertEqual(effective["scheduler_routing"]["default_route"],
                                 "approval_gated")

    def test_r15_m04_m05_m06_late_response_route_draft_strict_bool_and_64hex_sha(self):
        for name, script in (("late", _LATE), ("bool", _BOOL)):
            with self.subTest(case=name):
                _run_full(script)
        for value in ("z", "A" * 64, "a" * 65, "a" * 64):
            with self.subTest(sha=value):
                script = _SHA.replace("HASH", json.dumps(value))
                script = script.replace("APPLY", "true" if len(value) == 64
                                        and value[0] == "a" else "false")
                _run_full(script)


if __name__ == "__main__":
    unittest.main()
