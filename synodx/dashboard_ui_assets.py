"""Interactive swimlane dashboard HTML shell."""
import json
import re
from html import escape
from pathlib import Path
from urllib.parse import unquote
from .dashboard_client_core_js import get_client_core_js
from .dashboard_control_center_ui import get_control_center_client_js, get_control_center_css, render_control_center_panel_html
from .dashboard_mobile_pwa import get_mobile_pwa_client_js, get_mobile_pwa_css, render_mobile_sync_pane_html
from .dashboard_mobile_routing_ui import get_mobile_routing_client_js
from .dashboard_plan_review_ui import get_plan_review_client_js, render_plan_review_pane_html
from .dashboard_plugins_ui import get_plugins_and_import_client_js
from .dashboard_scheduler_app_ui import get_scheduler_app_client_js
from .dashboard_scheduler_routing_ui import get_scheduler_routing_client_js, render_scheduler_routing_card_html
from .dashboard_session_ui import get_session_manager_client_js
from .dashboard_shell_styles import get_editorial_shell_css
from .dashboard_simple_mode_ui import (get_simple_mode_client_js, get_simple_mode_css, render_simple_mode_pane_html, render_simple_mode_toggle_html, render_simple_safety_banner_html)
from .dashboard_swimlane_client import get_dashboard_client_js
from .dashboard_swimlane_styles import get_dashboard_css
from .dashboard_trace_ui import get_trace_timeline_client_js, render_trace_timeline_pane_html
_PAGE = """\
<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f172a"><link rel="manifest" href="/manifest.webmanifest"><meta name="coop-session-token" content="__TOKEN__">
<title>Cooperation dashboard</title><style>__STYLE__</style></head><body>
<header class="topbar"><button id="sidebar-toggle" type="button" aria-controls="dashboard-nav" aria-expanded="true">收起导航</button>
  <div class="project-summary">
    <h1 id="project-title">__PROJECT__</h1><select id="project-switcher" aria-label="切换项目"><option selected>__PROJECT__</option></select>
    <button id="project-todo-pill" class="badge topbar-todo-pill" type="button" hidden>待办 0</button>
    <button id="topbar-scheduler-shortcut" class="badge topbar-sched-pill" type="button" title="前往调度与审监策略设置">Scheduler: …</button>
    <span id="connection" class="badge" role="status">连接中…</span>
  </div>
  <button id="mobile-more-toggle" type="button" aria-controls="topbar-actions" aria-expanded="false">更多</button>
  <div id="topbar-actions">__SIMPLE_TOGGLE__<button id="theme-toggle" type="button" aria-pressed="false">切换主题</button><details id="topbar-expert-menu" class="topbar-expert-menu">
      <summary class="topbar-expert-trigger">专家</summary>
      <div class="topbar-expert-popover">
        <div class="topbar-expert-row"><span class="muted">项目路径</span><span id="bound-root" class="badge"></span></div>
        <div class="topbar-expert-row"><span class="muted">开发任务</span><span id="dev-exec-status" class="badge">Dev Tasks: Idle</span></div>
        <div class="topbar-expert-row"><span class="muted">配置摘要</span><span id="digest" class="badge digest-badge" title="" data-expert-only="1" data-panel-id="raw_digest_badge"></span></div>
        <div class="topbar-expert-actions"><button id="audit" type="button" data-expert-only="1" data-panel-id="doc_audit_button">文档审计</button></div>
      </div>
    </details></div></header>
<div id="project-quick-bar" class="project-quick-bar" role="group" aria-label="多项目快切"></div><div id="global-action-toast" class="global-toast" role="status" aria-live="polite"></div>
<div class="app-shell"><nav class="tabs app-sidebar" aria-label="Dashboard views" id="dashboard-nav" role="tablist">
  <button class="tab-btn active" type="button" role="tab" data-tab="view-swimlane" aria-selected="true">流程与方案</button>
  <button class="tab-btn" type="button" role="tab" data-tab="view-simple" aria-selected="false">工作台</button>
  <button class="tab-btn" type="button" role="tab" data-tab="view-mobile" aria-selected="false">任务与会话</button>
  <button class="tab-btn" type="button" role="tab" data-tab="view-config" aria-selected="false" data-expert-only="1" data-panel-id="config_center_matrix">设置与互联</button></nav>
<div class="workspace">
__SIMPLE_BANNER__<main>__SIMPLE_PANE__
<section id="view-swimlane" class="tab-pane" aria-label="Interactive Swimlane Dependency Graph">
  <div class="flow-subtabs" role="tablist" aria-label="流程视图切换">
    <button type="button" class="flow-subtab is-active" role="tab" aria-selected="true" data-flow-view="trace">Trace 时间线</button>
    <button type="button" class="flow-subtab" role="tab" aria-selected="false" data-flow-view="swimlane">经典泳道</button>
    <button type="button" class="flow-subtab" role="tab" aria-selected="false" data-flow-view="plan-review">计划交叉评审</button>
    <span class="flow-toolbar-links">
      <button type="button" id="btn-trace-open-cost-diagnostics" class="flow-link-btn">成本与诊断</button>
      <a id="archify-external-link" class="flow-link-btn" href="/archify/workflow" target="_blank" rel="noopener" data-expert-only="1" data-panel-id="archify_viewer">打开 Archify 工作流 ↗</a>
      <a id="archify-spec-link" class="flow-link-btn" href="/api/v1/archify/spec" target="_blank" rel="noopener">工作流 JSON</a>
    </span>
  </div>
  <div class="flow-subview" data-flow-panel="trace">__TRACE_PANE__</div>
  <div class="flow-subview hidden" data-flow-panel="swimlane">
    <div class="canvas-toolbar">
      <button id="zoom-out" type="button">缩小</button><button id="zoom-reset" type="button">重置缩放</button><button id="zoom-in" type="button">放大</button><button id="btn-fit-swimlane" type="button">适应窗口</button>
      <button id="btn-toggle-passport" type="button" aria-expanded="true" aria-controls="passport-panel">收起详情</button><span id="topology-source" class="badge">project-driven</span>
      <label class="badge"><input id="cross-lane-only" type="checkbox"> 仅跨泳道连线</label>
    </div>
    <div class="swimlane-layout"><div class="canvas-card"><div class="svg-viewport"><svg id="swimlane-svg" role="img" aria-label="Multi-swimlane dependency and state transition diagram"></svg></div></div><aside id="passport-panel" aria-label="Semantic passport"></aside></div>
  </div>
  <div class="flow-subview hidden" data-flow-panel="plan-review">__PLAN_REVIEW_PANE__</div>
</section>
<section id="view-config" class="tab-pane hidden" data-expert-only="1" data-panel-id="config_center_matrix">__CONTROL_CENTER__</section>
<h2 class="mobile-heading">手机同步</h2>__MOBILE__</main></div></div><script>__SCRIPT__</script></body></html>
"""
_SUBPATH_PREFIX_JS_TEMPLATE = r"""{
const _route = __PAGE_ROUTE__;
const _rawPath = (window.location && window.location.pathname ? window.location.pathname : "/").replace(/\/index\.html$/, "");
const raw = _route === "/legacy" ? _rawPath.replace(/\/legacy$/, "").replace(/\/+$/, "") : _rawPath.replace(/\/+$/, "");
const pfx = (raw.indexOf("..") >= 0 || raw.indexOf("//") >= 0 || raw.indexOf(":") >= 0) ? "" : raw;
window.__SYNODX_BASE_PATH__ = pfx;
const hasPfx = url => !!(pfx && url.indexOf(pfx) === 0 && /^(?:[/?#]|$)/.test(url.slice(pfx.length)));
const prefixUrl = url => (pfx && !hasPfx(url)) ? pfx + url : url;
document.querySelectorAll('a[href^="/archify/"], a[href^="/api/"], link[rel="manifest"]').forEach(l => { const href = l.getAttribute("href"); if (href) l.setAttribute("href", prefixUrl(href)); });
document.querySelectorAll('iframe[data-src^="/archify/"]').forEach(f => { if (f.dataset.src) f.dataset.src = prefixUrl(f.dataset.src); });
const replace = history.replaceState.bind(history);
history.replaceState = (state, title, url) => replace(state, title, typeof url === "string" && /^\/(?!\/)/.test(url) ? prefixUrl(url) : url);
const _fetch = window.fetch;
window.fetch = function (input, init) { return _fetch.call(this, typeof input === "string" && (input.indexOf("/api/") === 0 || input.indexOf("/archify/") === 0 || input.indexOf("/manifest.webmanifest") === 0 || input.indexOf("/sw.js") === 0) ? prefixUrl(input) : input, init); };
if (window.EventSource) { const _ES = window.EventSource; window.EventSource = function (url, cfg) { return new _ES(typeof url === "string" && url.indexOf("/api/") === 0 ? prefixUrl(url) : url, cfg); }; }
if (navigator.serviceWorker?.register) { const _reg = navigator.serviceWorker.register.bind(navigator.serviceWorker); navigator.serviceWorker.register = (url, opts) => _reg(url === "/sw.js" ? pfx + "/sw.js" : url, opts); }
}""".strip("\n")

def _render_subpath_prefix_js(page_route: str = '/') -> str:
    """Return the sub-path prefix shim bound to an explicit server page route."""
    return _SUBPATH_PREFIX_JS_TEMPLATE.replace('__PAGE_ROUTE__', json.dumps(page_route or '/'))
