"""Wave 3–R11 组件与跨周期交互回归：多项目切换、旧草稿迁移、连续异常保键、跨周期语音与聚合容错。"""
import json, re, subprocess, unittest
from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js, get_mobile_pwa_css
from synodx.dashboard_mobile_routing_ui import get_mobile_routing_client_js
from synodx.dashboard_scheduler_routing_ui import get_scheduler_routing_client_js
from synodx.dashboard_simple_mode import build_simple_mode_projection
from synodx.dashboard_simple_mode_ui import get_simple_mode_client_js
from synodx.dashboard_swimlane_client import get_dashboard_client_js
from synodx.dashboard_swimlane_styles import get_dashboard_css
from synodx.dashboard_ui_assets import _SHELL_JS, _SUBPATH_PREFIX_JS, get_mobile_ergonomics_client_js, render_dashboard_html
from synodx.mobile_task_turn_approval import compute_request_payload_digest, create_idempotent_turn, deterministic_turn_id
_BROWSER = r"""
const vm = require("node:vm"), assert = require("node:assert/strict"), wait = () => new Promise(r => setImmediate(r));
const calls = [], streams = [], nodes = {}, store = new Map(), approvals = [], timers = [], timeouts = [];
const UNMOUNTED = new Set(["mob-route-project","mob-route-badge","mob-route-retry","mob-route-advanced","mob-route-adv-summary","mob-route-route","mob-route-pool","mob-route-submit","mob-route-status","mob-route-recovery","mob-route-recover"]);
let scrollCalls = 0, timerId = 0, handle = () => null;
function mountHtml(html) {
  for (const m of String(html || "").matchAll(/<(\w+)([^>]*?)\bid="([^"]+)"([^>]*)>/g)) {
    UNMOUNTED.delete(m[3]); const el = $(m[3]), attrs = m[2] + " " + m[4], dt = attrs.match(/data-turn="([^"]+)"/);
    el.hidden = /\bhidden\b/.test(attrs); if (dt) el.dataset.turn = dt[1];
  }
  for (const m of String(html || "").matchAll(/<select[^>]*?\bid="([^"]+)"[^>]*>([\s\S]*?)<\/select>/g)) {
    const sel = $(m[1]); sel.options = [...m[2].matchAll(/<option[^>]*?value="([^"]*)"[^>]*>([\s\S]*?)<\/option>/g)].map(o => Object.assign(element(null), {value:o[1], textContent:o[2]}));
    if (sel.options.length && !sel.value) sel.value = sel.options[0].value;
  }
}
function element(id) {
  const listeners = {}, classes = new Set(); let rawHtml = "";
  return {id, dataset:{}, textContent:"", value:"", options:[], children:[], rows:[], style:{},
    get innerHTML() { return rawHtml; }, set innerHTML(v) { rawHtml = String(v ?? ""); if (rawHtml.includes('id="')) mountHtml(rawHtml); },
    classList:{contains:c=>classes.has(c), add:c=>classes.add(c), remove:c=>classes.delete(c), toggle(c, y) { const on = y === undefined ? !classes.has(c) : !!y; on ? classes.add(c) : classes.delete(c); return on; }},
    getAttribute(k) { return k==="data-turn" ? this.dataset.turn : this[k]; }, setAttribute(k,v) { this[k]=v; }, removeAttribute(k) { delete this[k]; }, hasAttribute(k) { return k in this; },
    closest:()=>$("mobile-col-main"), querySelector:()=>null, querySelectorAll(s) { return s===".mob-route-recover" && nodes["mob-route-recover"] && !UNMOUNTED.has("mob-route-recover") ? [nodes["mob-route-recover"]] : []; }, scrollIntoView() { scrollCalls++; }, focus() {},
    replaceChildren(...items) { this.options=items; this.children=items; this.value=""; },
    appendChild(item) { this.options.push(item); this.children.push(item); if (item.selected || !this.value) this.value=item.value; },
    addEventListener(t, fn) { (listeners[t] ??= []).push(fn); }, dispatchEvent(e) { for (const fn of listeners[e.type] || []) fn(e); return true; }, emit(type, target=this) { this.dispatchEvent({type,target}); }};
}
const $ = id => nodes[id] ??= element(id), getById = id => UNMOUNTED.has(id) ? null : $(id), tabs = ["swimlane","simple","mobile","config"].map(n => Object.assign(element(n), {dataset:{tab:"view-"+n}}));
const document = Object.assign(element("document"), {
  readyState:"complete", body:element("body"), documentElement:element("html"), getElementById:getById, createElement:element, createElementNS:(_,t)=>element(t),
  querySelector:s=>s.startsWith("meta") ? null : s==='[data-tab="view-mobile"]' ? tabs[2] : s===".tab-btn.active" ? (tabs.find(t=>t.classList.contains("active")) || tabs[0]) : s===".tab-pane:not(.hidden)" ? tabs.map(t=>$(t.dataset.tab)).find(p=>!p.classList.contains("hidden")) : getById(s.replace(/^#/,"")),
  querySelectorAll:s=>s==="[data-tab]" ? tabs : s==="[data-approve-action]" ? approvals : []});
const storage = {getItem:k=>store.get(k)??null, setItem:(k,v)=>store.set(k,v), removeItem:k=>store.delete(k)}, history = {replaced:"", replaceState(_s,_t,u) { this.replaced=u; }};
class CustomEvent { constructor(type, options) { this.type=type; this.detail=options?.detail; } }
function EventSource(url) { const s=element(url); s.close=()=>{ s.closed=true; }; streams.push(s); return s; }
const window = Object.assign(element("window"), {document, CustomEvent, EventSource, URLSearchParams, history, AbortController, TextDecoder, Event, Option:function(t,v){return Object.assign(element(null),{textContent:t,value:v});}, navigator:{}, localStorage:storage, sessionStorage:storage, crypto:{randomUUID:()=>"k-"+(++timerId)},
  matchMedia:()=>({matches:false,addEventListener(){}}), location:{search:"",pathname:"/",hash:""}, innerWidth:1200,
  setTimeout(fn,ms) { const item={id:++timerId,fn,ms,active:true}; timeouts.push(item); return item.id; }, clearTimeout(id) { const item=timeouts.find(t=>t.id===id); if (item) item.active=false; },
  setInterval(fn,ms) { const item={id:++timerId,fn,ms,active:true}; timers.push(item); return item.id; }, clearInterval(id) { const item=timers.find(t=>t.id===id); if (item) item.active=false; }});
window.window = window;
const select = $("project-switcher"); select.value="A"; select.options=[{value:"A"},{value:"B"}];
const switchTo = project_id => { select.value=project_id; window.dispatchEvent(new CustomEvent("coop:project-changed",{detail:{project_id}})); };
const sr = (default_route="direct_turn", default_preferred_pool=null) => ({default_route, default_preferred_pool, allow_auto_failover:true, max_concurrent_projects:2});
const response = (data,status=200) => ({ok:status===200,status,json:async()=>data}), projects = ["A","B"].map(project_id=>({project_id,revision_status:"ok",live_revision:(project_id==="A"?"a":"b").repeat(40)}));
window.fetch = async (url, init={}) => {
  const body = init.body && JSON.parse(init.body), id = new URL(url,"http://test").searchParams.get("project");
  calls.push({url,method:init.method,body,id,signal:init.signal}); const result = handle(url,id,body); if (result) return result;
  const pid = id || select.value || "A";
  if (url.includes("/scheduler/routing")) return response({projects,project_id:pid,project_sha256:"a".repeat(64),scheduler_routing:sr("direct_turn"),executor_inspection:{available_pools:["pool-"+pid]}});
  if (url.includes("/config/preview")) return response({base_sha256:"c".repeat(64)});
  if (url.includes("/config/apply")) return response({ok:true,applied:true,applied_sha256:"d".repeat(64)});
  if (url.includes("/scheduler/dispatch")) return response({ok:true,turn:{turn_id:"dispatched",status:"queued",project_id:body?.project_id,idempotency_key:body?.idempotency_key}});
  if (url.includes("/scheduler/approve")) return response({ok:true,turn:{turn_id:body.turn_id,project_id:body.project_id,approval_digest:body.approval_digest,approval_action:body.action,status:body.action==="deny"?"cancelled":"queued"}});
  return response({project_id:pid});
};
const run = () => vm.runInNewContext(script, window);
"""