_SUBPATH_PREFIX_JS = _render_subpath_prefix_js('/')
_SHELL_JS = r"""
(() => {
  $("btn-cc-onboard").onclick = async () => {
    setText("cc-onboard-status", "onboarding");
    try {
      const result = await post("/api/v1/projects/onboard", {target_root: $("cc-onboard-path").value, mode: $("cc-onboard-mode").value});
      setText("cc-onboard-status", "onboarded " + ((result.onboard || {}).project_id || "project")); fillSwitcher(result.projects);
    } catch (error) { setText("cc-onboard-status", error.message || "onboard failed"); } };
  const wide = window.matchMedia("(min-width: 821px)"), fold = document.querySelector(".hero-fold"), theme = $("theme-toggle");
  fold.open = wide.matches; wide.addEventListener("change", () => { fold.open = wide.matches; });
  const setTheme = dark => { document.documentElement.dataset.theme = dark ? "dark" : "light"; document.body.classList.toggle("dark", dark); theme.setAttribute("aria-pressed", String(dark)); };
  setTheme(window.matchMedia("(prefers-color-scheme: dark)").matches); theme.onclick = () => setTheme(!document.body.classList.contains("dark"));
  for (const id of ["idle", "wall", "mode", "swimlanes-json", "stages-json", "pools"]) for (const ev of ["input", "change"]) $(id)?.addEventListener(ev, e => markDirty(id, e));
  $("scope").onchange = clearPreview; $("preview").onclick = onPreview; $("apply").onclick = onApply;
  const PRIMARY_TABS = ["view-swimlane", "view-simple", "view-mobile", "view-config"];
  let activeFlowView = "trace", activePrimaryTab = "view-swimlane";
  let traceLoadState = { projectId: "", status: "idle" };
  let planReviewLoadState = { projectId: "", status: "idle" };
  const flowProjectId = () => {
    const switcher = $("project-switcher");
    const fromSwitcher = switcher && switcher.value ? switcher.value : "";
    const params = window.location && window.location.search ? new URLSearchParams(window.location.search) : null;
    return fromSwitcher || (params && params.get("project")) || "__default__";
  };
  const flowLoadState = (name) => (name === "trace" ? traceLoadState : planReviewLoadState);
  const flowViewApi = (name) => (name === "trace" ? window.__coopTraceUI : window.__coopPlanReviewUI);
  const resetFlowLoadStates = () => {
    traceLoadState = { projectId: "", status: "idle" };
    planReviewLoadState = { projectId: "", status: "idle" };
  };
  const loadActiveFlowView = (force, pid) => {
    const name = activeFlowView;
    if (name !== "trace" && name !== "plan-review") return Promise.resolve(null);
    const id = pid || flowProjectId();
    const loadState = flowLoadState(name);
    if (!force && loadState.projectId === id && (loadState.status === "loading" || loadState.status === "loaded")) {
      return Promise.resolve(null);
    }
    const api = flowViewApi(name);
    if (!api || typeof api.reload !== "function") return Promise.resolve(null);
    const seq = (loadState.seq || 0) + 1;
    loadState.seq = seq;
    loadState.projectId = id;
    loadState.status = "loading";
    let pending;
    try { pending = Promise.resolve(api.reload(id)); } catch (error) { pending = Promise.reject(error); }
    return pending.then((result) => {
      if (loadState.seq === seq && loadState.projectId === id) {
        if (flowProjectId() !== id) loadState.status = "idle";
        else loadState.status = result !== null && result !== undefined && result !== false ? "loaded" : "failed";
      }
      return result;
    }, () => {
      if (loadState.seq === seq && loadState.projectId === id && flowProjectId() === id) loadState.status = "failed";
      return null;
    });
  };
  const reloadFlowSubmodules = (pid) => {
    const id = pid || flowProjectId();
    const run = (api, args) => {
      if (!api || typeof api.reload !== "function") return;
      try { const res = api.reload.apply(api, args); if (res && typeof res.catch === "function") res.catch(() => {}); } catch (error) {}
    };
    // Trace and plan-review flow views reload only through loadActiveFlowView() to avoid double fetch.
    run(window.__coopSessionUI, [id]);
    run(window.__coopSchedulerAppUI, [id]);
    run(window.__coopPluginsImportUI, [id]);
  };
  const showFlowView = (view) => {
    const name = view || "trace";
    activeFlowView = name;
    document.querySelectorAll(".flow-subtab").forEach((btn) => {
      const on = btn.getAttribute("data-flow-view") === name;
      btn.classList.toggle("is-active", on); btn.setAttribute("aria-selected", String(on));
    });
    document.querySelectorAll("[data-flow-panel]").forEach((panel) => {
      const on = panel.getAttribute("data-flow-panel") === name;
      panel.classList.toggle("hidden", !on);
    });
  };
  const reconcileTabs = () => {
    const active = document.querySelector(".tab-btn.active");
    const tab = active && active.dataset ? active.dataset.tab : "";
    const simple = document.body.classList.contains("ui-simple");
    const fallback = simple && tab === "view-config" ? "view-simple" : "view-swimlane";
    window.__coopActivateTab(PRIMARY_TABS.includes(tab) ? tab : fallback);
  };
  const initShell = () => { reconcileTabs(); loadActiveFlowView(false); };
  document.addEventListener("DOMContentLoaded", initShell);
  if (document.readyState && document.readyState !== "loading") initShell();
  window.addEventListener("resize", reconcileTabs);
  document.querySelectorAll(".flow-subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const view = btn.getAttribute("data-flow-view") || "trace";
      showFlowView(view);
      if (view === "trace" || view === "plan-review") loadActiveFlowView(true);
    });
  });
  window.addEventListener("coop:tab-activated", (event) => {
    const detail = event && event.detail ? event.detail : {};
    const tabId = detail.tab_id || "";
    if (tabId !== "view-swimlane") { activePrimaryTab = tabId; return; }
    const reentered = activePrimaryTab !== "view-swimlane";
    activePrimaryTab = "view-swimlane";
    loadActiveFlowView(reentered, flowProjectId());
  });
  window.addEventListener("coop:project-changed", (event) => {
    const detail = event && event.detail ? event.detail : {};
    const pid = detail.project_id || flowProjectId();
    resetFlowLoadStates();
    reloadFlowSubmodules(pid);
    const pane = $("view-swimlane");
    if (!pane || (pane.classList && pane.classList.contains("hidden"))) return;
    loadActiveFlowView(true, pid);
  });
  const showMobileSubview = (name) => {
    const target = name === "sessions" ? "sessions" : "inbox";
    document.querySelectorAll("[data-mobile-subview]").forEach((btn) => {
      const on = btn.getAttribute("data-mobile-subview") === target;
      btn.classList.toggle("is-active", on); btn.setAttribute("aria-selected", String(on));
    });
    document.querySelectorAll("[data-mobile-panel]").forEach((panel) => {
      const on = panel.getAttribute("data-mobile-panel") === target;
      panel.classList.toggle("hidden", !on);
    });
    if (target === "sessions") {
      try {
        const res = window.__coopSessionUI?.reload?.(flowProjectId());
        if (res && typeof res.catch === "function") res.catch(() => {});
      } catch (error) {}
    }
  };
  window.__coopShowMobileSubview = showMobileSubview;
  document.querySelectorAll("[data-mobile-subview]").forEach((btn) => {
    btn.addEventListener("click", () => showMobileSubview(btn.getAttribute("data-mobile-subview") || "inbox"));
  });
  const openMobileInbox = () => {
    window.__coopActivateTab("view-mobile");
    showMobileSubview("inbox");
    const list = $("mobile-inbox-list");
    if (!list) return;
    try { if (typeof list.scrollIntoView === "function") list.scrollIntoView({behavior: "smooth", block: "start"}); } catch (error) {}
    try { if (typeof list.focus === "function") { if (list.setAttribute) list.setAttribute("tabindex", "-1"); list.focus(); } } catch (error) {}
  };
  $("project-todo-pill")?.addEventListener("click", openMobileInbox);
  $("btn-workbench-open-approvals")?.addEventListener("click", openMobileInbox);
  $("btn-trace-open-cost-diagnostics")?.addEventListener("click", () => {
    window.__coopActivateTab("view-config");
    if (typeof window.__coopRevealSettingsTarget === "function") window.__coopRevealSettingsTarget("gc-and-cost-card");
    else document.querySelector('[data-settings-target="diagnostics"]')?.click();
  });
  $("topbar-scheduler-shortcut")?.addEventListener("click", () => {
    if (document.body.classList.contains("ui-simple")) return;
    window.__coopActivateTab("view-config");
    if (typeof window.__coopActivateSettingsGroup === "function") window.__coopActivateSettingsGroup("scheduler");
    else document.querySelector('[data-settings-target="scheduler"]')?.click();
  });
  const expertMenu = $("topbar-expert-menu");
  const closeExpertMenu = () => { if (expertMenu && expertMenu.open) expertMenu.open = false; };
  const onExpertKeydown = (event) => { if (event && (event.key === "Escape" || event.key === "Esc")) closeExpertMenu(); };
  const onExpertOutside = (event) => {
    if (!expertMenu || !expertMenu.open) return;
    const target = event && event.target;
    if (expertMenu.contains && target && expertMenu.contains(target)) return;
    closeExpertMenu();
  };
  const cleanupShell = () => {
    if (typeof document.removeEventListener === "function") {
      document.removeEventListener("keydown", onExpertKeydown);
      document.removeEventListener("click", onExpertOutside);
    }
  };
  document.addEventListener("keydown", onExpertKeydown);
  document.addEventListener("click", onExpertOutside);
  window.addEventListener("beforeunload", cleanupShell);
  if (window.__coopCore && typeof window.__coopCore.registerCleanup === "function") window.__coopCore.registerCleanup(cleanupShell);
})();
"""
_FLOW_SUBTABS_CSS = """\
.flow-subtabs { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin: 0 0 10px; }
.flow-subtab.is-active { color: var(--accent, #0284c7); border-color: var(--accent, #0284c7); font-weight: 600; }
.flow-subview.hidden { display: none !important; }
"""
_MOBILE_ERGONOMICS_JS = r"""{
  const hook = window.__coopMobileRoutingHook, ui = {}, {byId, draft, FOLLOW, resetKey, setStatus, signature, setPool, armRecover, cancelRecover, getLive, getState, setState, approve} = hook.attach(ui);
  delete hook.attach;
  const storageKey = "coop_project_drafts_v2", legacyKey = "coop_project_drafts_v1", txStorageKey = "coop_pending_tx_v2", drafts = Object.create(null), pendingTxs = Object.create(null), defaults = Object.create(null), recMap = Object.create(null), routeSource = Object.create(null), approving = new Set(), staleApprovals = new Set();
  const SESSION_GRANT_RE = /^sgr-[0-9a-f]{16}$/, approvalDigestKey = (p, t, d) => JSON.stringify([p || "", t || "", d || ""]);
  const checkedTxs = Object.create(null), unknownSeq = Object.create(null), rearmedRevs = Object.create(null), txIdKey = tx => JSON.stringify([tx?.project_id || "", tx?.key || "", tx?.rev || ""]), bumpSyncSeq = () => (window.__coopSyncSeq = (window.__coopSyncSeq || 0) + 1), projSync = Object.create(null), routingActor = Object.create(null), turnsActor = Object.create(null), lastTurnsActor = Object.create(null), lastRoutingActor = Object.create(null), lastLiveRev = Object.create(null), shownActor = Object.create(null), pendingRestorePool = Object.create(null), identityAdopted = Object.create(null), editedBeforeAuth = Object.create(null), manualUnverifiedEdit = Object.create(null);
  const corruptTxs = Object.create(null), confirmedKeys = new Set(), shownRoutes = Object.create(null), editSeq = Object.create(null), txPersistFailed = Object.create(null); let txWalKey = "coop_tx_recovery_wal_v1", txLockScopeKey = "coop_tx_rollback_scope_v1", lockScopePid = "", walLock = null, legacyRollbackLock = false, pwaSyncSeen = false, armedReconciled = null, armedCrossRoute = null, loggedOut = false, logoutSyncSeq = 0, postLogoutRefresh = true, lastKnownActor = "";
  const hasFullDom = () => !!byId("mobile-inbox-list")?.parentNode, isFull = () => pwaSyncSeen || hasFullDom();
  const origRefresh = hook.refresh; if (typeof origRefresh === "function") hook.refresh = (...args) => { postLogoutRefresh = true; return origRefresh.apply(hook, args); };
  hook.notifySyncStart = (pid, seq) => { pwaSyncSeen = true; if (pid) projSync[pid] = {inFlight: true, ok: false, seq: seq || (projSync[pid]?.seq || 0)}; };
  hook.notifySyncFailed = pid => { pwaSyncSeen = true; if (!pid) return; projSync[pid] = {inFlight: false, ok: false, seq: projSync[pid]?.seq || 0}; const prevTid = turnsActor[pid]?.mode === "known" ? turnsActor[pid].id : ""; turnsActor[pid] = {mode: "unverifiable", id: ""}; for (const tx of Object.values(pendingTxs)) if (tx.project_id === pid) { const ck = txIdKey(tx); delete checkedTxs[ck]; delete rearmedRevs[ck]; } if (armedCrossRoute?.pid === pid) armedCrossRoute = null; syncActorIsolation(pid, !!prevTid, true); };
  hook.notifySyncReset = () => { pwaSyncSeen = true; for (const m of [projSync, checkedTxs, rearmedRevs, lastLiveRev, turnsActor, lastTurnsActor]) for (const k of Object.keys(m)) delete m[k]; armedCrossRoute = null; if (active) syncActorIsolation(active, false, true); }; const invalidateProjChecks = pid => { for (const tx of Object.values(pendingTxs)) if (tx.unknown && !tx.reconciled && tx.project_id === pid) { const ck = txIdKey(tx); delete checkedTxs[ck]; delete rearmedRevs[ck]; unknownSeq[ck] = (window.__coopSyncSeq || 0) + 1; } if (armedCrossRoute?.pid === pid) armedCrossRoute = null; };
  const resolveProjActor = pid => { if (hasFullDom() && loggedOut) return {mode: "unverifiable", id: ""}; const ta = turnsActor[pid], ra = routingActor[pid]; if (ta?.mode === "unverifiable" || ra?.mode === "unverifiable") return {mode: "unverifiable", id: ""}; if (ta?.mode === "known" && ra?.mode === "known" && ta.id !== ra.id) return {mode: "unverifiable", id: ""}; if (ta?.mode === "known") return ta; if (ra?.mode === "known") return ra; if (isFull()) return {mode: "unverifiable", id: ""}; if (ta?.mode === "legacy_anon") return ta; return {mode: "legacy_anon", id: ""}; };
  const draftActorOk = (pid, item) => { if (!hasFullDom()) return true; if (loggedOut || !item) return false; const pa = resolveProjActor(pid); if (pa.mode !== "known" || !pa.id) return false; const da = typeof item.actor_id === "string" ? item.actor_id.trim() : ""; return !!da && da === pa.id; };
  const clearPreviewAndAttachments = () => {
    const prev = byId("voice-blurt-preview"); if (prev) { prev.innerHTML = ""; prev.replaceChildren?.(); }
    const fb = byId("voice-submit-feedback"); if (fb) fb.textContent = "";
    const box = byId("mobile-voice-box");
    for (const el of box?.querySelectorAll?.('input[type="file"]') || []) el.value = "";
    for (const el of box?.querySelectorAll?.("[data-draft-attachment], #voice-attachments") || []) { el.innerHTML = ""; el.replaceChildren?.(); }
  };
  const clearApprovalRecoveryCard = (pid = "") => {
    const clearAll = !pid || active === pid;
    if (clearAll) { pendingRecover = null; armedTarget = ""; cancelRecover?.(); }
    else if (pendingRecover?.project_id === pid) { pendingRecover = null; armedTarget = ""; cancelRecover?.(); }
    for (const [tid, rec] of Object.entries(recMap)) if (!pid || rec?.project_id === pid) {
      if (rec) { rec.prompt = ""; rec.mode = ""; rec.route = ""; rec.requested_pool = ""; }
      delete recMap[tid];
    }
    hook.dropRecoveries?.(pid || "");
  };
  const clearInteractionArm = (pid = "") => {
    const clearAll = !pid || active === pid;
    if (clearAll) { armedUnknown = null; armedReconciled = null; armedCrossRoute = null; return; }
    if (armedUnknown?.project_id === pid) armedUnknown = null;
    if (armedReconciled?.pid === pid) armedReconciled = null;
    if (armedCrossRoute?.pid === pid) armedCrossRoute = null;
  };
  const clearRecoveryView = (pid = "") => { clearInteractionArm(pid); clearApprovalRecoveryCard(pid); };
  const clearDomDraft = (pid = "", clearRecovery = true) => {
    const input = byId("voice-blurt-input"), modeEl = byId("voice-turn-mode"), routeEl = byId("mob-route-route"), poolEl = byId("mob-route-pool");
    if (input) input.value = ""; if (modeEl) modeEl.value = "ask";
    if (routeEl) routeEl.value = isRoute(defaults[pid]) ? defaults[pid] : "direct_turn";
    restoringPool = ""; if (pid) { setPool?.(pid, FOLLOW); delete pendingRestorePool[pid]; } if (poolEl) poolEl.value = FOLLOW;
    clearPreviewAndAttachments(); if (clearRecovery) clearRecoveryView(pid);
    resetKey(); setState?.("", "", false);
    window.dispatchEvent(new CustomEvent("coop:draft-mutated")); window.dispatchEvent(new CustomEvent("coop:voice-clear"));
    if (pid) shownActor[pid] = "";
    if (pid) manualUnverifiedEdit[pid] = false;
  };
  const stripInvalidDrafts = (keepAid) => {
    let removed = false;
    for (const [k, d] of Object.entries(drafts)) {
      const da = typeof d?.actor_id === "string" ? d.actor_id.trim() : "";
      if (!keepAid || !da || da !== keepAid) { delete drafts[k]; routeSource[k] = "default"; removed = true; }
    }
    if (removed) persist();
  };
  function dropForeignActorState(pid, curAid) {
    for (const p of Object.keys(routingActor)) if (p !== pid) delete routingActor[p];
    for (const p of Object.keys(turnsActor)) if (p !== pid) delete turnsActor[p];
    for (const p of Object.keys(lastTurnsActor)) if (p !== pid) delete lastTurnsActor[p];
    for (const p of Object.keys(lastRoutingActor)) if (p !== pid) delete lastRoutingActor[p];
    for (const p of Object.keys(shownActor)) if (p !== pid) delete shownActor[p];
    for (const p of Object.keys(manualUnverifiedEdit)) if (p !== pid) delete manualUnverifiedEdit[p];
    for (const [tid, rec] of Object.entries(recMap)) if (!curAid || !rec?.actor_id || rec.actor_id !== curAid) delete recMap[tid];
    stripInvalidDrafts(curAid); clearRecoveryView("");
  }
  function applyIsolatedDraft(pid) {
    const saved = drafts[pid], input = byId("voice-blurt-input");
    if (!draftActorOk(pid, saved)) { routeSource[pid] = "default"; return; }
    const src = (saved.route_source === "user" || saved.route_source === "recovered") && isRoute(saved.route) ? saved.route_source : "default";
    routeSource[pid] = src;
    if (input) input.value = saved.prompt || "";
    if (byId("voice-turn-mode")) byId("voice-turn-mode").value = saved.mode === "work" ? "work" : "ask";
    if (byId("mob-route-route")) byId("mob-route-route").value = viewRoute(pid);
    const pVal = saved.pool || FOLLOW, poolEl = byId("mob-route-pool");
    restoringPool = pVal; setPool?.(pid, pVal);
    if (poolEl) { if (Array.from(poolEl.options || []).some(o => o.value === pVal)) poolEl.value = pVal; else { pendingRestorePool[pid] = pVal; poolEl.value = pVal; } }
    const touched = isExplicit(pid), cur = {project_id: pid, route: ui.routeValue(pid, byId("mob-route-route")?.value || ""), mode: byId("voice-turn-mode")?.value || "ask", requested_pool: pVal, prompt: input?.value || ""}, tx = findTx(cur)?.[1], lv = getLive?.().live;
    if (tx && txActorOk(pid, tx) && !tx.reconciled && !tx.route_unknown && effRoute(pid, cur.route) === tx.eff_route && (lv == null || tx.rev === lv)) setState?.(tx.key, signature(cur), touched); else setState?.("", "", touched);
  }
  function isolateProjectActor(pid, clearDom = false, dropPersisted = false) {
    if (!pid) return;
    for (const [tid, rec] of Object.entries(recMap)) if (rec?.project_id === pid) delete recMap[tid];
    delete pendingRestorePool[pid];
    shownActor[pid] = "";
    if (drafts[pid] && (dropPersisted || !drafts[pid].actor_id)) { delete drafts[pid]; routeSource[pid] = "default"; persist(); }
    if (clearDom && active === pid) clearDomDraft(pid, true);
    else clearRecoveryView(pid);
  }
  function adoptPendingTxsForProject(pid, curAid) {
    if (!pid || !curAid || identityAdopted[pid]) return false;
    identityAdopted[pid] = true;
    if (editedBeforeAuth[pid]) return false;
    let adopted = false;
    for (const tx of Object.values(pendingTxs)) {
      if (tx.project_id === pid && !tx.reconciled && tx.actor_id && tx.actor_id === curAid) adopted = adoptTxDraft(tx) || adopted;
    }
    if (adopted) persist();
    return adopted;
  }
  function syncActorIsolation(pid, actorChanged = false, singleProject = false) {
    if (!hasFullDom() || !pid) return;
    const pa = resolveProjActor(pid), curAid = (!loggedOut && pa.mode === "known") ? pa.id : "", prevAid = shownActor[pid] || "";
    const isActive = active === pid, globalSwap = !!(curAid && lastKnownActor && lastKnownActor !== curAid);
    if (globalSwap) {
      dropForeignActorState(pid, curAid); lastKnownActor = curAid; clearDomDraft(active || pid, true);
      adoptPendingTxsForProject(pid, curAid); if (isActive) { applyIsolatedDraft(pid); ui.render?.(false); } shownActor[pid] = curAid; return;
    }
    if (!curAid) { if (singleProject || !!prevAid || actorChanged) isolateProjectActor(pid, isActive && (!!prevAid || actorChanged)); return; }
    lastKnownActor = curAid;
    if (drafts[pid] && !draftActorOk(pid, drafts[pid])) { delete drafts[pid]; routeSource[pid] = "default"; persist(); }
    adoptPendingTxsForProject(pid, curAid);
    if (!isActive) { shownActor[pid] = curAid; return; }
    if (prevAid === curAid) {
      const wantPool = pendingRestorePool[pid], poolEl = byId("mob-route-pool");
      if (wantPool && poolEl && Array.from(poolEl.options || []).some(o => o.value === wantPool)) { poolEl.value = wantPool; delete pendingRestorePool[pid]; }
      shownActor[pid] = curAid; return;
    }
    if (editedBeforeAuth[pid] && !actorChanged) { editedBeforeAuth[pid] = false; shownActor[pid] = curAid; return; }
    if (manualUnverifiedEdit[pid] && !actorChanged && isActive && byId("voice-blurt-input")?.value?.trim()) { manualUnverifiedEdit[pid] = false; shownActor[pid] = curAid; return; }
    clearDomDraft(pid, true); applyIsolatedDraft(pid); ui.render?.(false); shownActor[pid] = curAid;
  }
  function handleLogout() {
    if (!hasFullDom()) return;
    loggedOut = true; logoutSyncSeq = bumpSyncSeq(); postLogoutRefresh = false; lastKnownActor = "";
    for (const m of [turnsActor, routingActor, lastTurnsActor, lastRoutingActor, shownActor, pendingRestorePool, editedBeforeAuth, manualUnverifiedEdit, drafts, routeSource]) for (const k of Object.keys(m)) delete m[k];
    try { sessionStorage.removeItem(storageKey); } catch {}
    try { sessionStorage.removeItem(legacyKey); } catch {}
    clearDomDraft(active || "", true);
  }
  window.addEventListener?.("coop:logout", handleLogout);
  window.addEventListener?.("coop:paired", () => { if (!hasFullDom()) return; loggedOut = false; postLogoutRefresh = true; lastKnownActor = ""; for (const m of [turnsActor, routingActor, lastTurnsActor, lastRoutingActor, shownActor, pendingRestorePool, editedBeforeAuth, manualUnverifiedEdit]) for (const k of Object.keys(m)) delete m[k]; clearDomDraft(active || "", true); });
  window.addEventListener?.("storage", (e) => { if (!hasFullDom() || (e?.key && e.key !== "synodx_device_token")) return; lastKnownActor = ""; for (const m of [turnsActor, routingActor, lastTurnsActor, lastRoutingActor, shownActor, pendingRestorePool, editedBeforeAuth, manualUnverifiedEdit]) for (const k of Object.keys(m)) delete m[k]; clearDomDraft(active || "", true); });
  const txActorOk = (pid, tx) => { if (!tx) return false; const pa = resolveProjActor(pid); if (pa.mode === "unverifiable") return false; if (tx.actor_id) return pa.mode === "known" && tx.actor_id === pa.id; return !isFull() && pa.mode === "legacy_anon"; };
  const freshNegOk = (pid, tx, lv) => { const ps = projSync[pid], ck = txIdKey(tx), chk = checkedTxs[ck]; if (!ps || ps.inFlight || !ps.ok || !chk || chk.seq < (unknownSeq[ck] || 0)) return false; return txActorOk(pid, tx) && chk.rev != null && lv != null && chk.rev === lv; };
  const bumpEdit = (id = active) => { if (!id) return; if (hasFullDom() && !identityAdopted[id]) editedBeforeAuth[id] = true; if (hasFullDom() && resolveProjActor(id).mode !== "known") manualUnverifiedEdit[id] = true; editSeq[id] = Math.max(editSeq[id] || 0, Number(drafts[id]?.edit_seq) || 0) + 1; for (const tx of Object.values(pendingTxs)) if (tx.project_id === id) delete rearmedRevs[txIdKey(tx)]; armedUnknown = null; armedReconciled = null; armedCrossRoute = null; };
  let txGlobalErr = false, v1ReadErr = false, v1Cleanable = false; const restoreRaw = (k, raw) => { try { if (raw === null) sessionStorage.removeItem(k); else sessionStorage.setItem(k, raw); return sessionStorage.getItem(k) === raw; } catch { return false; } };
  function applyTxRecovery(pid, label, mutateFn) { let rawV2 = null, rawV1 = null;
    try { rawV2 = sessionStorage.getItem(txStorageKey); rawV1 = sessionStorage.getItem("coop_pending_tx_v1"); } catch { setStatus("⛔ 无法读取未决事务存储，未清除原未决事务", "err"); return false; }
    const walRaw = JSON.stringify({ver: 1, project_id: pid, label, rawV2, rawV1}), scopeRaw = JSON.stringify({ver: 1, project_id: pid, label});
    try {
      sessionStorage.setItem(txWalKey, walRaw); if (sessionStorage.getItem(txWalKey) !== walRaw) throw Error();
      sessionStorage.setItem(txLockScopeKey, scopeRaw); if (sessionStorage.getItem(txLockScopeKey) !== scopeRaw) throw Error();
      sessionStorage.setItem("coop_tx_rollback_err_v1", "1"); if (sessionStorage.getItem("coop_tx_rollback_err_v1") !== "1") throw Error();
    }
    catch {
      try { sessionStorage.removeItem(txWalKey); } catch {}
      try { if (sessionStorage.getItem(txWalKey) === null) sessionStorage.removeItem("coop_tx_rollback_err_v1"); } catch {}
      try { if (sessionStorage.getItem(txWalKey) === null && sessionStorage.getItem("coop_tx_rollback_err_v1") === null) sessionStorage.removeItem(txLockScopeKey); } catch {}
      try { if (sessionStorage.getItem(txWalKey) !== null) { walLock = {pid, label, rawV2, rawV1, corrupt: false}; lockScopePid = pid; } else if (sessionStorage.getItem("coop_tx_rollback_err_v1") || sessionStorage.getItem(txLockScopeKey) !== null) { legacyRollbackLock = true; lockScopePid = pid; } }
      catch { walLock = {pid, label, rawV2, rawV1, corrupt: false}; legacyRollbackLock = true; lockScopePid = pid; }
      setStatus("⛔ 无法持久化恢复日志，未清除原未决事务，请释放存储空间后重试", "err"); return false;
    }
    const savedPending = Object.assign(Object.create(null), pendingTxs), savedCorrupt = Object.assign(Object.create(null), corruptTxs), savedV1Clean = v1Cleanable;
    const restoreMem = () => { for (const k of Object.keys(pendingTxs)) delete pendingTxs[k]; Object.assign(pendingTxs, savedPending); for (const k of Object.keys(corruptTxs)) delete corruptTxs[k]; Object.assign(corruptTxs, savedCorrupt); v1Cleanable = savedV1Clean; };
    const lockRollback = () => { walLock = {pid, label, rawV2, rawV1, corrupt: false}; legacyRollbackLock = true; lockScopePid = pid; };
    try {
      const step = mutateFn() || {};
      if (step.v1Changed) { if (step.nextV1 === null) sessionStorage.removeItem("coop_pending_tx_v1"); else sessionStorage.setItem("coop_pending_tx_v1", step.nextV1); if (sessionStorage.getItem("coop_pending_tx_v1") !== step.nextV1) throw Error(); }
      if (!persistTxs()) throw Error();
    } catch {
      restoreMem(); const okV2 = restoreRaw(txStorageKey, rawV2), okV1 = restoreRaw("coop_pending_tx_v1", rawV1); let cleared = false;
      if (okV2 && okV1) { try { sessionStorage.removeItem(txWalKey); cleared = sessionStorage.getItem(txWalKey) === null; if (cleared) { sessionStorage.removeItem("coop_tx_rollback_err_v1"); cleared = sessionStorage.getItem("coop_tx_rollback_err_v1") === null; } if (cleared) { sessionStorage.removeItem(txLockScopeKey); cleared = sessionStorage.getItem(txLockScopeKey) === null; } } catch { cleared = false; } }
      if (cleared) { setStatus("⛔ 无法保存恢复结果，未清除原未决事务，请释放存储空间后重试", "err"); return false; }
      lockRollback(); setStatus("⛔ 恢复失败且存储回滚无法确认，已锁定派发，请刷新或释放空间后点击恢复重试", "err"); return false;
    }
    try { sessionStorage.removeItem(txWalKey); if (sessionStorage.getItem(txWalKey) !== null) throw Error(); }
    catch { restoreMem(); walLock = null; legacyRollbackLock = true; lockScopePid = pid; setStatus("⛔ 恢复提交日志清理失败，已保留回滚保护并锁定派发", "err"); return false; }
    try { sessionStorage.removeItem("coop_tx_rollback_err_v1"); if (sessionStorage.getItem("coop_tx_rollback_err_v1") !== null) throw Error(); }
    catch { try { sessionStorage.setItem("coop_tx_rollback_err_v1", "1"); } catch {} restoreMem(); legacyRollbackLock = true; lockScopePid = pid; setStatus("⛔ 恢复锁定标记清理失败，已保留回滚保护并锁定派发", "err"); return false; }
    try { sessionStorage.removeItem(txLockScopeKey); if (sessionStorage.getItem(txLockScopeKey) !== null) throw Error(); }
    catch { restoreMem(); legacyRollbackLock = true; lockScopePid = pid; setStatus("⛔ 恢复锁定范围标记清理失败，已保留回滚保护并锁定派发", "err"); return false; }
    return true; }
  try { const a = JSON.parse(sessionStorage.getItem("coop_confirmed_tx_v1") || "[]"); if (Array.isArray(a)) a.filter(isIdSafe).forEach(k => confirmedKeys.add(k)); } catch {}
  function isIdSafe(v) { return typeof v === "string" && !!v.trim(); }
  const v1KeysOnDisk = () => { try { return new Set(Object.values(JSON.parse(sessionStorage.getItem("coop_pending_tx_v1") || "{}")).map(tx => tx?.key).filter(isIdSafe)); } catch { return new Set(confirmedKeys); } };
  const markConfirmed = k => { if (!isId(k)) return; confirmedKeys.delete(k); confirmedKeys.add(k); const pinned = v1KeysOnDisk(); while (confirmedKeys.size > 256) { const removable = [...confirmedKeys].find(key => !pinned.has(key)); if (!removable) break; confirmedKeys.delete(removable); }
    try { sessionStorage.setItem("coop_confirmed_tx_v1", JSON.stringify([...confirmedKeys])); } catch {} };
  let active = "", restoringPool = "", pendingRecover = null, armedTarget = "", retainedProj = "", draftsReady = false, txReady = false, clockSeq = 0, armedUnknown = null;
  const isId = v => typeof v === "string" && !!v.trim() && v.trim() === v, isRev = v => typeof v === "string" && /^[0-9a-f]{40}$/.test(v), VALID_ST = new Set(["awaiting_approval", "queued", "running", "completed", "failed", "cancelled"]);
  const isRoute = r => r === "approval_gated" || r === "direct_turn", isExplicit = id => routeSource[id] === "user" || routeSource[id] === "recovered", effRoute = (id, r) => isRoute(r) ? r : (isRoute(defaults[id]) ? defaults[id] : "direct_turn");
  const cPool = p => !p || p === FOLLOW ? FOLLOW : (p === "auto" ? "auto" : String(p).replace(/^pinned:/, "")), normPool = p => !p || p === FOLLOW ? FOLLOW : (p === "auto" ? "auto" : "pinned:" + cPool(p));
  const bodySig = p => JSON.stringify([p.project_id, effRoute(p.project_id, p.route), p.mode === "work" ? "work" : "ask", normPool(p.requested_pool), p.prompt]), savedSig = (id, s) => s ? bodySig({project_id: id, route: s.route_source === "default" ? "" : s.route, mode: s.mode, requested_pool: s.pool, prompt: s.prompt}) : "";
  const storageRecMatch = (tx, p) => tx.reconciled_reason !== "storage_failed" || (tx.mode === (p.mode === "work" ? "work" : "ask") && normPool(tx.pool) === normPool(p.requested_pool) && tx.prompt === p.prompt && (tx.edit_seq === undefined || (editSeq[p.project_id] || 0) <= Number(tx.edit_seq)));
  const findTx = p => { const sig = bodySig(p); if (pendingTxs[sig] && storageRecMatch(pendingTxs[sig], p)) return [sig, pendingTxs[sig]];
    const rec = Object.entries(pendingTxs).find(([, tx]) => tx.reconciled === true && tx.project_id === p.project_id && tx.mode === (p.mode === "work" ? "work" : "ask") && normPool(tx.pool) === normPool(p.requested_pool) && tx.prompt === p.prompt && storageRecMatch(tx, p)); if (rec) return rec;
    const unk = Object.entries(pendingTxs).find(([, tx]) => tx.route_unknown === true && tx.project_id === p.project_id && tx.mode === (p.mode === "work" ? "work" : "ask") && normPool(tx.pool) === normPool(p.requested_pool) && tx.prompt === p.prompt && storageRecMatch(tx, p)); if (unk) return unk;
    const crossUnk = Object.entries(pendingTxs).find(([, tx]) => tx.unknown === true && !tx.reconciled && tx.project_id === p.project_id && tx.mode === (p.mode === "work" ? "work" : "ask") && normPool(tx.pool) === normPool(p.requested_pool) && tx.prompt === p.prompt); if (crossUnk) return crossUnk;
    if (isExplicit(p.project_id)) return null;
    return Object.entries(pendingTxs).find(([, tx]) => tx.project_id === p.project_id && tx.route_source === "default" && tx.mode === (p.mode === "work" ? "work" : "ask") && normPool(tx.pool) === normPool(p.requested_pool) && tx.prompt === p.prompt && storageRecMatch(tx, p)) || null; };
  const viewRoute = id => { const d = drafts[id], hit = d && findTx({project_id: id, route: d.route, mode: d.mode, requested_pool: d.pool, prompt: d.prompt}); return hit && !hit[1].reconciled && !isExplicit(id) && hit[1].route_source === "default" ? (hit[1].route_unknown ? (isRoute(defaults[id]) ? defaults[id] : "approval_gated") : hit[1].eff_route) : (isExplicit(id) && isRoute(d?.route) ? d.route : (isRoute(defaults[id]) ? defaults[id] : "direct_turn")); }, stampNow = () => Date.now() * 1000 + (++clockSeq % 1000);
  const persist = () => { if (!draftsReady && !hydrateDrafts()) return false; try { const raw = JSON.stringify(drafts); sessionStorage.setItem(storageKey, raw); return sessionStorage.getItem(storageKey) === raw; } catch { return false; } }, hasTx = (s, k) => { try { return JSON.parse(sessionStorage.getItem(txStorageKey) || "{}")[s]?.key === k; } catch { return false; } };
  const readDiskDraft = pid => { try { const raw = sessionStorage.getItem(storageKey); if (raw !== null) return JSON.parse(raw)?.[pid] || null; return JSON.parse(sessionStorage.getItem(legacyKey) || "{}")?.[pid] || null; } catch { return undefined; } };
  const isStaleFailedDraft = (d, tx) => !!d && !!d.prompt && d.prompt === tx.prompt && (d.mode === "work" ? "work" : "ask") === tx.mode && normPool(d.pool) === normPool(tx.pool) && (tx.edit_seq === undefined || !d.has_seq || Number(d.edit_seq || 0) <= Number(tx.edit_seq));
  const diskDraftCleared = (pid, prompt) => { const d = readDiskDraft(pid); return d !== undefined && (!d || d.prompt !== prompt); };
  const diskStaleCleared = (pid, tx) => { const d = readDiskDraft(pid); return d !== undefined && !isStaleFailedDraft(d, tx); };
  const diskTaskCleared = (pid, prompt, mode, pool) => { const d = readDiskDraft(pid); return d !== undefined && (!d || !d.prompt?.trim() || d.prompt !== prompt || (d.mode === "work" ? "work" : "ask") !== mode || normPool(d.pool) !== normPool(pool)); };
  const validV2 = (k, tx) => !!(tx && typeof tx === "object" && !Array.isArray(tx) && tx.ver === 3 && (tx.reconciled === true ? ["storage_failed", "draft_kept"].includes(tx.reconciled_reason) : ((tx.reconciled === undefined || tx.reconciled === false) && tx.reconciled_reason === undefined)) && (tx.reconciled_turn_id === undefined || typeof tx.reconciled_turn_id === "string") && isId(tx.key) && isId(tx.project_id) && isRev(tx.rev) && typeof tx.prompt === "string" && !!tx.prompt.trim() && (tx.mode === "ask" || tx.mode === "work") && typeof tx.pool === "string" && !!tx.pool.trim() && tx.bodySig === k && (
    (!tx.route_unknown && isRoute(tx.eff_route) && (tx.route === "" || tx.route === tx.eff_route) && k === JSON.stringify([tx.project_id, tx.eff_route, tx.mode, normPool(tx.pool), tx.prompt])) ||
    (tx.route_unknown === true && tx.route === "" && tx.eff_route === "" && k === JSON.stringify([tx.project_id, "__unknown_route__", tx.mode, normPool(tx.pool), tx.prompt]))));
  const persistTxs = () => { if (!txReady || txGlobalErr) return false; try { const all = Object.assign({}, ...Object.values(corruptTxs), pendingTxs), raw = JSON.stringify(all); sessionStorage.setItem(txStorageKey, raw); const ok = sessionStorage.getItem(txStorageKey) === raw; if (ok && v1Cleanable) try { sessionStorage.removeItem("coop_pending_tx_v1"); } catch {} if (ok && confirmedKeys.size) try { sessionStorage.setItem("coop_confirmed_tx_v1", JSON.stringify([...confirmedKeys])); } catch {} if (ok) Object.keys(txPersistFailed).forEach(k => delete txPersistFailed[k]); return ok; } catch { return false; } };
  const syncConfirmedTxs = (pid, label) => { if (persistTxs()) return true; txPersistFailed[pid] = label || "未决事务"; if (active === pid) setStatus("⛔ 原请求（" + txPersistFailed[pid] + "）已在服务端确认，但本地事务存储写入失败（空间不足或不可用）；已阻止派发，请释放空间后重试", "err"); return false; };
  const adoptTxDraft = tx => { const pid = tx.project_id, cur = drafts[pid], tes = Math.max(0, Math.trunc(Number(tx.edit_seq) || 0));
    if (hasFullDom()) { const pa = resolveProjActor(pid); if (loggedOut || pa.mode !== "known" || !tx.actor_id || tx.actor_id !== pa.id) return false; }
    const sameDraft = !!cur && cur.prompt === tx.prompt && (cur.mode === "work" ? "work" : "ask") === tx.mode && normPool(cur.pool) === normPool(tx.pool) && ((cur.route_source || "default") === "default" ? tx.route_source === "default" : cur.route === tx.route);
    if (cur && (tx.ts || 0) < (cur.ts || 0)) { if (!cur.has_seq) { cur.edit_seq = editSeq[pid] = sameDraft ? tes : tes + 1; cur.has_seq = true; return true; }
      if (!sameDraft && (cur.edit_seq || 0) <= tes) { cur.edit_seq = editSeq[pid] = tes + 1; return true; } editSeq[pid] = Math.max(editSeq[pid] || 0, cur.edit_seq || 0, tes); return false; }
    const seq = Math.max(editSeq[pid] || 0, Number(cur?.edit_seq) || 0, tes), src = isRoute(tx.route) ? (tx.route_source === "recovered" ? "recovered" : "user") : "default";
    drafts[pid] = {prompt: tx.prompt, mode: tx.mode, route: src === "default" ? "" : tx.route, pool: tx.pool, route_source: src, ...(tx.actor_id ? {actor_id: tx.actor_id} : {}), ts: tx.ts || 0, edit_seq: seq, has_seq: true}; routeSource[pid] = src; editSeq[pid] = seq; setPool?.(pid, tx.pool); return true; };
  const hydrateTxs = () => { let v2 = {}, adopted = false, changed = false; txGlobalErr = false; v1ReadErr = false; v1Cleanable = false; walLock = null; legacyRollbackLock = false; lockScopePid = ""; let rawWal = null, rawLegacyLock = null, rawLockScope = null, rawV2 = null, rawV1Disk = null, override = false;
    try { rawWal = sessionStorage.getItem(txWalKey); rawLegacyLock = sessionStorage.getItem("coop_tx_rollback_err_v1"); rawLockScope = sessionStorage.getItem(txLockScopeKey); } catch { txGlobalErr = true; txReady = false; return false; }
    if (rawLockScope !== null) { try { const parsedScope = JSON.parse(rawLockScope); if (parsedScope && typeof parsedScope === "object" && !Array.isArray(parsedScope) && isId(parsedScope.project_id)) lockScopePid = parsedScope.project_id; } catch {} }
    if (rawWal !== null) { let wal = null, walValid = false;
      try { wal = JSON.parse(rawWal); walValid = !!(wal && typeof wal === "object" && !Array.isArray(wal) && wal.ver === 1 && (wal.rawV2 === null || typeof wal.rawV2 === "string") && (wal.rawV1 === null || typeof wal.rawV1 === "string")); } catch { walValid = false; }
      if (walValid) { const okV2 = restoreRaw(txStorageKey, wal.rawV2), okV1 = restoreRaw("coop_pending_tx_v1", wal.rawV1); let replayCleared = false;
        if (okV2 && okV1) { try { sessionStorage.removeItem(txWalKey); sessionStorage.removeItem("coop_tx_rollback_err_v1"); sessionStorage.removeItem(txLockScopeKey); replayCleared = sessionStorage.getItem(txWalKey) === null && sessionStorage.getItem("coop_tx_rollback_err_v1") === null && sessionStorage.getItem(txLockScopeKey) === null; } catch { replayCleared = false; } }
        if (!replayCleared) { walLock = {pid: wal.project_id || "", label: wal.label || "", rawV2: wal.rawV2, rawV1: wal.rawV1, corrupt: false}; rawV2 = wal.rawV2; rawV1Disk = wal.rawV1; override = true; if (!lockScopePid && isId(wal.project_id)) lockScopePid = wal.project_id; }
      } else { walLock = {pid: "", label: "", corrupt: true}; }
    } else if (rawLegacyLock || rawLockScope !== null) { legacyRollbackLock = true; }
    if (!override) { try { rawV2 = sessionStorage.getItem(txStorageKey); } catch { txGlobalErr = true; txReady = false; return false; } }
    try { if (rawV2 !== null) v2 = JSON.parse(rawV2); if (!v2 || typeof v2 !== "object" || Array.isArray(v2)) throw Error(); } catch { txGlobalErr = true; txReady = false; return false; }
    for (const [k, original] of Object.entries(v2)) {
      let tx = original, ns = k; if (Object.hasOwn(tx || {}, "list_checked") || Object.hasOwn(tx || {}, "rearmedRev")) changed = true; const {list_checked: _lc, rearmedRev: _rr, ...cleanTx} = tx || {}; tx = cleanTx;
      const old = tx?.eff_route === undefined && isId(tx?.key) && isId(tx?.project_id) && isRev(tx?.rev) && typeof tx?.prompt === "string" && !!tx.prompt.trim() && (tx.mode === "ask" || tx.mode === "work") && (tx.route === "" || isRoute(tx.route)) && typeof tx.pool === "string" && !!tx.pool.trim() && tx.bodySig === k && k === JSON.stringify([tx.project_id, tx.route, tx.mode, tx.pool, tx.prompt]);
      if (old) { const unknownRoute = !isRoute(tx.route), rt = unknownRoute ? "" : tx.route; ns = JSON.stringify([tx.project_id, unknownRoute ? "__unknown_route__" : rt, tx.mode, normPool(tx.pool), tx.prompt]); tx = {...tx, ver: 3, eff_route: rt, route_unknown: unknownRoute, route_source: isRoute(tx.route) ? (tx.route_source || "user") : "default", from_v1: !isRoute(tx.route), bodySig: ns}; changed = true; }
      else if (!validV2(k, tx)) { let pid = isId(tx?.project_id) ? tx.project_id : ""; if (!pid) try { const a = JSON.parse(k); if (Array.isArray(a) && isId(a[0])) pid = a[0]; } catch {} if (!pid) { txGlobalErr = true; txReady = false; return false; } (corruptTxs[pid] ||= Object.create(null))[k] = original; continue; }
      if (tx.reconciled === true) { const dp = tx.project_id, dd = drafts[dp];
        if (tx.reconciled_reason === "draft_kept") {
          if ((!dd?.prompt?.trim() || dd.prompt !== tx.prompt || (dd.mode === "work" ? "work" : "ask") !== tx.mode || normPool(dd.pool) !== normPool(tx.pool)) && (diskTaskCleared(dp, tx.prompt, tx.mode, tx.pool) || (persist() && diskTaskCleared(dp, tx.prompt, tx.mode, tx.pool)))) { markConfirmed(tx.key); delete pendingTxs[ns]; changed = true; continue; }
          pendingTxs[ns] = {...tx, unknown: true}; continue; }
        if (isStaleFailedDraft(dd, tx)) { editSeq[dp] = Math.max(editSeq[dp] || 0, Number(dd.edit_seq) || 0, Number(tx.edit_seq) || 0) + 1; dd.edit_seq = editSeq[dp]; dd.has_seq = true; dd.prompt = ""; dd.ts = stampNow();
          if (active === dp && byId("voice-blurt-input")) { byId("voice-blurt-input").value = ""; window.dispatchEvent(new CustomEvent("coop:draft-mutated")); resetKey(); } }
        if (diskStaleCleared(dp, tx) || (persist() && diskStaleCleared(dp, tx))) { markConfirmed(tx.key); delete pendingTxs[ns]; changed = true; adopted = true; continue; }
        pendingTxs[ns] = {...tx, unknown: true}; continue; }
      if (confirmedKeys.has(tx.key)) { changed = true; continue; }
      const clash = pendingTxs[ns] || Object.values(pendingTxs).find(t => t.project_id === tx.project_id && t.mode === tx.mode && normPool(t.pool) === normPool(tx.pool) && t.prompt === tx.prompt && (t.eff_route === tx.eff_route || t.route_unknown || tx.route_unknown));
      if (clash) { if (clash.key !== tx.key || clash.rev !== tx.rev) (corruptTxs[tx.project_id] ||= Object.create(null))["v2_conflict:" + k] = {...original, project_id: tx.project_id}; changed = true; continue; }
      if (!pendingTxs[ns]) { pendingTxs[ns] = {...tx, unknown: true}; adopted = adoptTxDraft(pendingTxs[ns]) || adopted; }
    }
    let rawV1 = rawV1Disk; if (!override) { try { rawV1 = sessionStorage.getItem("coop_pending_tx_v1"); } catch { v1ReadErr = true; } }
    if (!v1ReadErr && rawV1 !== null) { let v1; try { v1 = JSON.parse(rawV1); if (!v1 || typeof v1 !== "object" || Array.isArray(v1)) throw Error(); } catch { v1ReadErr = true; }
      if (!v1ReadErr) { v1Cleanable = true; for (const [vp, tx] of Object.entries(v1)) { if (isId(tx?.key) && confirmedKeys.has(tx.key)) continue; let arr = null; try { arr = JSON.parse(tx?.bodySig || "null"); } catch {}
        const pid = isId(tx?.project_id) ? tx.project_id : (isId(arr?.[0]) ? arr[0] : (isId(vp) ? vp : "")), rt = isRoute(arr?.[1]) ? arr[1] : "", md = arr?.[2] === "work" ? "work" : "ask", pl = typeof arr?.[3] === "string" && arr[3].trim() ? arr[3] : FOLLOW, prm = typeof tx?.prompt === "string" ? tx.prompt : String(arr?.[4] || ""), sig = JSON.stringify([pid, rt || "__unknown_route__", md, normPool(pl), prm]);
        if (isId(tx?.key) && isId(pid) && isRev(tx?.rev) && prm.trim()) { const existing = Object.values(pendingTxs).find(t => t.project_id === pid && t.mode === md && normPool(t.pool) === normPool(pl) && t.prompt === prm && (t.eff_route === rt || t.route_source === "default" || !rt));
          if (existing && (existing.key !== tx.key || existing.rev !== tx.rev)) { v1Cleanable = false; (corruptTxs[pid] ||= Object.create(null))["v1_conflict:" + vp] = {...tx, project_id: pid}; continue; } if (existing) continue;
          if (!pendingTxs[sig]) { pendingTxs[sig] = {ver: 3, project_id: pid, key: tx.key, bodySig: sig, rev: tx.rev, prompt: prm, mode: md, route: isRoute(arr?.[1]) ? arr[1] : "", eff_route: rt, route_unknown: !rt, route_source: isRoute(arr?.[1]) ? "user" : "default", pool: pl, actor_id: typeof tx?.actor_id === "string" ? tx.actor_id.trim() : "", compat: false, unknown: true, from_v1: true, ts: 1}; adopted = adoptTxDraft(pendingTxs[sig]) || adopted; } }
        else { v1Cleanable = false; if (isId(pid)) (corruptTxs[pid] ||= Object.create(null)); else v1ReadErr = true; } } changed = true; }
    }
    for (const tx of Object.values(pendingTxs)) unknownSeq[txIdKey(tx)] ??= 0;
    txReady = !walLock && !legacyRollbackLock; if (txReady && changed) persistTxs(); if (adopted) persist(); return true; };
  const hydrateDrafts = () => { if (draftsReady) return true;
    try { const rawV2 = sessionStorage.getItem(storageKey); if (rawV2 !== null) { const parsed = JSON.parse(rawV2); if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return false;
        let stripped = false;
        for (const [id, item] of Object.entries(parsed)) {
          const {prompt, mode, route, pool, route_source, ts} = item || {}, src = (route_source === "user" || route_source === "recovered") && isRoute(route) ? route_source : "default";
          const da = typeof item?.actor_id === "string" ? item.actor_id.trim() : "";
          if (hasFullDom() && !da) { stripped = true; continue; }
          const es = Math.max(0, Math.trunc(Number(item?.edit_seq) || 0)); editSeq[id] = Math.max(editSeq[id] || 0, es); const hasSeq = Number.isInteger(item?.edit_seq) && item.edit_seq >= 0;
          if ([prompt, mode, pool].every(v => typeof v === "string") && (!drafts[id] || (Number(ts) || 0) >= (drafts[id].ts || 0))) { drafts[id] = {prompt, mode, route: src === "default" ? "" : route, pool, route_source: src, ...(da ? {actor_id: da} : {}), ts: Number(ts) || 0, edit_seq: editSeq[id], has_seq: hasSeq}; if (!hasFullDom()) { routeSource[id] = src; setPool?.(id, pool); } }
        } draftsReady = true; if (stripped) persist(); return true; }
    } catch { return false; } draftsReady = true;
    if (hasFullDom()) return true;
    try { for (const [id, item] of Object.entries(JSON.parse(sessionStorage.getItem(legacyKey) || "{}"))) { const {prompt, mode, pool} = item || {}; if ([prompt, mode, pool].every(v => typeof v === "string") && !drafts[id]) { drafts[id] = {prompt, mode, route: "", pool, route_source: "default", ts: 0, has_seq: false}; routeSource[id] = "default"; setPool?.(id, pool); } } if (Object.keys(drafts).length) persist(); } catch {}
    return true; };
  const inspectTxsReadonly = () => {
    let rawWal = null, rawLegacy = null, rawScope = null, rawV2 = null;
    try { rawWal = sessionStorage.getItem(txWalKey); rawLegacy = sessionStorage.getItem("coop_tx_rollback_err_v1"); rawScope = sessionStorage.getItem(txLockScopeKey); rawV2 = sessionStorage.getItem(txStorageKey); }
    catch { return {ok: false, walLocked: false, corruptByPid: Object.create(null), txs: []}; }
    let v2 = {};
    if (rawV2 !== null) { try { v2 = JSON.parse(rawV2); if (!v2 || typeof v2 !== "object" || Array.isArray(v2)) return {ok: false, walLocked: false, corruptByPid: Object.create(null), txs: []}; } catch { return {ok: false, walLocked: false, corruptByPid: Object.create(null), txs: []}; } }
    const corruptByPid = Object.create(null), txs = [];
    for (const [k, tx] of Object.entries(v2)) {
      if (!validV2(k, tx)) { let pid = isId(tx?.project_id) ? tx.project_id : ""; if (!pid) try { const a = JSON.parse(k); if (Array.isArray(a) && isId(a[0])) pid = a[0]; } catch {} if (pid) corruptByPid[pid] = true; continue; }
      txs.push(tx);
    }
    return {ok: true, walLocked: !!(walLock || legacyRollbackLock || rawWal !== null || rawLegacy || rawScope !== null), corruptByPid, txs};
  };
  hydrateDrafts(); hydrateTxs();
  function showCorruptCleanup(pid) {
    setStatus("⛔ 该项目存在损坏事务，请核对列表后恢复", "err");
    const btn = document.createElement("button"); btn.type = "button"; btn.className = "mob-clear-corrupt-tx";
    btn.dataset.project = pid; btn.textContent = "已核对列表并清除损坏事务";
    if (!byId("mob-route-status")?.querySelector(".mob-clear-corrupt-tx")) byId("mob-route-status")?.appendChild(btn);
  }
  function showUnattributedCleanup(pid, tx) {
    const msg = "⛔ 历史未决事务（" + tx.key + "）缺少原操作者身份，已阻止使用原幂等键重发；请先核对下方列表确认未创建后，点击恢复按钮换新键";
    setStatus(msg, "err");
    const sp = document.createElement("span"); sp.textContent = msg + " ";
    const b = document.createElement("button"); b.type = "button"; b.className = "mob-clear-unattributed-tx";
    b.dataset.project = pid; b.dataset.key = tx.key; b.dataset.rev = tx.rev; b.textContent = "已核对列表并放弃无身份旧事务";
    byId("mob-route-status")?.replaceChildren(sp, b);
    if (!projSync[pid]?.inFlight) window.dispatchEvent(new CustomEvent("coop:turns-updated"));
  }
  function showRollbackLock(pid) {
    if (!projSync[pid]?.inFlight) window.dispatchEvent(new CustomEvent("coop:turns-updated"));
    const msg = "⛔ 未决事务存储回滚锁定尚未解除，请先等待当前项目回合列表同步核实后点击受控恢复"; setStatus(msg, "err");
    const sp = document.createElement("span"); sp.textContent = msg + " ";
    const btn = document.createElement("button"); btn.type = "button"; btn.className = "mob-recover-tx-lock";
    btn.dataset.project = pid; btn.textContent = "核验服务端列表并恢复事务存储";
    byId("mob-route-status")?.replaceChildren(sp, btn);
  }
  ui.getVerifiedActor = (pid) => {
    const targetPid = typeof pid === "string" ? pid.trim() : "";
    if (!targetPid) return {actor_id: "", actor_verifiable: false};
    const pa = resolveProjActor(targetPid);
    if (hasFullDom()) {
      if (loggedOut || pa.mode !== "known" || !pa.id) return {actor_id: "", actor_verifiable: false};
      return {actor_id: pa.id, actor_verifiable: true};
    }
    if (pa.mode === "known" && pa.id) return {actor_id: pa.id, actor_verifiable: true};
    if (pa.mode === "legacy_anon") return {actor_id: "__legacy_anon__", actor_verifiable: true};
    return {actor_id: "", actor_verifiable: false};
  };
  ui.previewEmpty = (payload) => {
    const snap = inspectTxsReadonly();
    if (!snap.ok) { setStatus("⛔ 本地会话存储不可用或未决事务状态不可核验，已阻止派发", "err"); return false; }
    const pid = payload?.project_id || active || "";
    if (corruptTxs[pid] || snap.corruptByPid[pid]) { showCorruptCleanup(pid); return false; }
    if (snap.walLocked) { showRollbackLock(pid); return false; }
    if (txPersistFailed[pid]) {
      setStatus("⛔ 原请求（" + txPersistFailed[pid] + "）已在服务端确认，但本地事务存储写入失败（空间不足或不可用）；已阻止派发，请释放空间后重试", "err"); return false;
    }
    const poolTxs = pendingTxs && Object.keys(pendingTxs).length ? Object.values(pendingTxs) : snap.txs;
    const recTx = poolTxs.find(t => t.project_id === pid && t.reconciled);
    if (recTx) {
      setStatus("⛔ 该草稿对应的任务（" + (recTx.reconciled_turn_id || recTx.key) + "）已在服务端创建，本地草稿存储异常未能清除，请修改或清空内容", "err"); return false;
    }
    const hit = poolTxs.find(tx => tx.project_id === pid && !tx.reconciled && !tx.actor_id);
    if (hit && (isFull() || resolveProjActor(pid).mode === "known")) { showUnattributedCleanup(pid, hit); return false; }
    setStatus("请先输入任务内容", "err"); return false;
  };
  ui.routeValue = (id, domRoute) => { const d = id === active ? {mode: byId("voice-turn-mode")?.value, pool: byId("mob-route-pool")?.value || drafts[id]?.pool, prompt: byId("voice-blurt-input")?.value} : drafts[id], hit = d && findTx({project_id: id, route: "", mode: d.mode, requested_pool: d.pool, prompt: d.prompt}); if (hit && !hit[1].reconciled && !isExplicit(id) && hit[1].route_source === "default") return hit[1].route_unknown ? (isRoute(defaults[id]) ? defaults[id] : "") : hit[1].eff_route; return isExplicit(id) && isRoute(domRoute) ? domRoute : (isRoute(defaults[id]) ? defaults[id] : ""); };
  ui.onEdit = () => bumpEdit(); ui.editSeq = id => editSeq[id] || 0;
  ui.expectedActor = pid => { hydrateTxs(); const cur = draft(pid), tx = cur && findTx(cur)?.[1]; if (tx && !tx.reconciled && tx.actor_id) return tx.actor_id; const pa = resolveProjActor(pid); return pa.mode === "known" ? pa.id : ""; };
  ui.touchRoute = () => { bumpEdit(); pendingRecover = null; armedTarget = ""; if (active) { routeSource[active] = "user"; ui.save(); } };
  ui.recovered = (id, r) => { pendingRecover = null; armedTarget = ""; if (!id) return; bumpEdit(id); const rt = isRoute(r) ? r : "approval_gated"; active = id; routeSource[id] = "recovered"; if (byId("mob-route-route")) byId("mob-route-route").value = rt; ui.save(); }; ui.abortRecover = (warn) => { const had = !!pendingRecover || warn; pendingRecover = null; armedTarget = ""; if (had && warn) setStatus("草稿参数已修改，已取消审批恢复并保留恢复入口", "err"); };
  ui.loaded = (id, serverRoute, liveRev, routingPayload) => {
    if (!id) return; if (hasFullDom() && loggedOut && !postLogoutRefresh) return;
    let routingChanged = false;
    if (routingPayload && typeof routingPayload === "object" && (Object.hasOwn(routingPayload, "actor_id") || Object.hasOwn(routingPayload, "actor_verifiable"))) {
      const prevRid = routingActor[id]?.mode === "known" ? routingActor[id].id : "", raid = typeof routingPayload.actor_id === "string" ? routingPayload.actor_id.trim() : "";
      routingActor[id] = (!raid || routingPayload.actor_verifiable === false) ? {mode: "unverifiable", id: ""} : {mode: "known", id: raid};
      const nextRid = routingActor[id].mode === "known" ? routingActor[id].id : "";
      routingChanged = (!!prevRid && prevRid !== nextRid) || (!!nextRid && !!lastRoutingActor[id] && lastRoutingActor[id] !== nextRid);
      if (nextRid) lastRoutingActor[id] = nextRid;
      if (loggedOut && postLogoutRefresh && routingActor[id].mode === "known") loggedOut = false;
    }
    retainedProj = ""; hydrateTxs(); const revDrift = liveRev != null && lastLiveRev[id] != null && lastLiveRev[id] !== liveRev;
    const driftChecked = revDrift && Object.values(pendingTxs).some(tx => tx.unknown && !tx.reconciled && tx.project_id === id && checkedTxs[txIdKey(tx)]);
    if (liveRev != null) { if (revDrift) invalidateProjChecks(id); lastLiveRev[id] = liveRev; } if (isRoute(serverRoute)) defaults[id] = serverRoute;
    syncActorIsolation(id, routingChanged);
    if (driftChecked && active === id && isRev(liveRev)) { const bound = findTx(draft())?.[1]; if (bound && !bound.reconciled && bound.rev !== liveRev && byId("voice-blurt-input")?.value === bound.prompt) isolateProjectActor(id, true, true); }
    if (active === id) { const cur = draft(), hit = findTx(cur), tx = hit?.[1], touched = isExplicit(id); if (tx && !tx.reconciled && tx.route_source === "default" && !touched) cur.route = tx.eff_route; if (tx && txActorOk(id, tx) && !tx.reconciled && !tx.route_unknown && effRoute(id, cur.route) === tx.eff_route && liveRev != null && tx.rev === liveRev) setState?.(tx.key, signature(cur), touched); else setState?.("", "", touched); } };
  ui.guardTx = (payload, liveRev, override) => { if (!hydrateTxs()) { setStatus("⛔ 本地会话存储不可用或未决事务状态不可核验，已阻止派发", "err"); return false; }
    if (walLock || legacyRollbackLock) { showRollbackLock(payload.project_id); return false; }
    if (liveRev != null && lastLiveRev[payload.project_id] != null && lastLiveRev[payload.project_id] !== liveRev) { invalidateProjChecks(payload.project_id); lastLiveRev[payload.project_id] = liveRev; }
    if (txPersistFailed[payload.project_id]) { if (!syncConfirmedTxs(payload.project_id, txPersistFailed[payload.project_id])) return false; setStatus("", ""); } const hit = findTx(payload), tx = hit?.[1], touched = isExplicit(payload.project_id); let sig = hit?.[0];
    if (corruptTxs[payload.project_id]) { showCorruptCleanup(payload.project_id); return false; }
    if (tx && !tx.reconciled && !txActorOk(payload.project_id, tx)) {
      if (tx.actor_id && resolveProjActor(payload.project_id).mode === "known") { setStatus("⛔ 当前操作者与原未决事务操作者不一致，已阻止派发", "err"); return false; }
      if (!tx.actor_id && (isFull() || resolveProjActor(payload.project_id).mode === "known")) { showUnattributedCleanup(payload.project_id, tx); return false; }
      if (!projSync[payload.project_id]?.inFlight) window.dispatchEvent(new CustomEvent("coop:turns-updated"));
      setStatus("⛔ 当前操作者身份不可核验或未决事务（" + tx.key + "）尚未完成当前项目列表对账核实，已阻止派发", "err"); return false; }
    if (tx && tx.unknown && !tx.reconciled && projSync[payload.project_id]?.inFlight) { setStatus("⛔ 未决事务（" + tx.key + "）正在同步当前操作者与回合列表，请待对账返回后重试", "err"); return false; }
    if (!tx && resolveProjActor(payload.project_id).mode === "unverifiable") { if (!projSync[payload.project_id]?.inFlight) window.dispatchEvent(new CustomEvent("coop:turns-updated"));
      setStatus("⛔ 当前操作者身份尚未核验（回合列表未就绪或读取失败），已阻止首次派发；请待刷新恢复后重试", "err"); return false; }
    const recEntry = tx?.reconciled && storageRecMatch(tx, payload) ? [sig, tx] : Object.entries(pendingTxs).find(([, t]) => t.reconciled && t.project_id === payload.project_id && t.prompt === payload.prompt && storageRecMatch(t, payload) && (t.reconciled_reason !== "draft_kept" || (t.mode === (payload.mode === "work" ? "work" : "ask") && normPool(t.pool) === normPool(payload.requested_pool))));
    if (recEntry) { const [rSig, recTx] = recEntry;
      if (recTx.reconciled_reason === "draft_kept") { const finalRt = effRoute(payload.project_id, payload.route), routeEl = byId("mob-route-route");
        if (!override && routeEl && ((shownRoutes[payload.project_id] && shownRoutes[payload.project_id] !== finalRt) || routeEl.value !== finalRt)) { routeEl.value = finalRt; ui.render(false); setStatus("⚠️ 有效路由已更新为 " + finalRt + "，请确认按钮状态后再次点击提交", "err"); return false; }
        const curSeq = editSeq[payload.project_id] || 0, okArm = armedReconciled && armedReconciled.pid === payload.project_id && armedReconciled.key === recTx.key && armedReconciled.seq === curSeq && armedReconciled.route === finalRt;
        if (!okArm) { armedReconciled = {pid: payload.project_id, key: recTx.key, seq: curSeq, route: finalRt}; setStatus("⚠️ 原请求（" + (recTx.reconciled_turn_id || recTx.key) + "）已在服务端创建，已拦截换键重发；若确认要另建全新任务请再次点击提交", "err"); return false; }
        armedReconciled = null; markConfirmed(recTx.key); delete pendingTxs[rSig]; if (!persistTxs()) { pendingTxs[rSig] = recTx; setStatus("⛔ 本地会话存储不可用或容量已满，无法更新幂等保护，已阻止派发", "err"); return false; } resetKey(); return true; }
      setStatus("⛔ 该草稿对应的任务（" + (recTx.reconciled_turn_id || recTx.key) + "）已在服务端创建，本地草稿存储异常未能清除，请修改或清空内容", "err"); return false;
    }
    if (v1ReadErr && !tx) { setStatus("⛔ 旧事务读取失败，无法安全创建新派发", "err"); return false; }
    if (tx?.route_unknown) { const pid = payload.project_id, curRt = touched && isRoute(payload.route) ? payload.route : defaults[pid];
      if (!isRoute(curRt)) { setStatus("⛔ 历史未决事务原有效路由未知且当前默认路由未就绪，已阻止派发", "err"); return false; }
      window.dispatchEvent(new CustomEvent("coop:turns-updated"));
      if (pendingTxs[sig] !== tx) return false;
      const curSeq = editSeq[pid] || 0, isArmed = armedUnknown && armedUnknown.project_id === pid && armedUnknown.key === tx.key && armedUnknown.route === curRt && armedUnknown.editSeq === curSeq;
      if (!isArmed) { armedUnknown = {project_id: pid, key: tx.key, route: curRt, editSeq: curSeq};
        if (byId("mob-route-route")) byId("mob-route-route").value = curRt; ui.render(false); setStatus("⚠️ 历史未决事务缺少原有效路由：请先核对下方列表未重复执行，再次点击将按当前默认路由（" + curRt + "）使用原幂等键重试", "err"); return false;
      }
      armedUnknown = null; const newSig = JSON.stringify([tx.project_id, curRt, tx.mode, normPool(tx.pool), tx.prompt]);
      if (pendingTxs[newSig] && pendingTxs[newSig] !== tx) { setStatus("⛔ 存在同签名未决事务冲突，请先核对下方列表", "err"); return false; }
      delete pendingTxs[sig]; tx.eff_route = curRt; tx.route = touched ? curRt : ""; tx.route_source = touched ? routeSource[pid] : "default"; tx.route_unknown = false; tx.bodySig = newSig; pendingTxs[newSig] = tx; sig = newSig;
      if (!persistTxs()) { setStatus("⛔ 本地会话存储不可用或容量已满，无法更新幂等保护，已阻止派发", "err"); return false; } payload.route = curRt;
    }
    if (tx && !tx.reconciled && !tx.route_unknown && tx.unknown && (touched || tx.route_source !== "default") && effRoute(payload.project_id, payload.route) !== tx.eff_route) { const pid = payload.project_id, wantRt = effRoute(pid, payload.route), curSeq = editSeq[pid] || 0;
      if (!freshNegOk(pid, tx, liveRev)) { armedCrossRoute = null; delete rearmedRevs[txIdKey(tx)]; if (!projSync[pid]?.inFlight) window.dispatchEvent(new CustomEvent("coop:turns-updated")); if (pendingTxs[sig] !== tx) return false; setStatus("⛔ 存在原路由（" + tx.eff_route + "）未决事务（" + tx.key + "）尚未完成列表对账核实，已阻止换路由重发；请等待列表刷新", "err"); return false; }
      if (pendingTxs[sig] !== tx) return false; const okCross = armedCrossRoute && armedCrossRoute.pid === pid && armedCrossRoute.key === tx.key && armedCrossRoute.route === wantRt && armedCrossRoute.seq === curSeq;
      if (!okCross) { armedCrossRoute = {pid, key: tx.key, route: wantRt, seq: curSeq}; setStatus("⚠️ 原路由（" + tx.eff_route + "）未决事务（" + tx.key + "）未在列表出现；再次点击将按新路由创建全新请求", "err"); return false; }
      armedCrossRoute = null; delete pendingTxs[sig]; if (!persistTxs()) { pendingTxs[sig] = tx; setStatus("⛔ 本地会话存储不可用或容量已满，无法更新幂等保护，已阻止派发", "err"); return false; } resetKey(); return true; }
    if (tx && !touched && tx.route_source === "default") payload.route = tx.eff_route;
    const finalRt = effRoute(payload.project_id, payload.route), routeEl = byId("mob-route-route");
    if (!override && routeEl && ((shownRoutes[payload.project_id] && shownRoutes[payload.project_id] !== finalRt) || routeEl.value !== finalRt)) {
      routeEl.value = finalRt; ui.render(false); setStatus("⚠️ 有效路由已更新为 " + finalRt + "，请确认按钮状态后再次点击提交", "err"); return false;
    }
    if (!tx) return true;
    if (tx.rev === liveRev) { setState?.(tx.key, signature(payload), touched); return true; }
    if (tx.unknown && !tx.reconciled && tx.rev !== liveRev && !freshNegOk(payload.project_id, tx, liveRev)) { delete rearmedRevs[txIdKey(tx)]; if (!projSync[payload.project_id]?.inFlight) window.dispatchEvent(new CustomEvent("coop:turns-updated")); if (pendingTxs[sig] !== tx) return false; setStatus("⛔ 实时版本已变（" + tx.rev + " → " + liveRev + "），但未决事务（" + tx.key + "）尚未完成当前项目列表对账核实，已阻止换新幂等键重发", "err"); return false; }
    if (rearmedRevs[txIdKey(tx)] !== liveRev) { rearmedRevs[txIdKey(tx)] = liveRev; setStatus("⚠️ 未确认提交期间实时版本已变（" + tx.rev + " → " + liveRev + "），请先核对下方列表未重复执行后再次点击提交以换新幂等键", "err"); return false; }
    delete pendingTxs[sig]; if (!persistTxs()) { pendingTxs[sig] = tx; setStatus("⛔ 本地会话存储不可用或容量已满，无法更新幂等保护，已阻止派发", "err"); return false; }
    resetKey(); return true;
  };
  ui.beginTx = (payload, txKey, _sig, liveRev, compat) => { if (!hydrateTxs()) { setStatus("⛔ 本地会话存储不可用或未决事务状态不可核验，已阻止派发", "err"); return false; } const pa = resolveProjActor(payload.project_id); if (pa.mode === "unverifiable") return false;
    const ck = JSON.stringify([payload.project_id, txKey, liveRev]); delete checkedTxs[ck]; delete rearmedRevs[ck]; unknownSeq[ck] = bumpSyncSeq(); const sig = bodySig(payload), prev = pendingTxs[sig], effRt = effRoute(payload.project_id, payload.route), src = isExplicit(payload.project_id) ? routeSource[payload.project_id] : "default";
    if (prev && prev.key === txKey && !prev.actor_id && (isFull() || pa.mode === "known")) return false;
    pendingTxs[sig] = {ver: 3, project_id: payload.project_id, key: txKey, bodySig: sig, rev: liveRev, prompt: payload.prompt, mode: payload.mode === "work" ? "work" : "ask", route: src === "default" ? "" : (isRoute(payload.route) ? payload.route : ""), eff_route: effRt, route_source: src, pool: payload.requested_pool || FOLLOW, actor_id: prev?.key === txKey && prev?.actor_id ? prev.actor_id : (pa.mode === "known" ? pa.id : ""), compat: !!compat, edit_seq: editSeq[payload.project_id] || 0, unknown: !!(prev && prev.key === txKey && prev.unknown), ts: stampNow()};
    if (persistTxs() || hasTx(sig, txKey)) return true;
    if (prev) pendingTxs[sig] = prev; else delete pendingTxs[sig]; setStatus("⛔ 本地会话存储不可用或容量已满，无法持久化幂等保护，已阻止派发", "err"); return false; };
  ui.endTx = (payload, txKey, outcome) => { if (confirmedKeys.has(txKey)) return; const sig = bodySig(payload), tx = pendingTxs[sig]; if (!tx || tx.key !== txKey) return;
    const actorMatches = !hasFullDom() || (!loggedOut && (!tx.actor_id || resolveProjActor(payload.project_id).id === tx.actor_id));
    if (tx.reconciled) { if (!syncConfirmedTxs(payload.project_id, tx.reconciled_turn_id || tx.key)) return; if (actorMatches && active === payload.project_id && tx.reconciled_reason === "draft_kept" && drafts[payload.project_id]?.prompt?.trim()) setStatus("✅ 原未决事务（" + (tx.reconciled_turn_id || tx.key) + "）已在服务端完成对账；已取消保键重试，如需另建全新任务请修改内容或再次确认", "ok"); return; }
    if (outcome === "confirmed") { markConfirmed(tx.key); delete pendingTxs[sig]; syncConfirmedTxs(payload.project_id, tx.reconciled_turn_id || tx.key); return; }
    if (outcome === "rejected" && !tx.unknown) { delete pendingTxs[sig]; persistTxs(); return; } if (outcome === "unknown") { tx.unknown = true; const ck = txIdKey(tx); delete checkedTxs[ck]; delete rearmedRevs[ck]; unknownSeq[ck] = bumpSyncSeq(); persistTxs();
      if (active === payload.project_id && (isFull() || resolveProjActor(payload.project_id).mode !== "legacy_anon") && turnsActor[payload.project_id]?.mode !== "known" && byId("voice-blurt-input")?.value === tx.prompt) { isolateProjectActor(payload.project_id, true, true); setStatus("⚠️ 响应超时且回合列表身份尚未核验：已清空绑定旧输入并保留原幂等键待对账，请核实后重新键入", "err"); window.dispatchEvent(new CustomEvent("coop:turns-updated")); return; } }
    window.dispatchEvent(new CustomEvent("coop:turns-updated")); if (!actorMatches) return;
    if (outcome === "rejected" && tx.unknown && active === payload.project_id && !byId("mob-route-status")?.textContent?.startsWith("⛔")) setStatus("⚠️ 前置校验暂未通过：因前次提交结果未知，已保留原幂等键待恢复后对账重试", "err");
    else if (outcome === "unknown" && active === payload.project_id && !byId("mob-route-status")?.textContent?.includes("已保留原幂等键")) setStatus("⚠️ 响应超时或状态未知：已保留原幂等键与草稿，请安全重试", "err"); };
  ui.save = (fromTx = false) => { if (!active) return;
    const domRoute = byId("mob-route-route")?.value || "", {prompt, mode, requested_pool} = draft(active), src = isExplicit(active) ? routeSource[active] : "default", poolVal = restoringPool || requested_pool || drafts[active]?.pool || FOLLOW;
    if (hasFullDom()) {
      const pa = resolveProjActor(active);
      if (loggedOut || pa.mode !== "known" || !pa.id) return;
      if (shownActor[active] && shownActor[active] !== pa.id) return;
      shownActor[active] = pa.id;
      drafts[active] = {prompt, mode, route: src === "default" ? "" : domRoute, pool: poolVal, route_source: src, actor_id: pa.id, ts: stampNow(), edit_seq: editSeq[active] || 0, has_seq: true};
    } else {
      drafts[active] = {prompt, mode, route: src === "default" ? "" : domRoute, pool: poolVal, route_source: src, ts: stampNow(), edit_seq: editSeq[active] || 0, has_seq: true};
    }
    setPool?.(active, poolVal);
    if (!persist() && (!fromTx || !byId("mob-route-status")?.classList?.contains?.("err"))) setStatus("⚠️ 草稿未能保存到本地会话存储（空间不足或已禁用）", "err"); };
  ui.restore = (id) => { ui.save(); hydrateDrafts(); hydrateTxs(); active = id; armedReconciled = null; armedTarget = ""; armedUnknown = null; armedCrossRoute = null; if (pendingRecover && pendingRecover.project_id !== id) pendingRecover = null;
    const saved = drafts[id], okDraft = draftActorOk(id, saved), input = byId("voice-blurt-input");
    if (input) input.readOnly = false;
    if (!okDraft) {
      if (input) input.value = "";
      if (byId("voice-turn-mode")) byId("voice-turn-mode").value = "ask";
      if (byId("mob-route-route")) byId("mob-route-route").value = isRoute(defaults[id]) ? defaults[id] : "direct_turn";
      restoringPool = FOLLOW; setPool?.(id, restoringPool);
      if (byId("mob-route-pool")) byId("mob-route-pool").value = restoringPool;
      clearPreviewAndAttachments(); clearRecoveryView(id); shownActor[id] = ""; setState?.("", "", false);
      if (txPersistFailed[id]) setStatus("⛔ 原请求（" + txPersistFailed[id] + "）已在服务端确认，但本地事务存储写入失败（空间不足或不可用）；已阻止派发，请释放空间后重试", "err");
      return false;
    }
    if (hasFullDom() && saved) routeSource[id] = (saved.route_source === "user" || saved.route_source === "recovered") && isRoute(saved.route) ? saved.route_source : "default";
    const touched = isExplicit(id);
    if (input) input.value = saved?.prompt || ""; if (byId("voice-turn-mode")) byId("voice-turn-mode").value = saved?.mode === "work" ? "work" : "ask"; if (byId("mob-route-route")) byId("mob-route-route").value = viewRoute(id);
    restoringPool = saved?.pool || FOLLOW; setPool?.(id, restoringPool); if (byId("mob-route-pool")) byId("mob-route-pool").value = restoringPool;
    if (hasFullDom()) { const pa = resolveProjActor(id); shownActor[id] = pa.mode === "known" ? pa.id : ""; }
    const cur = {project_id: id, route: ui.routeValue(id, byId("mob-route-route").value), mode: byId("voice-turn-mode").value || "ask", requested_pool: restoringPool, prompt: input.value}, tx = findTx(cur)?.[1], lv = getLive?.().live; delete rearmedRevs[txIdKey(tx)];
    if (tx && txActorOk(id, tx) && !tx.reconciled && !tx.route_unknown && effRoute(id, cur.route) === tx.eff_route && (lv == null || tx.rev === lv)) setState?.(tx.key, signature(cur), touched); else setState?.("", "", touched);
    if (txPersistFailed[id]) setStatus("⛔ 原请求（" + txPersistFailed[id] + "）已在服务端确认，但本地事务存储写入失败（空间不足或不可用）；已阻止派发，请释放空间后重试", "err"); return touched; };
  ui.retain = (previous, selected) => { if (previous && previous !== selected) retainedProj = previous;
    const keep = retainedProj && retainedProj !== selected ? retainedProj : ""; if (keep) ui.restore(keep);
    if (byId("voice-blurt-input")) byId("voice-blurt-input").readOnly = true; active = ""; return keep ? "。仅展示原项目（" + keep + "）的只读草稿" : ""; };
  hook.pendingKeys = pid => Object.values(pendingTxs).filter(tx => tx.unknown && !tx.reconciled && (!pid || tx.project_id === pid)).map(tx => tx.key);
  const origSync = hook.syncTurns, okApprovalFlag = (flag, route) => flag === undefined || (typeof flag === "boolean" && flag === (route === "approval_gated"));
  const matchTx = (t, tx, topRoute) => {
    const expRt = tx.eff_route || effRoute(tx.project_id, tx.route), srvRt = isRoute(t.route) ? t.route : (isRoute(topRoute) ? topRoute : "");
    const routeOk = tx.route_unknown ? (t.route !== undefined || topRoute !== undefined ? isRoute(srvRt) && (t.route === undefined || t.route === srvRt) && (topRoute === undefined || topRoute === srvRt) && okApprovalFlag(t.approval_required, srvRt) : (t.approval_required === undefined || typeof t.approval_required === "boolean")) : (topRoute === undefined || topRoute === expRt) && (t.route === undefined || t.route === expRt) && okApprovalFlag(t.approval_required, expRt);
    return routeOk && (t.prompt === undefined || t.prompt === tx.prompt) && (t.mode === undefined || t.mode === tx.mode) && (t.revision === undefined || t.revision === tx.rev) && (t.expected_revision === undefined || t.expected_revision === tx.rev) && (t.requested_pool === undefined || cPool(t.requested_pool) === cPool(tx.pool));
  };
  const sameSavedAsTx = (pid, saved, tx, fallbackPayload) => !!saved &&
    (saved.route_source || "default") === (tx ? tx.route_source : (isExplicit(pid) ? routeSource[pid] : "default")) &&
    (saved.route_source === "default" ? "" : saved.route) === (tx ? tx.route : (isExplicit(pid) ? fallbackPayload.route : "")) &&
    (saved.mode === "work" ? "work" : "ask") === (tx ? tx.mode : (fallbackPayload.mode === "work" ? "work" : "ask")) &&
    normPool(saved.pool) === normPool(tx ? tx.pool : fallbackPayload.requested_pool) && saved.prompt === (tx ? tx.prompt : fallbackPayload.prompt);
  const clearReconciledDraft = (pid, sig, tx, turnId, canClearDom, meta = {}) => {
    const saved = drafts[pid], fallback = tx || meta.payload || {}, targetPrompt = tx ? tx.prompt : (fallback.prompt || ""), targetMode = tx ? tx.mode : (fallback.mode === "work" ? "work" : "ask"), targetPool = normPool(tx ? tx.pool : fallback.requested_pool);
    const sameTask = saved?.prompt?.trim() && saved.prompt === targetPrompt && (saved.mode === "work" ? "work" : "ask") === targetMode && normPool(saved.pool) === targetPool;
    if (tx?.reconciled === true) { if (tx.reconciled_reason === "draft_kept") { if (!sameTask && (diskTaskCleared(pid, targetPrompt, targetMode, targetPool) || (persist() && diskTaskCleared(pid, targetPrompt, targetMode, targetPool)))) { markConfirmed(tx.key); delete pendingTxs[sig]; syncConfirmedTxs(pid, turnId || tx?.key || sig); return "cleared"; } pendingTxs[sig] = tx; syncConfirmedTxs(pid, turnId || tx?.key || sig); return "latched_kept"; }
      if (isStaleFailedDraft(saved, tx)) { editSeq[pid] = Math.max(editSeq[pid] || 0, Number(saved.edit_seq) || 0, Number(tx.edit_seq) || 0) + 1; saved.edit_seq = editSeq[pid]; saved.has_seq = true; saved.prompt = ""; saved.ts = stampNow();
        if (canClearDom && byId("voice-blurt-input")) { byId("voice-blurt-input").value = ""; window.dispatchEvent(new CustomEvent("coop:draft-mutated")); resetKey(); } }
      if (diskStaleCleared(pid, tx) || (persist() && diskStaleCleared(pid, tx))) { markConfirmed(tx.key); delete pendingTxs[sig]; syncConfirmedTxs(pid, turnId || tx?.key || sig); return "cleared"; }
      tx.reconciled = true; tx.reconciled_reason = "storage_failed"; pendingTxs[sig] = tx; syncConfirmedTxs(pid, turnId || tx?.key || sig); return "latched"; }
    const expectedSeq = tx ? (tx.edit_seq ?? meta.startSeq) : meta.startSeq, sameSeq = expectedSeq === undefined || (editSeq[pid] || 0) === expectedSeq;
    if (sameSeq && sameSavedAsTx(pid, saved, tx, fallback) && !(meta.compat && meta.status === "awaiting_approval")) {
      editSeq[pid] = Math.max(editSeq[pid] || 0, Number(tx?.edit_seq) || 0) + 1; saved.edit_seq = editSeq[pid]; saved.has_seq = true; saved.prompt = ""; saved.ts = stampNow(); armedReconciled = null;
      if (persist() && diskDraftCleared(pid, targetPrompt)) { if (tx) { markConfirmed(tx.key); delete pendingTxs[sig]; syncConfirmedTxs(pid, turnId || tx?.key || sig); } if (canClearDom && byId("voice-blurt-input")) { byId("voice-blurt-input").value = ""; window.dispatchEvent(new CustomEvent("coop:draft-mutated")); resetKey(); } return "cleared"; }
      const lt = tx || {ver: 3, project_id: pid, key: turnId || sig, rev: isRev(meta.rev) ? meta.rev : "0".repeat(40), prompt: targetPrompt, mode: targetMode, route: "", eff_route: effRoute(pid, fallback.route), route_source: "default", pool: fallback.requested_pool || FOLLOW, edit_seq: Number(expectedSeq ?? 0), bodySig: sig};
      lt.reconciled = true; lt.reconciled_reason = "storage_failed"; lt.reconciled_turn_id = turnId || tx?.key || sig; pendingTxs[sig] = lt; syncConfirmedTxs(pid, turnId || tx?.key || sig);
      if (canClearDom && byId("voice-blurt-input")) { byId("voice-blurt-input").value = ""; window.dispatchEvent(new CustomEvent("coop:draft-mutated")); resetKey(); } if (!txPersistFailed[pid]) setStatus("⚠️ 原请求已创建，但本地草稿清理未落盘；刷新后将继续拦截重复提交", "err"); return "latched";
    }
    if ((tx?.unknown || meta.fromSync) && sameTask) {
      tx.reconciled = true; tx.reconciled_reason = "draft_kept"; tx.reconciled_turn_id = turnId || tx.key || sig; pendingTxs[sig] = tx; syncConfirmedTxs(pid, turnId || tx?.key || sig); armedReconciled = null; return "kept"; }
    if (sameTask) { armedReconciled = null; return "kept"; }
    if (!(diskTaskCleared(pid, targetPrompt, targetMode, targetPool) || (persist() && diskTaskCleared(pid, targetPrompt, targetMode, targetPool)))) {
      const lt = tx || {ver: 3, project_id: pid, key: turnId || sig, rev: isRev(meta.rev) ? meta.rev : "0".repeat(40), prompt: targetPrompt, mode: targetMode, route: "", eff_route: effRoute(pid, fallback.route), route_source: "default", pool: fallback.requested_pool || FOLLOW, edit_seq: Number(expectedSeq ?? 0), bodySig: sig};
      lt.reconciled = true; lt.reconciled_reason = "draft_kept"; lt.reconciled_turn_id = turnId || tx?.key || sig; pendingTxs[sig] = lt; syncConfirmedTxs(pid, turnId || tx?.key || sig); armedReconciled = null; return "latched_kept"; }
    if (tx) { markConfirmed(tx.key); delete pendingTxs[sig]; syncConfirmedTxs(pid, turnId || tx?.key || sig); } return "edited";
  };
  ui.sent = (sentPayload, turn, compatibility, topRoute, startEditSeq) => {
    const {project_id, prompt, mode, route} = sentPayload, sig = bodySig(sentPayload), tx = pendingTxs[sig];
    if (!turn || turn.error != null || !isId(turn.turn_id) || typeof turn.status !== "string" || !VALID_ST.has(turn.status) || !isId(turn.project_id) || turn.project_id !== project_id || !isId(turn.idempotency_key)) return;
    if (tx ? (tx.key !== turn.idempotency_key || !matchTx(turn, tx, topRoute)) : !matchTx(turn, {project_id, prompt, mode: mode === "work" ? "work" : "ask", route, eff_route: effRoute(project_id, route), pool: sentPayload.requested_pool, rev: turn.revision ?? turn.expected_revision}, topRoute)) return;
    if (tx && armedUnknown && armedUnknown.key === tx.key) armedUnknown = null;
    const actorMatches = !hasFullDom() || (!loggedOut && (!tx?.actor_id || resolveProjActor(project_id).id === tx.actor_id));
    const domMatch = actorMatches && active === project_id && sameSavedAsTx(project_id, {prompt: draft(project_id).prompt, mode: draft(project_id).mode, pool: draft(project_id).requested_pool, route_source: isExplicit(project_id) ? routeSource[project_id] : "default", route: isExplicit(project_id) ? byId("mob-route-route").value : ""}, tx, sentPayload);
    const res = clearReconciledDraft(project_id, sig, tx, turn.turn_id, domMatch, {compat: compatibility, status: turn.status, startSeq: startEditSeq, payload: sentPayload, rev: turn.revision ?? turn.expected_revision});
    if (actorMatches && res === "kept" && !txPersistFailed[project_id] && active === project_id && drafts[project_id]?.prompt?.trim()) setStatus("✅ 原未决事务（" + turn.turn_id + "）已在服务端完成对账；已取消保键重试，如需另建全新任务请修改内容或再次确认", "ok");
  };
  const clearRecoverArm = () => { pendingRecover = null; armedTarget = ""; cancelRecover?.(); }, labelRecoveries = () => {
    const host = byId("mob-route-recovery"); if (!host || host.hidden) return; let first = null; try { first = JSON.parse(host.dataset?.payload || "null"); } catch {}
    for (const btn of host.querySelectorAll?.(".mob-route-recover") || []) {
      if (btn.disabled) continue;
      const rec = recMap[btn.dataset?.turn || btn.getAttribute?.("data-turn") || ""] || first; if (rec?.project_id) btn.textContent = "重新发起审批 · " + rec.project_id; } };
  hook.syncTurns = function (turns, syncMeta) {
    if (turns && typeof turns === "object" && !Array.isArray(turns) && (turns.ok === false || turns.error != null)) return false; hydrateTxs();
    const list = (Array.isArray(turns) ? turns : (turns?.turns || turns?.items || [])).filter(t => t && typeof t === "object" && t.error == null && isId(t.turn_id) && typeof t.status === "string" && VALID_ST.has(t.status));
    const hasMetaActor = !!(syncMeta && (Object.hasOwn(syncMeta, "actor_id") || Object.hasOwn(syncMeta, "actor_unverifiable"))), aid = typeof syncMeta?.actor_id === "string" ? syncMeta.actor_id.trim() : "", legacyActor = syncMeta?.actor_unverifiable === false && !aid, actorBad = !!syncMeta?.actor_unverifiable || (hasMetaActor && !aid && !legacyActor);
    if (hasFullDom() && loggedOut) {
      if (syncMeta?.sync_seq && syncMeta.sync_seq < logoutSyncSeq) return false;
      if (syncMeta && isId(syncMeta.project_id) && !actorBad && aid && (syncMeta.sync_seq || 0) >= logoutSyncSeq) loggedOut = false;
      else return false;
    }
    if (syncMeta && isId(syncMeta.project_id)) {
      pwaSyncSeen = true;
      const pid = syncMeta.project_id, prevTid = turnsActor[pid]?.mode === "known" ? turnsActor[pid].id : "";
      turnsActor[pid] = actorBad || (isFull() && !aid) ? {mode: "unverifiable", id: ""} : (aid ? {mode: "known", id: aid} : {mode: "legacy_anon", id: ""});
      const nextTid = turnsActor[pid].mode === "known" ? turnsActor[pid].id : "";
      const turnsChanged = (!!prevTid && prevTid !== nextTid) || (!!nextTid && !!lastTurnsActor[pid] && lastTurnsActor[pid] !== nextTid);
      if (nextTid) lastTurnsActor[pid] = nextTid;
      syncActorIsolation(pid, turnsChanged);
    }
    const allowedTurns = [];
    for (const t of list) {
      const klLookup = syncMeta?.key_lookup, klVal = klLookup && typeof klLookup === "object" && isId(t.idempotency_key) ? klLookup[t.idempotency_key] : undefined, strictActor = hasMetaActor && (isFull() || !legacyActor), ra = String(t.created_actor_id || t.actor_id || "").trim(), aidEff = aid || (!hasMetaActor && isId(t.project_id) && resolveProjActor(t.project_id).mode === "known" ? resolveProjActor(t.project_id).id : ""), turnActorOk = !actorBad && (ra ? (!!aidEff && ra === aidEff) : (!hasMetaActor || legacyActor || !!aidEff));
      if (!t._unverifiedPid && isId(t.project_id)) {
        const allowRec = !hasFullDom() || (!loggedOut && resolveProjActor(t.project_id).mode === "known" && turnActorOk);
        const recodable = t.error_code === "approval_expired" || t.error_code === "approval_binding_drifted";
        const sameProj = !active || t.project_id === active || (syncMeta && isId(syncMeta.project_id) && t.project_id === syncMeta.project_id);
        if (allowRec) { recMap[t.turn_id] = {project_id: t.project_id, actor_id: ra || aidEff, prompt: String(t.prompt || ""), mode: String(t.mode || "ask"), route: String(t.route || "approval_gated"), requested_pool: String(t.requested_pool ?? t.preferred_pool ?? FOLLOW)}; allowedTurns.push(t); }
        else if (recodable && sameProj && resolveProjActor(t.project_id).mode !== "known") { recMap[t.turn_id] = {project_id: t.project_id, actor_id: "", prompt: ""}; allowedTurns.push(Object.assign({}, t, {prompt: ""})); }
      }
      if (!t._unverifiedPid && isId(t.idempotency_key) && isId(t.project_id)) for (const [k, tx] of Object.entries(pendingTxs)) if (tx.project_id === t.project_id && tx.key === t.idempotency_key && klVal !== "unverifiable" && turnActorOk && (strictActor ? (!!ra && !!aidEff && !!tx.actor_id && ra === aidEff && tx.actor_id === aidEff) : (tx.actor_id ? (!ra || ra === tx.actor_id) : !ra)) && matchTx(t, tx)) {
        const pid = tx.project_id; if (armedUnknown && armedUnknown.key === tx.key) armedUnknown = null;
        const res = clearReconciledDraft(pid, k, tx, t.turn_id, active === pid, {compat: tx.compat, status: t.status, fromSync: true}), keptHold = (res === "kept" || res === "latched_kept") && active === pid && drafts[pid]?.prompt?.trim();
        if (!txPersistFailed[pid]) { if ((res === "cleared" || (res === "edited" && !byId("voice-blurt-input")?.value?.trim())) && active === pid) setStatus("✅ 已对账确认原请求已创建（" + t.turn_id + "）", "ok"); else if (keptHold) setStatus("✅ 原未决事务（" + t.turn_id + "）已在服务端完成对账；已取消保键重试，如需另建全新任务请修改内容或再次确认", "ok"); }
      }
    }
    if (syncMeta && typeof syncMeta === "object" && syncMeta.fresh === true && isId(syncMeta.project_id)) { projSync[syncMeta.project_id] = {inFlight: false, ok: !syncMeta.unreadable && !actorBad, seq: syncMeta.sync_seq || 0, complete: syncMeta.complete === true && !syncMeta.truncated, keyLookup: syncMeta.key_lookup && typeof syncMeta.key_lookup === "object" ? syncMeta.key_lookup : null};
      const pid = syncMeta.project_id, byTurn = new Map(list.filter(t => !t._unverifiedPid && t.project_id === pid).map(t => [t.turn_id, t]));
      for (const t of byTurn.values()) if (t.status !== "awaiting_approval" && isId(t.approval_digest)) staleApprovals.add(approvalDigestKey(pid, t.turn_id, t.approval_digest));
      for (const tx of Object.values(pendingTxs)) if (tx.unknown && !tx.reconciled && tx.project_id === syncMeta.project_id && (syncMeta.sync_seq || 0) >= (unknownSeq[txIdKey(tx)] || 0)) {
      const ck = txIdKey(tx), kl = syncMeta.key_lookup, hasK = !!(kl && typeof kl === "object" && Object.hasOwn(kl, tx.key)), val = hasK ? kl[tx.key] : undefined;
      const okActor = !actorBad && (tx.actor_id ? (!hasMetaActor || (!!aid && tx.actor_id === aid)) : (!hasMetaActor || legacyActor)), okAbsent = okActor && !syncMeta.unreadable && ((hasK && val === null) || (!hasK && syncMeta.complete === true && !syncMeta.truncated));
      if (okAbsent) { checkedTxs[ck] = {seq: syncMeta.sync_seq || 0, rev: lastLiveRev[tx.project_id] ?? getLive?.().live ?? null}; } else { delete checkedTxs[ck]; delete rearmedRevs[ck]; }
    } }
    if (Object.keys(txPersistFailed).length && persistTxs() && /^⛔.*本地事务存储写入失败/.test(byId("mob-route-status")?.textContent || "")) setStatus("", "");
    const out = (!syncMeta || !isId(syncMeta.project_id) || !active || syncMeta.project_id === active) ? origSync.call(this, allowedTurns) : undefined;
    if (hasFullDom()) {
      const recPid = (syncMeta && isId(syncMeta.project_id) ? syncMeta.project_id : active) || "";
      const recPa = recPid ? resolveProjActor(recPid) : {mode: "unverifiable", id: ""};
      const recodable = t => t && (t.error_code === "approval_expired" || t.error_code === "approval_binding_drifted");
      const keepRec = recPa.mode === "known" && allowedTurns.some(t => recodable(t) && (!String(t.created_actor_id || t.actor_id || "").trim() || String(t.created_actor_id || t.actor_id || "").trim() === recPa.id));
      const foreignKnown = recPa.mode === "known" && !loggedOut && !!recPa.id && Object.values(recMap).some(r => r && (!recPid || r.project_id === recPid) && r.actor_id && r.actor_id !== recPa.id);
      if (!keepRec) {
        if (foreignKnown || loggedOut) clearApprovalRecoveryCard(recPid);
        else hook.disableRecoveries?.(!recPid || active === recPid ? "" : recPid);
      }
    }
    labelRecoveries(); return out; };
  function v1EntryMatches(vp, vt, pid, tKey, tSig, tRev) {
    let arr = null; try { arr = JSON.parse(vt?.bodySig || "null"); } catch {}
    const owner = isId(vt?.project_id) ? vt.project_id : (isId(arr?.[0]) ? arr[0] : (isId(vp) ? vp : "")), rt = isRoute(arr?.[1]) ? arr[1] : "", md = arr?.[2] === "work" ? "work" : "ask";
    const pl = typeof arr?.[3] === "string" && arr[3].trim() ? arr[3] : FOLLOW, prm = typeof vt?.prompt === "string" ? vt.prompt : String(arr?.[4] || "");
    const sigOk = !tSig || JSON.stringify([owner, rt || "__unknown_route__", md, normPool(pl), prm]) === tSig;
    return !vt?.actor_id && vt?.key === tKey && vt?.rev === tRev && owner === pid && sigOk;
  }
  function clearUnattributedTx(btn) {
    const pid = btn?.dataset?.project || "", tKey = btn?.dataset?.key || "", tRev = btn?.dataset?.rev || "";
    if (!isId(pid) || !isId(tKey) || !isRev(tRev)) { setStatus("⛔ 恢复目标事务标识不完整，请刷新后重试", "err"); return; }
    const hit = Object.entries(pendingTxs).find(([, tx]) => !tx.actor_id && tx.project_id === pid && tx.key === tKey && tx.rev === tRev);
    const tSig = hit?.[0] || "", target = hit?.[1];
    const matchPending = !!(target && !target.actor_id && target.project_id === pid && target.key === tKey && target.bodySig === tSig && target.rev === tRev);
    let rawV1Check = null, parsedV1 = null, v1Changed = false, nextV1 = null;
    try { rawV1Check = sessionStorage.getItem("coop_pending_tx_v1"); } catch { setStatus("⛔ 无法读取未决事务存储，未清除原未决事务", "err"); return; }
    if (rawV1Check !== null) {
      try { parsedV1 = JSON.parse(rawV1Check); if (!parsedV1 || typeof parsedV1 !== "object" || Array.isArray(parsedV1)) throw Error(); } catch { setStatus("⛔ 无法读取旧事务存储，未清除原未决事务", "err"); return; }
      for (const [k, vt] of Object.entries(parsedV1)) if (v1EntryMatches(k, vt, pid, tKey, tSig, tRev)) { delete parsedV1[k]; v1Changed = true; }
      nextV1 = Object.keys(parsedV1).length ? JSON.stringify(parsedV1) : null; }
    if (!matchPending && !v1Changed) { setStatus("⛔ 未找到待清除的目标无身份事务，请刷新后重试", "err"); return; }
    const savedV1Clean = v1Cleanable, ok = applyTxRecovery(pid, tKey, () => { v1Cleanable = false; if (matchPending) delete pendingTxs[tSig]; return {v1Changed, nextV1}; }); if (!ok) return;
    v1Cleanable = savedV1Clean && nextV1 === null; if (v1Cleanable && rawV1Check !== null) { try { sessionStorage.removeItem("coop_pending_tx_v1"); } catch {} }
    resetKey(); setStatus("已清除无身份旧事务（" + tKey + "）并换新幂等键，请确认后重新提交", "ok"); }
  function clearCorruptTx(btn) {
    const pid = btn?.dataset?.project || ""; if (!isId(pid)) { setStatus("⛔ 恢复目标项目标识不完整，请刷新后重试", "err"); return; }
    let rawV1 = null, v1Changed = false, nextV1 = null;
    try { rawV1 = sessionStorage.getItem("coop_pending_tx_v1"); } catch { setStatus("⛔ 无法读取未决事务存储，未清除原损坏事务，请重试", "err"); return; }
    if (rawV1 !== null) {
      try { const v = JSON.parse(rawV1); if (!v || typeof v !== "object" || Array.isArray(v)) throw Error();
        for (const [k, tx] of Object.entries(v)) { let a = null; try { a = JSON.parse(tx?.bodySig || "null"); } catch {} const owner = isId(tx?.project_id) ? tx.project_id : (isId(a?.[0]) ? a[0] : k); if (owner === pid) { delete v[k]; v1Changed = true; } }
        nextV1 = Object.keys(v).length ? JSON.stringify(v) : null;
      } catch { setStatus("⛔ 无法读取未决事务存储，未清除原损坏事务，请重试", "err"); return; }
    }
    const ok = applyTxRecovery(pid, "corrupt", () => { delete corruptTxs[pid]; return {v1Changed, nextV1}; }); if (!ok) return;
    resetKey(); setStatus("已清除该项目损坏事务，请重新提交", ""); }
  function recoverTxLock(pid) { pid = pid || active || ""; const ps = projSync[pid], targetPid = (walLock && isId(walLock.pid)) ? walLock.pid : lockScopePid;
    if (targetPid && pid !== targetPid) { setStatus("⛔ 回滚锁定归属项目 [" + targetPid + "]，不可在项目 [" + pid + "] 解除，请切回 [" + targetPid + "] 核对列表后恢复", "err"); return; }
    if (!ps || ps.inFlight || !ps.ok || resolveProjActor(pid).mode === "unverifiable") { window.dispatchEvent(new CustomEvent("coop:turns-updated")); setStatus("⛔ 尚未完成服务端回合列表与操作者身份核验，暂不可解除回滚锁定，请待列表同步后重试", "err"); return; }
    if (walLock && !walLock.corrupt) {
      const okV2 = restoreRaw(txStorageKey, walLock.rawV2), okV1 = restoreRaw("coop_pending_tx_v1", walLock.rawV1); let cleared = false;
      if (okV2 && okV1) { try { sessionStorage.removeItem(txWalKey); sessionStorage.removeItem("coop_tx_rollback_err_v1"); sessionStorage.removeItem(txLockScopeKey); cleared = sessionStorage.getItem(txWalKey) === null && sessionStorage.getItem("coop_tx_rollback_err_v1") === null && sessionStorage.getItem(txLockScopeKey) === null; } catch { cleared = false; } }
      if (!cleared) { setStatus("⛔ 无法从恢复日志完整还原未决事务存储，仍保持回滚锁定，请释放存储空间后重试", "err"); return; }
      hydrateTxs(); setStatus("✅ 已从恢复日志完整还原未决事务存储，请核对下方列表后继续", "ok"); return; }
    if (legacyRollbackLock || walLock?.corrupt) {
      const requiredPids = [...new Set([pid, targetPid, ...Object.values(pendingTxs).map(t => t.project_id), ...Object.keys(corruptTxs)].filter(isId))];
      for (const rp of requiredPids) { const rps = projSync[rp];
        if (!rps || rps.inFlight || !rps.ok || resolveProjActor(rp).mode === "unverifiable") { if (rp === pid) window.dispatchEvent(new CustomEvent("coop:turns-updated")); setStatus("⛔ 项目 [" + rp + "] 尚未完成服务端回合列表与操作者身份核验，暂不可解除回滚锁定", "err"); return; }
        if (rps.complete !== true) { setStatus("⛔ 项目 [" + rp + "] 服务端历史回合列表已截断且缺少完整对账证据，暂不可解除回滚锁定", "err"); return; }
      }
      let rawCur = null, rawV1Cur = null, healthy = false; try { rawCur = sessionStorage.getItem(txStorageKey); rawV1Cur = sessionStorage.getItem("coop_pending_tx_v1"); healthy = restoreRaw(txStorageKey, rawCur) && restoreRaw("coop_pending_tx_v1", rawV1Cur); } catch { healthy = false; }
      if (healthy) { try { sessionStorage.setItem("coop_tx_write_probe_v1", "1"); healthy = sessionStorage.getItem("coop_tx_write_probe_v1") === "1"; if (healthy) sessionStorage.removeItem("coop_tx_write_probe_v1"); healthy = healthy && sessionStorage.getItem("coop_tx_write_probe_v1") === null; } catch { healthy = false; } }
      if (!healthy) { setStatus("⛔ 存储写入回读校验失败，仍保持回滚锁定，请释放存储空间后重试", "err"); return; }
      let cleared = false; try { sessionStorage.removeItem(txWalKey); sessionStorage.removeItem("coop_tx_rollback_err_v1"); sessionStorage.removeItem(txLockScopeKey); cleared = sessionStorage.getItem(txWalKey) === null && sessionStorage.getItem("coop_tx_rollback_err_v1") === null && sessionStorage.getItem(txLockScopeKey) === null; } catch { cleared = false; } if (!cleared) { setStatus("⛔ 回滚锁定标记清理失败，请释放存储空间后重试", "err"); return; }
      hydrateTxs(); setStatus("✅ 已完成服务端列表对账与存储校验并解除回滚锁定，请核对后继续", "ok"); return; }
    hydrateTxs(); }
  document.addEventListener?.("click", (event) => {
    if (event.target?.closest?.("#btn-mobile-logout")) { handleLogout(); return; }
    const lockBtn = event.target?.closest?.(".mob-recover-tx-lock"); if (lockBtn) { recoverTxLock(lockBtn.dataset?.project || ""); return; }
    const unc = event.target?.closest?.(".mob-clear-unattributed-tx"); if (unc) { clearUnattributedTx(unc); return; }
    const clear = event.target?.closest?.(".mob-clear-corrupt-tx"); if (clear) { clearCorruptTx(clear); return; }
    if (event.target?.closest?.(".mob-keep-draft")) { event.preventDefault?.(); clearRecoverArm(); setStatus("已取消恢复，保留现有草稿", ""); return; }
    const btn = event.target?.closest?.(".mob-route-recover"); if (!btn) return;
    ui.save(); const tid = String(btn.dataset?.turn || btn.getAttribute?.("data-turn") || "");
    let fb = null; try { fb = JSON.parse(byId("mob-route-recovery")?.dataset?.payload || "null"); } catch {}
    const rec = Object.assign({}, fb, recMap[tid]), targetProj = String(rec.project_id || active), recPrompt = String(rec.prompt || ""), recMode = String(rec.mode || "ask"), recPool = String(rec.requested_pool || FOLLOW), recRoute = String(rec.route || "approval_gated");
    if (hasFullDom()) { const pa = resolveProjActor(targetProj); if (loggedOut || pa.mode !== "known" || (rec.actor_id && rec.actor_id !== pa.id)) { event.stopImmediatePropagation?.(); event.stopPropagation?.(); event.preventDefault?.(); clearRecoveryView(targetProj); return; } }
    const cur = drafts[targetProj], curPrompt = cur?.prompt || "", curMode = cur?.mode || "ask", curPool = cur?.pool || FOLLOW, curSrc = cur?.route_source || "default", curRoute = viewRoute(targetProj);
    const hasDraft = !!(cur && (curPrompt.trim() || curMode !== "ask" || curPool !== FOLLOW || curSrc !== "default")), diffs = [];
    if (curPrompt !== recPrompt) diffs.push("内容"); if (curMode !== recMode) diffs.push("模式(" + curMode + "→" + recMode + ")");
    if (curPool !== recPool) diffs.push("源池(" + curPool + "→" + recPool + ")"); if (curRoute !== recRoute || curSrc === "default") diffs.push("路由(" + curRoute + "→" + recRoute + ")");
    const conflict = hasDraft && diffs.length > 0, activeDraft = !!(active && active !== targetProj && drafts[active]?.prompt?.trim());
    if ((conflict || activeDraft) && armedTarget !== tid) {
      event.stopImmediatePropagation?.(); event.stopPropagation?.(); event.preventDefault?.(); armedTarget = tid; pendingRecover = null;
      setStatus(conflict ? "恢复 [" + targetProj + "] " + tid + " 将替换现有草稿的" + diffs.join("、") + "；再次点击「重新发起审批」确认覆盖" : "即将切换至 [" + targetProj + "] 恢复 " + tid + "（[" + active + "] 草稿已保存）；再次点击确认", "err");
      const keep = document.createElement?.("button"); if (keep) { keep.type = "button"; keep.className = "mob-keep-draft"; keep.textContent = "保留现有草稿"; byId("mob-route-status")?.appendChild?.(keep); }
      return;
    }
    armedTarget = ""; armRecover?.(tid); pendingRecover = {tid, project_id: targetProj, route: recRoute};
  }, true);
  ui.render = (busy) => { const lv = getLive ? getLive() : {}, routeEl = byId("mob-route-route"), st = getState ? getState() : {};
    if (active && !isExplicit(active) && !lv.loading && routeEl && (routeEl.value !== viewRoute(active) || st.routeTouched)) { routeEl.value = viewRoute(active); setState?.(st.key || "", st.payloadSig || "", false); }
    labelRecoveries(); const {mode, requested_pool} = draft(), shownRoute = routeEl?.value || viewRoute(active), gated = shownRoute === "approval_gated";
    if (active) shownRoutes[active] = shownRoute; byId("mob-route-adv-summary").textContent = (gated || requested_pool !== FOLLOW ? "🟠 " : "") + "⚙️ 路由与源池";
    byId("btn-voice-submit-help").textContent = busy ? "提交中…" : gated ? "提交审批" : mode === "work" ? "🚀 提交任务" : "发送问题"; };
  hook.approveTurn = async function approveTurn(params) {
    const {project_id, turn_id, action, approval_digest} = params && typeof params === "object" ? params : {};
    const id = JSON.stringify([project_id, turn_id]), digestKey = approvalDigestKey(project_id, turn_id, approval_digest);
    if (approving.has(id)) return false;
    if (!["allow_once", "allow_session", "deny"].includes(action) || !isId(project_id) || !isId(turn_id) || !isId(approval_digest)) { setStatus("审批操作或审批凭据无效，请刷新", "err"); return false; }
    const buttons = Array.from(document.querySelectorAll?.("[data-approve-action]") || []).filter(n => n.dataset.project === project_id && n.dataset.turn === turn_id);
    if (staleApprovals.has(digestKey)) {
      buttons.forEach(n => n.disabled = true);
      const msg = "[" + project_id + "] " + turn_id + " · 审批摘要已失效或结果未知，旧摘要不可重发，正在刷新待办";
      const feedback = buttons[0]?.closest?.(".mob-approval-card")?.querySelector("[role=status]"); if (feedback) feedback.textContent = msg;
      setStatus(msg, "err"); window.dispatchEvent(new CustomEvent("coop:turns-updated")); return false;
    }
    approving.add(id); buttons.forEach(n => n.disabled = true);
    try { const result = await approve({project_id, turn_id, action, approval_digest}), rt = result?.turn;
      const grantOk = action !== "allow_session" || (typeof rt?.session_grant_id === "string" && SESSION_GRANT_RE.test(rt.session_grant_id));
      const okDecision = rt?.approval_action === action && grantOk && typeof rt?.status === "string" && (action === "deny" ? rt.status === "cancelled" : ["queued", "running", "completed", "failed"].includes(rt.status));
      if (result?.ok !== true || result.error != null || !rt || rt.error != null || !isId(rt.turn_id) || rt.turn_id !== turn_id || !isId(rt.project_id) || rt.project_id !== project_id || !isId(rt.approval_digest) || rt.approval_digest !== approval_digest || !okDecision) throw Object.assign(new Error("invalid_approval_response"), {code: "invalid_approval_response"});
      const label = action === "allow_once" ? " 已允许一次" : (action === "allow_session" ? " 已允许本会话（" + rt.session_grant_id + "）" : " 已拒绝");
      const message = "[" + project_id + "] " + turn_id + label; setStatus(message, "ok"); window.__coopToast?.(message, "ok"); window.dispatchEvent(new CustomEvent("coop:turns-updated")); return true;
    } catch (error) {
      const is409 = error?.status === 409;
      const unk = error?.code === "network_error" || error?.code === "invalid_response_body" || error?.code === "invalid_approval_response" || /^invalid_(?:response_body|approval_response)$/.test(error?.message || "") || error?.status >= 500 || error?.status === 408;
      if (is409 || unk) { staleApprovals.add(digestKey); window.dispatchEvent(new CustomEvent("coop:turns-updated")); }
      const kind = is409 ? "审批状态冲突（旧摘要不可重发，已刷新待办）" : (unk ? "审批结果未知（旧摘要不可重发，正在同步）" : "审批失败");
      const message = ["[" + project_id + "] " + turn_id, kind, error.status, error.message, error.reason].filter(Boolean).join(" · ");
      const feedback = buttons[0]?.closest?.(".mob-approval-card")?.querySelector("[role=status]"); if (feedback) feedback.textContent = message;
      setStatus(message, "err"); if (!is409 && !unk) buttons.forEach(n => n.disabled = false); return false;
    } finally { approving.delete(id); } };
  ui.takePool = () => { const value = restoringPool; restoringPool = ""; return value; };
}"""