def _run(script, scenario):
    source = "const script = " + json.dumps(script) + ";\n" + _BROWSER + "\n(async()=>{\n" + scenario + "\n})().catch(e=>{console.error(e);process.exitCode=1;});"
    result = subprocess.run(["node", "-"], input=source, text=True, encoding="utf-8", capture_output=True, timeout=20)
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)

def _luminance(color):
    linear = lambda v: (v / 255) / 12.92 if (v / 255) <= 0.04045 else (((v / 255) + 0.055) / 1.055) ** 2.4
    red, green, blue = map(linear, bytes.fromhex(color))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue

class FrontendLayoutTests(unittest.TestCase):
    def test_native_tab_labels_and_contrast(self):
        html, css = render_dashboard_html(None), get_dashboard_css()
        self.assertIn('<html lang="zh-CN">', html)
        tabs = re.findall(r'<button[^>]*role="tab"[^>]*data-tab="([^"]+)"[^>]*>([^<]+)</button>', html)
        self.assertEqual(tabs, [("view-swimlane", "流程与方案"), ("view-simple", "工作台"), ("view-mobile", "任务与会话"), ("view-config", "设置与互联")])
        self.assertNotRegex(get_mobile_pwa_css(), r"\.tabs\s+\.tab-btn[^{]*\{[^}]*font-size:\s*0\b")
        self.assertLess(html.index('id="voice-blurt-input"'), html.index('id="btn-voice-speech"'))
        for s in ('<details class="mobile-fold hero-fold">', ".submit-feedback:empty { display: none; }", '<details id="mob-voice-advanced" class="mob-advanced-drawer">', '<details id="mob-route-advanced" class="mob-advanced-drawer">'):
            self.assertIn(s, html)
        for selector in (":root", 'body.dark'):
            colors = dict(re.findall(r"--([\w-]+):\s*#([a-fA-F0-9]{6});", re.search(re.escape(selector) + r"\s*\{([^}]+)\}", css)[1]))
            for bg, fg in (("warning-bg", "warning-text"), ("primary-bg", "on-primary"), ("danger-bg", "danger-text"), ("success-bg", "success-text")):
                low, high = sorted((_luminance(colors[bg]), _luminance(colors[fg])))
                self.assertGreaterEqual((high + 0.05) / (low + 0.05), 4.5)

    def test_scheduler_routing_preview_invalidated_before_new_get_returns(self):
        _run(get_scheduler_routing_client_js(), """
        run(); await wait(); const apply=$("sched-routing-apply"), prev=$("sched-routing-preview"), route=$("sched-default-route");
        prev.emit("click"); await wait(); assert.equal(apply.disabled,true);
        route.value="approval_gated"; route.emit("change"); prev.emit("click"); await wait(); assert.equal(apply.disabled,false); assert.equal(calls.at(-1).body.project_id,"A");
        handle=url=>url.includes("/scheduler/routing") && response({scheduler_routing:{default_route:"direct_turn"}});
        switchTo("B"); await wait(); assert.deepEqual([apply.disabled,route.disabled,prev.disabled],[true,true,true]);
        prev.emit("click"); apply.emit("click"); await wait();
        assert(!calls.some(c=>c.url.includes("/config/apply") || (c.url.includes("/config/preview") && c.body.project_id==="B")));
        handle=()=>null; $("sched-routing-refresh").emit("click"); await wait(); assert.deepEqual([route.disabled,prev.disabled],[false,false]);
        route.value="approval_gated"; route.emit("change"); prev.emit("click"); await wait(); assert.equal(apply.disabled,false);
        window.dispatchEvent(new CustomEvent("coop:config-applied")); await wait(); assert.deepEqual([route.value,apply.disabled],["approval_gated",true]);
        """)

    def test_control_center_draft_survives_scan_and_rejects_stale_project(self):
        _run(get_control_center_client_js(), """
        const field=$("cfg-include-models"), apply=$("btn-model-policy-apply"), source=$("cc-quorum-source");
        const preview=()=>$("btn-model-policy-preview").emit("click"), change=id=>{ select.value=id; select.emit("change"); };
        let modelA="M1", latePreview, lateSummary; const summary=id=>response({project_id:id,project_sha256:"b".repeat(64),effective_config:{include_models:[id==="A"?modelA:id]},provenance:{quorum_min_reviewers:id}});
        handle=(url,id)=>url.includes("/summary") && summary(id);
        run(); await wait(); assert.equal(field.value,"M1");
        modelA="M2"; window.dispatchEvent(new CustomEvent("coop:remote-config-updated")); await wait();
        assert.equal(field.value,"M2"); $("btn-model-policy-save").emit("click"); await wait(); assert(!calls.some(c=>c.url.includes("/config/apply")));
        field.value="M3"; $("control-center-studio").emit("input",field); modelA="M3"; $("btn-model-policy-save").emit("click"); await wait();
        assert.deepEqual(calls.find(c=>c.url.includes("/config/apply")).body.patch.include_models,["M3"]);
        field.value="draft"; $("control-center-studio").emit("input",field);
        $("btn-run-discovery-scan").emit("click"); await wait();
        assert.match($("cc-scan-status").textContent,/已保留草稿/); assert.deepEqual([field.value,apply.disabled],["draft",true]);
        preview(); await wait(); assert.equal(apply.disabled,false); assert.match(source.textContent,/评审席=A/);
        change("B"); assert.equal(apply.disabled,true); await wait(); change("A"); await wait();
        handle=(url,id)=>id==="B" ? summary(id) : new Promise(r=>{ if(url.includes("/preview")) latePreview=r; else lateSummary=r; });
        field.value="draft2"; $("control-center-studio").emit("input",field); preview(); change("B"); await wait(); latePreview(response({base_sha256:"1".repeat(64)})); await wait(); assert.equal(apply.disabled,true);
        change("A"); change("B"); await wait(); lateSummary(summary("A")); await wait(); assert.deepEqual([field.value,apply.disabled,source.textContent],["B",true,"来源层：评审席=B · 监督席=default"]);
        """)

    def test_drafts_follow_selectors_and_preserve_idempotency_across_409_conflict(self):
        _run(get_mobile_routing_client_js() + "\n" + get_mobile_ergonomics_client_js(), """
        store.set("coop_project_drafts_v1",JSON.stringify({A:{prompt:"legacy",mode:"work",route:"direct_turn",pool:"__follow_default__",touched:true}}));
        let bootRoute="approval_gated", txMode="ok";
        handle=(url,id)=>{
          if (url.includes("/scheduler/routing") && id==="A") return response({projects,project_id:"A",scheduler_routing:sr(bootRoute),executor_inspection:{available_pools:["pool-A"]}});
          if (url.includes("/scheduler/dispatch") && txMode!=="ok") return txMode==="504" ? response({error:"upstream_timeout"},504) : txMode==="badId" ? response({ok:true,turn:{project_id:"B",turn_id:"t-B",idempotency_key:"other",status:"queued"}}) : response({error:txMode},409);
        };
        run(); assert.equal(document.getElementById("mob-route-pool"),null); await wait();
        const input=$("voice-blurt-input"), mode=$("voice-turn-mode"), primary=$("btn-voice-submit-help");
        assert.deepEqual([input.value,mode.value,getById("mob-route-route").value],["legacy","work","approval_gated"]);
        primary.emit("click"); await wait(); assert.equal(calls.find(c=>c.method==="POST").body.route,"approval_gated"); bootRoute="direct_turn";
        window.__coopMobileRoutingHook.refresh("A"); await wait(); assert.equal(getById("mob-route-route").value,"direct_turn");
        for (const err of ["idempotency_payload_conflict", "pool_disabled_by_gate"]) {
          input.value="tx-"+err; input.emit("input"); mode.value="ask"; mode.emit("change");
          txMode="504"; primary.emit("click"); await wait(); const kOrig=calls.filter(c=>c.method==="POST").at(-1).body.idempotency_key;
          txMode=err; primary.emit("click"); await wait(); assert.equal(Object.values(JSON.parse(store.get("coop_pending_tx_v2"))).at(-1).key,kOrig);
          switchTo("B"); await wait(); switchTo("A"); await wait(); txMode="ok"; primary.emit("click"); await wait();
          assert.equal(calls.filter(c=>c.method==="POST" && c.body.prompt==="tx-"+err).at(-1).body.idempotency_key,kOrig);
        }
        input.value="same"; input.emit("input"); txMode="badId"; primary.emit("click"); await wait();
        const kSame=Object.values(JSON.parse(store.get("coop_pending_tx_v2")))[0].key; assert.equal(input.value,"same"); assert(kSame);
        mode.value="work"; mode.emit("change");
        window.__coopMobileRoutingHook.syncTurns([{turn_id:"t-ok",project_id:"A",idempotency_key:kSame,status:"queued"}]);
        assert.deepEqual([input.value,JSON.parse(store.get("coop_project_drafts_v2")).A.prompt,JSON.parse(store.get("coop_pending_tx_v2"))],["same","same",{}]);
        """)
        ledger, dg = {}, compute_request_payload_digest(project_id="A", actor_id="o", session_id="s", route="direct_turn", mode="work", prompt="p", requested_pool="pinned:pool-A", expected_revision="a" * 40)
        mk = lambda k: create_idempotent_turn(".", turn_id=deterministic_turn_id("A", "o", k), payload_digest=dg, expected_revision="a" * 40, live_revision="a" * 40, read_turn=lambda t, strict_corrupt=False: ledger.get(t), write_turn=lambda: ledger.setdefault(deterministic_turn_id("A", "o", k), {"turn_id": deterministic_turn_id("A", "o", k), "request_payload_digest": dg}))
        self.assertEqual((mk("K1")[1], mk("K1")[1], len(ledger)), (False, True, 1))

    def test_concurrent_refresh_and_recovery_never_downgrade_or_clobber_pool(self):
        _run(get_mobile_routing_client_js() + "\n" + get_mobile_ergonomics_client_js(), """
        const qA=[]; let wrongRecProj=false;
        handle=(url,id)=>{
          if (url.includes("/scheduler/routing") && id==="A") {
            const d=response({projects,project_id:wrongRecProj?"B":"A",scheduler_routing:sr("direct_turn"),executor_inspection:{available_pools:["pool-A"]}});
            return qA.hold ? new Promise(r=>qA.push(()=>r(d))) : d;
          }
        };
        run(); assert.equal(document.getElementById("mob-route-pool"),null); await wait();
        const input=$("voice-blurt-input"), mode=$("voice-turn-mode"), route=getById("mob-route-route"), pool=getById("mob-route-pool"), primary=$("btn-voice-submit-help");
        window.__coopMobileRoutingHook.syncTurns([{turn_id:"rec-1",project_id:"A",status:"failed",error_code:"approval_expired",prompt:"task",mode:"work",route:"approval_gated",requested_pool:"__follow_default__"}]);
        const clickRec=()=>{ const btn=getById("mob-route-recover"), e={stopImmediatePropagation(){e.stopped=true;},stopPropagation(){},preventDefault(){},target:{closest:s=>s===".mob-route-recover"?btn:null}}; document.dispatchEvent(Object.assign(e,{type:"click"})); if(!e.stopped) btn.emit("click"); };
        wrongRecProj=true; clickRec(); await wait(); assert.deepEqual([input.value,getById("mob-route-recovery").hidden],["",false]); wrongRecProj=false;
        qA.hold=true; window.__coopMobileRoutingHook.refresh("A"); clickRec(); assert.equal(qA.length,2);
        const recCall=calls.at(-1); mode.value="work"; mode.emit("change"); assert.equal(recCall.signal.aborted,true);
        while(qA.length) qA.shift()(); qA.hold=false; await wait();
        assert.deepEqual([input.value,mode.value,getById("mob-route-recovery").hidden],["","work",false]);
        mode.value="ask"; mode.emit("change"); qA.hold=true; clickRec();
        const poolRecCall=calls.at(-1); pool.value="pool-A"; pool.emit("change"); assert.equal(poolRecCall.signal.aborted,true);
        qA.shift()(); qA.hold=false; await wait(); assert.deepEqual([pool.value,input.value,getById("mob-route-recovery").hidden],["pool-A","",false]);
        pool.value="__follow_default__"; pool.emit("change");
        qA.hold=true; window.__coopMobileRoutingHook.refresh("A"); clickRec();
        const [relNorm, relRec]=[qA.shift(), qA.shift()]; relRec(); await wait(); relNorm(); qA.hold=false; await wait();
        assert.deepEqual([input.value,mode.value,route.value,primary.textContent],["task","work","approval_gated","提交审批"]);
        primary.emit("click"); await wait(); assert.deepEqual([calls.at(-1).body.prompt,calls.at(-1).body.route],["task","approval_gated"]);
        """)

    def test_mobile_strict_routing_fields_post_timeout_and_missing_target_retry(self):
        _run(get_mobile_routing_client_js() + "\n" + get_mobile_ergonomics_client_js(), """
        let badSr=null, hangBody=false, app504=false, missB=false, poolsA=["pool-A"], turnsUp=0;
        window.addEventListener("coop:turns-updated",()=>turnsUp++);
        handle=(url,id)=>{
          if (url.includes("/scheduler/routing") && badSr) return response({projects,project_id:id||"A",scheduler_routing:badSr,executor_inspection:{available_pools:poolsA}});
          if (url.includes("/scheduler/routing") && id==="A") return response({projects,project_id:"A",scheduler_routing:sr("direct_turn"),executor_inspection:{available_pools:poolsA}});
          if (url.includes("/scheduler/routing") && id==="B" && missB) return response({projects:[projects[0]],project_id:"A",scheduler_routing:sr("direct_turn"),executor_inspection:{available_pools:poolsA}});
          if (url.includes("/scheduler/approve") && app504) return response({error:"gw_timeout"},504);
          if ((url.includes("/scheduler/dispatch") || url.includes("/scheduler/approve")) && hangBody) return {ok:true,status:200,json:()=>new Promise(()=>{})};
        };
        run(); await wait();
        const input=$("voice-blurt-input"), pool=getById("mob-route-pool"), primary=$("btn-voice-submit-help"), retry=getById("mob-route-retry");
        for (const p of [34, "", "  ", "unknown", "__follow_default__"]) {
          badSr=sr("direct_turn",p); await window.__coopMobileRoutingHook.refresh("A"); assert.equal(primary.disabled,true);
        }
        badSr={default_route:"direct_turn"}; await window.__coopMobileRoutingHook.refresh("A"); assert.equal(primary.disabled,true);
        badSr=null; await window.__coopMobileRoutingHook.refresh("A"); pool.value="pool-A"; pool.emit("change");
        poolsA=[]; await window.__coopMobileRoutingHook.refresh("A"); assert.deepEqual([pool.value,primary.disabled],["",true]);
        retry.emit("click"); await wait(); assert.deepEqual([pool.value,primary.disabled],["",true]);
        poolsA=["pool-A"]; retry.emit("click"); await wait(); assert.deepEqual([pool.value,primary.disabled],["pool-A",false]);
        input.value="draft-A"; input.emit("input"); hangBody=true; primary.emit("click"); await wait();
        const postCall=calls.at(-1), postTimer=timeouts.filter(t=>t.active && t.ms===8000).at(-1);
        assert(postCall.signal && postTimer); postTimer.fn(); await wait();
        assert.deepEqual([postCall.signal.aborted,primary.disabled],[true,false]);
        const approvePosts=()=>calls.filter(c=>c.url.includes("/scheduler/approve"));
        const appBody={project_id:"A",turn_id:"t1",action:"allow_once",approval_digest:"sha"};
        const app1=window.__coopMobileRoutingHook.approveTurn(appBody); await wait();
        timeouts.filter(t=>t.active && t.ms===8000).at(-1).fn(); assert.equal(await app1,false);
        assert.equal(approvePosts().length,1);
        hangBody=false; const prevTimeoutUp=turnsUp;
        assert.equal(await window.__coopMobileRoutingHook.approveTurn(appBody),false);
        assert.equal(await window.__coopMobileRoutingHook.approveTurn({...appBody,action:"deny"}),false);
        assert.equal(approvePosts().length,1); assert(turnsUp>prevTimeoutUp);
        const app504Body={project_id:"A",turn_id:"t1",action:"allow_once",approval_digest:"sha-504"};
        app504=true; const prevUp=turnsUp; assert.equal(await window.__coopMobileRoutingHook.approveTurn(app504Body),false);
        assert.equal(approvePosts().length,2); assert.equal(approvePosts().at(-1).body.approval_digest,"sha-504");
        assert(turnsUp>prevUp && /结果未知/.test(getById("mob-route-status").textContent));
        app504=false; const prev504Up=turnsUp;
        assert.equal(await window.__coopMobileRoutingHook.approveTurn(app504Body),false);
        assert.equal(await window.__coopMobileRoutingHook.approveTurn({...app504Body,action:"deny"}),false);
        assert.equal(approvePosts().length,2); assert(turnsUp>prev504Up);
        window.__coopMobileRoutingHook.syncTurns([{turn_id:"t1",project_id:"A",status:"awaiting_approval",approval_digest:"sha-fresh"}]);
        assert.equal(await window.__coopMobileRoutingHook.approveTurn({project_id:"A",turn_id:"t1",action:"allow_once",approval_digest:"sha-fresh"}),true);
        assert.equal(approvePosts().length,3); assert.equal(approvePosts().at(-1).body.approval_digest,"sha-fresh");
        missB=true; switchTo("B"); await wait(); assert.deepEqual([input.value,input.readOnly,primary.disabled],["draft-A",true,true]);
        calls.length=0; retry.emit("click"); await wait();
        assert.match(calls[0].url,/project=B/); assert.deepEqual([input.readOnly,primary.disabled,calls.filter(c=>c.method==="POST").length],[true,true,0]);
        """)

    def test_distinct_alert_ids_stale_get_rejection_and_cross_card_runtime_draft(self):
        view = build_simple_mode_projection({}, execution_failures=[{"id": "M1", "observed_model_id": "M1"}, {"id": "M2", "observed_model_id": "M2"}])
        self.assertEqual([a["alert_id"] for a in view["safety_alerts"]], ["execution_failure:M1", "execution_failure:M2"])
        _run(_SUBPATH_PREFIX_JS + "\n" + get_dashboard_client_js() + "\n" + get_simple_mode_client_js() + "\n" + _SHELL_JS, f"""
        const twoAlerts={json.dumps(view["safety_alerts"])}; let releaseInitA, curAlerts=twoAlerts, curMode="active", curIdle=220, curWall=600, firstGet=true;
        const snap=(id,m,idle,wall,alerts,sha="1".repeat(64))=>({{project_id:id,projects:["A","B"],config_view:{{project_sha256:sha,effective_digest:sha,effective:{{mode:m,watchdog_idle_timeout_sec:idle,watchdog_wall_timeout_sec:wall}}}},swimlane_topology:{{topology_source:"S",nodes:[],edges:[],lanes:[]}},pools:[],simple_mode_view:{{safety_alerts:alerts}}}});
        handle=(url,id)=>url.includes("/snapshot") && id==="A" ? (firstGet ? (firstGet=false, new Promise(r=>releaseInitA=()=>r(response(snap("A","active",100,600,[],"1".repeat(64)))))) : response(snap("A",curMode,curIdle,curWall,curAlerts,"2".repeat(64)))) : (url.includes("/config/preview") ? response({{base_sha256:"2".repeat(64)}}) : null);
        window.location.pathname="/coop"; window.location.hash="#view-mobile"; run(); await wait();
        streams[0].dispatchEvent({{type:"snapshot",data:JSON.stringify(snap("A","active",220,600,twoAlerts,"2".repeat(64)))}});
        assert.match($("simple-safety-alerts").innerHTML,/M1[\\s\\S]*M2/);
        releaseInitA(); await wait(); await wait(); assert.equal(String($("idle").value),"220");
        streams[0].dispatchEvent({{type:"snapshot",data:JSON.stringify(snap("A","active",100,600,twoAlerts,"3".repeat(64)))}});
        assert.equal(String($("idle").value),"220"); await wait(); assert.equal(String($("idle").value),"220");
        $("idle").value="151"; $("idle").emit("input"); $("preview").onclick(); await wait(); assert.equal($("apply").disabled,false);
        curIdle=100; curWall=900; curMode="observe"; window.dispatchEvent(new CustomEvent("coop:config-applied"));
        assert.equal($("apply").disabled,true); await wait();
        assert.deepEqual([String($("idle").value),String($("wall").value),$("mode").value],["151","900","observe"]);
        $("preview").onclick(); await wait(); $("apply").onclick(); await wait();
        const p=calls.filter(c=>c.url.includes("/config/apply")).at(-1).body.patch;
        assert.deepEqual(p,{{watchdog_idle_timeout_sec:151}});
        curAlerts=[]; streams[0].dispatchEvent({{type:"snapshot",data:JSON.stringify(snap("A","observe",151,900,[],"2".repeat(64)))}});
        await wait(); assert.match($("simple-safety-alerts").innerHTML,/当前没有安全警示/);
        """)

    def test_voice_stt_and_intakes_isolated_across_project_epochs_and_edits(self):
        _run(get_mobile_pwa_client_js() + "\n" + get_mobile_routing_client_js() + "\n" + get_mobile_ergonomics_client_js(), """
        window.isSecureContext=true; window.Blob=class{constructor(p){this.p=p;}};
        window.FileReader=class{readAsDataURL(){Promise.resolve().then(()=>this.onload?.());} get result(){return "data:audio/webm;base64,AAA";}};
        window.navigator.mediaDevices={getUserMedia:async()=>({getTracks:()=>[{stop(){}}]})}; let relStt, relIntakes, relClean, rejCleanB;
        const noteEl=Object.assign(element(null),{closest:()=>({dataset:{project:"A"}})});
        const origQsa=document.querySelectorAll.bind(document); document.querySelectorAll=s=>s==="#mobile-inbox-list .help-note"?[noteEl]:origQsa(s);
        window.MediaRecorder=class{start(){this.state="recording";} stop(){this.state="inactive";this.ondataavailable?.({data:{size:3}});this.onstop?.();}};
        handle=(url,id,body)=>url.includes("/events") ? {ok:true,body:{getReader:()=>({read:()=>new Promise(()=>{})})}} : url.includes("/turns") ? response({turns:[],pending_approvals:[]}) : url.includes("/inbox") ? response({inbox_revision:1,help_requests:[],git_diff:{files:[]}}) : (url.includes("/voice/intakes") && id==="A" && !relIntakes) ? new Promise(r=>relIntakes=()=>r(response({intakes:[{cleaned_text:"STALE-INTAKE"}]}))) : url.includes("/voice/transcribe") ? new Promise(r=>relStt=()=>r(response({raw_transcript:"OLD TASK"}))) : url.includes("/voice/intake") ? new Promise((r,j)=>{ if(body.raw_transcript==="OLD") relClean=()=>r(response({raw_transcript:"OLD",cleaned_text:"CLEAN OLD"})); else rejCleanB=()=>j(new Error("fail-A")); }) : null;
        run(); await wait(); await wait();
        $("btn-voice-record").emit("click"); await wait(); $("btn-voice-record").emit("click"); await wait(); assert(relStt && relIntakes);
        switchTo("B"); await wait(); switchTo("A"); await wait();
        const input=$("voice-blurt-input"); input.value="OLD"; input.emit("input"); $("btn-voice-save").emit("click"); await wait();
        input.value="NEW TASK"; input.emit("input"); relClean(); relStt(); relIntakes(); await wait(); await wait();
        $("btn-voice-fill-note").emit("click"); assert.equal(noteEl.value,"NEW TASK");
        $("btn-voice-save").dataset.busy=""; $("btn-voice-save").emit("click"); await wait();
        switchTo("B"); await wait(); rejCleanB(); await wait();
        assert.deepEqual([$("voice-submit-feedback").textContent,$("mobile-action-status").textContent,JSON.parse(store.get("coop_project_drafts_v2")).A.prompt,/STALE-INTAKE/.test($("mobile-recent-feedback").innerHTML)],["","","NEW TASK",false]);
        """)

    def test_aggregate_cards_fault_isolation(self):
        _run(get_mobile_pwa_client_js(), r"""
        const badges=[], hundred=Array.from({length:100},(_,i)=>({turn_id:"c"+i,status:"completed"})), pending={turn_id:"t",approval_digest:"d",status:"awaiting_approval",mode:"ask",approved_pool:"p"};
        let failA=false, dMode="ok"; select.options=["A","B","C","D"].map(value=>({value})); window.addEventListener("coop:project-badges",e=>badges.push(e.detail));
        handle=(url,id)=>id==="D" && (url.includes("/inbox")||url.includes("/turns")) ? (dMode==="hang" ? new Promise(()=>{}) : dMode==="err" ? response({error:"down"},503) : response(url.includes("/turns")?{turns:[],pending_approvals:[pending]}:{inbox_revision:5,help_requests:[{status:"open",help_id:"h-D"}]})) : (url.includes("/inbox") && id==="A" && failA) ? response({error:"down"},503) : url.includes("/turns") ? response(id==="A"?{turns:url.includes("limit=100")?hundred:hundred.slice(0,12)}:{turns:[{turn_id:"run-"+id,status:"running"}],pending_approvals:[pending]}) : url.includes("/inbox") ? response({inbox_revision:id==="A"?3:8,dispatch_state:id==="B"?"paused_quiescent":"active",git_diff:{files:[{path:id+".js",additions:1,deletions:0}]},help_requests:[{status:"open",help_id:"h-"+id}]}) : null;
        run(); await wait(); await wait(); assert(timers.some(t=>t.active && t.ms===15000)); assert.match($("mobile-inbox-list").innerHTML,/历史回合已达 100 条上限/);
        window.dispatchEvent(new CustomEvent("coop:projects-discovered",{detail:{project_ids:["A","B","C","D"]}})); await wait(); await wait(); assert.deepEqual([badges.at(-1).badges.D,[...badges.at(-1).stale]],[2,[]]);
        dMode="err"; window.dispatchEvent(new CustomEvent("coop:projects-discovered",{detail:{project_ids:["A","B","C","D"]}})); await wait(); await wait(); assert.deepEqual([badges.at(-1).badges.D,[...badges.at(-1).stale]],[undefined,["D"]]);
        dMode="hang"; const scope=$("mobile-inbox-scope"), list=$("mobile-inbox-list"), recent=$("mobile-recent-feedback");
        scope.value="all"; scope.emit("change"); await wait(); await wait(); $("btn-pause-dispatch").emit("click"); await wait();
        list.emit("click",{closest:s=>s===".btn-resolve-help"?{dataset:{},closest:()=>({dataset:{project:"B"},getAttribute:()=>"h-B",querySelector:()=>null})}:null}); await wait();
        assert.deepEqual(calls.filter(c=>c.url==="/api/v1/intents").map(c=>[c.body.project_id,c.body.expected_revision]),[["A",3],["B",8]]);
        failA=true; handle=(url,id)=>url.includes("/inbox")&&id==="A" ? response({error:"down"},503) : url.includes("/turns")&&id==="A" ? new Promise(()=>{}) : (id==="D"&&(url.includes("/inbox")||url.includes("/turns")) ? new Promise(()=>{}) : url.includes("/turns") ? response({turns:[{turn_id:"run-"+id,status:"running"}],pending_approvals:[pending]}) : response({inbox_revision:9,dispatch_state:"active",help_requests:[]}));
        $("btn-refresh-inbox").emit("click"); $("btn-refresh-inbox").emit("click"); await wait(); await wait();
        assert(calls.filter(c=>c.id==="A"&&c.url.includes("/turns")).at(-1).signal.aborted);
        assert.equal($("mobile-dispatch-badge").textContent,"dispatch: unknown"); assert.equal($("btn-pause-dispatch").disabled,true);
        list.emit("click",{closest:s=>s==="[data-approve-action]"?{dataset:{project:"A",turn:"t",approveAction:"allow_once",digest:"d"}}:null});
        recent.emit("click",{closest:s=>s===".btn-cancel-turn"?{dataset:{},getAttribute:k=>k==="data-project"?"A":"run-A"}:null});
        await wait(); assert(!calls.some(c=>c.url==="/api/v1/scheduler/approve"||c.url==="/api/v1/turns/cancel"));
        """)

    def test_mobile_simple_boot_and_single_submit_feedback(self):
        _run(get_mobile_pwa_client_js() + "\n" + get_mobile_routing_client_js() + "\n" + get_simple_mode_client_js(), """
        window.innerWidth=390; tabs.forEach(t=>$(t.dataset.tab).classList.toggle("hidden",t.dataset.tab!=="view-mobile"));
        handle=url=>url.includes("/snapshot") && response({project_id:"A",simple_mode_view:{ui_mode:"simple",safety_alerts:[{title:"warn"}],needs_me:[{title:"n1"}]}});
        let activated=""; window.__coopActivateTab=id=>activated=id; run(); await wait(); assert.equal(activated,"view-mobile"); assert.match($("simple-safety-alerts").innerHTML,/warn/);
        $("btn-voice-submit-help").emit("click"); await wait(); assert.equal($("voice-submit-feedback").textContent,""); assert.match(getById("mob-route-status").textContent,/请先输入任务内容/);
        handle=url=>url.includes("/snapshot") && response({error:"down"},503); switchTo("B"); await wait();
        assert(!/warn|当前没有安全警示/.test($("simple-safety-alerts").innerHTML) && /安全状态暂不可核验/.test($("simple-safety-alerts").innerHTML));
        """)