def get_mobile_ergonomics_client_js() -> str:
    """在路由客户端之后装配分项目草稿、提交文案和一键审批。"""
    return _MOBILE_ERGONOMICS_JS.strip("\n")

def _embed_session_manager_in_mobile() -> str:
    """Return the mobile pane with its session subview already embedded."""
    return render_mobile_sync_pane_html().strip('\n')


def _assemble_dashboard_page(page_route: str = '/') -> str:
    """Fill the shell with panes, combined styles, and both client scripts."""
    page = _PAGE.replace('__SIMPLE_TOGGLE__', render_simple_mode_toggle_html()).replace(
        '__SIMPLE_BANNER__', render_simple_safety_banner_html()).replace('__SIMPLE_PANE__', render_simple_mode_pane_html())
    center = render_control_center_panel_html().replace('__SCHEDULER_ROUTING_CARD__', render_scheduler_routing_card_html())
    page = page.replace('__CONTROL_CENTER__', center.strip('\n')).replace('__MOBILE__', _embed_session_manager_in_mobile())
    page = page.replace('__TRACE_PANE__', render_trace_timeline_pane_html()).replace(
        '__PLAN_REVIEW_PANE__', render_plan_review_pane_html())
    style = '\n'.join((get_mobile_pwa_css(), get_dashboard_css(), get_control_center_css(), get_simple_mode_css(),
                       _FLOW_SUBTABS_CSS, get_editorial_shell_css()))
    script = '\n'.join((_render_subpath_prefix_js(page_route=page_route), get_client_core_js(), get_dashboard_client_js(), get_mobile_pwa_client_js(),
                        get_control_center_client_js(), get_simple_mode_client_js(), get_scheduler_routing_client_js(),
                        get_mobile_routing_client_js(), get_mobile_ergonomics_client_js(),
                        get_trace_timeline_client_js(), get_session_manager_client_js(),
                        get_plan_review_client_js(), get_scheduler_app_client_js(),
                        get_plugins_and_import_client_js(), _SHELL_JS))
    return page.replace('__STYLE__', style).replace('__SCRIPT__', script)

def render_dashboard_html(session_token: str | None, project_id: str = 'synodx', *, include_session_token: bool = True, page_route: str = '/') -> str:
    """Return the interactive multi-swimlane dashboard document."""
    # Expose the loopback write token only for an explicit local shell.
    token = escape(session_token, quote=True) if include_session_token and session_token else ''
    title = escape(project_id, quote=True)
    return _assemble_dashboard_page(page_route=page_route).replace('__TOKEN__', token).replace('__PROJECT__', title)

_STATIC_ASSET_MIMES = {
    '.js': 'application/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.woff2': 'font/woff2',
    '.png': 'image/png',
    '.json': 'application/json; charset=utf-8',
}
_TOKEN_META_RE = re.compile(r'<meta\s+name="coop-session-token"[^>]*>', re.IGNORECASE)
_PROJECT_META_RE = re.compile(r'<meta\s+name="coop-project-name"[^>]*>', re.IGNORECASE)
_TITLE_RE = re.compile(r'<title>.*?</title>', re.IGNORECASE | re.DOTALL)
_HEAD_OPEN_RE = re.compile(r'(<head\b[^>]*>)', re.IGNORECASE)

def dashboard_static_dir() -> Path:
    """Return the packaged offline static dashboard directory."""
    return Path(__file__).resolve().parent / 'dashboard_static'

def _inject_head(html: str, tag: str, meta_re: re.Pattern | None = None) -> str:
    """Insert or replace a head tag without interpreting replacement escapes."""
    if meta_re is not None and meta_re.search(html):
        return meta_re.sub(lambda _m: tag, html, count=1)
    return _HEAD_OPEN_RE.sub(lambda m: m.group(1) + tag, html, count=1)

def render_next_dashboard_html(session_token: str | None, project_name: str = 'synodx', *, include_session_token: bool = True, static_dir: Path | None = None, page_route: str = '/') -> str | None:
    """Return the built offline SPA document, or None when no static build exists."""
    try:
        html = ((static_dir or dashboard_static_dir()) / 'index.html').read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    token = escape(session_token, quote=True) if include_session_token and session_token else ''
    title = escape(project_name or 'synodx', quote=True)
    html = _inject_head(html, f'<meta name="coop-session-token" content="{token}">', _TOKEN_META_RE)
    html = _inject_head(html, f'<meta name="coop-project-name" content="{title}">', _PROJECT_META_RE)
    title_tag = f'<title>{title} · SynodX</title>'
    html = _TITLE_RE.sub(lambda _m: title_tag, html, count=1) if _TITLE_RE.search(html) else _inject_head(html, title_tag)
    shim = '<script>' + _render_subpath_prefix_js(page_route=page_route) + '</script>'
    idx = html.find('<script type="module"')
    if idx < 0:
        head_close = re.search(r'</head>', html, re.IGNORECASE)
        idx = head_close.start() if head_close else -1
    return html[:idx] + shim + html[idx:] if idx >= 0 else html + shim

def read_dashboard_static_asset(rel_path: str, *, static_dir: Path | None = None) -> tuple[bytes, str] | None:
    """Read an allowlisted static asset, returning (bytes, mime) or None."""
    decoded = unquote(rel_path)
    if not decoded or '\x00' in decoded or '\\' in decoded or decoded.startswith('/'):
        return None
    segments = decoded.split('/')
    if any(seg in ('', '.', '..') for seg in segments):
        return None
    mime = _STATIC_ASSET_MIMES.get(Path(decoded).suffix.lower())
    if mime is None:
        return None
    try:
        assets_root = ((static_dir or dashboard_static_dir()) / 'assets').resolve(strict=True)
        resolved = (assets_root / decoded).resolve(strict=True)
        resolved.relative_to(assets_root)
        if not resolved.is_file():
            return None
        return resolved.read_bytes(), mime
    except (ValueError, OSError):
        return None
