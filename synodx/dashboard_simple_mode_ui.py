"""Simple-mode topbar toggle, three-column pane, styles and client script."""
from .dashboard_preset_ui import (
    get_preset_ui_client_js,
    get_preset_ui_css,
    render_preset_drawer_html,
    render_preset_trigger_html,
)

_CSS = """\
body.ui-simple [data-expert-only] { display: none !important; }
#simple-safety-alerts { margin: 12px var(--gutter) 0; overflow-wrap: anywhere; }
#simple-safety-alerts[data-empty="1"] { display: none !important; }
.simple-safety-banner h2 { font-size: 14px; margin: 0; }
.simple-safety-banner p { margin: 2px 0; }
.simple-mode-note { margin: 6px 0 10px; color: var(--warning-text); }
.simple-safety-alert, .simple-safety-banner, .simple-model-chip {
  background: var(--warning-bg); color: var(--warning-text); border: 1px solid var(--warning-border);
}
.simple-safety-banner, .simple-safety-alert { border-radius: 8px; padding: 10px 12px; }
.simple-safety-alert { margin-top: 8px; }
.simple-safety-alert .simple-alert-title { font-weight: 600; }
.simple-safety-banner .muted, .simple-alert-label { color: var(--warning-text); }
.simple-alert-label { font-size: 12px; }
.simple-columns { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-top: 10px; }
.simple-column { background: rgba(148, 163, 184, 0.12); border-radius: 10px; padding: 10px 12px; }
.simple-column h2 { font-size: 14px; margin: 0 0 6px; }
.simple-row { border-top: 1px solid rgba(148, 163, 184, 0.35); padding: 6px 0; overflow-wrap: anywhere; }
#ui-mode-toggle { cursor: pointer; }
"""
_TOGGLE = '<button id="ui-mode-toggle" type="button" data-ui-mode="expert">切换简单模式</button>'
_PANE = """\
<section id="view-simple" class="tab-pane hidden" aria-label="Simple Overview">
  <p class="simple-mode-note" id="simple-mode-note">简单模式只显示你需要判断的事；安全警示始终显示，无法隐藏。</p>
  <div id="workbench-decision-bar" class="workbench-decision-bar" role="region" aria-label="待拍板快捷入口">
    <span id="workbench-needs-count" class="badge">待我处理：0</span>
    <button id="btn-workbench-open-approvals" type="button">前往任务与审批区</button>
    __PRESET_TRIGGER__
  </div>
  <div class="simple-columns">
    <section class="simple-column" aria-labelledby="simple-needs-me-title">
      <h2 id="simple-needs-me-title">等我处理</h2>
      <div id="simple-needs-me"></div>
    </section>
    <section class="simple-column" aria-labelledby="simple-in-progress-title">
      <h2 id="simple-in-progress-title">正在进行</h2>
      <div id="simple-in-progress"></div>
    </section>
    <section class="simple-column" aria-labelledby="simple-recent-results-title">
      <h2 id="simple-recent-results-title">最近完成</h2>
      <div id="simple-recent-results"></div>
    </section>
  </div>
  __PRESET_DRAWER__
</section>
"""
_SAFETY_BANNER = """\
<div id="simple-safety-alerts" class="simple-safety-banner safety-bubble" role="alert" aria-live="polite" data-expanded="0" data-alert-state="loading">
  <button id="simple-safety-bubble-trigger" class="safety-bubble-trigger" type="button" aria-expanded="false" aria-controls="simple-safety-alerts-popover">
    <span class="safety-bubble-dot" aria-hidden="true"></span>
    <span id="simple-safety-bubble-label">必须知道的安全警示</span>
    <span id="simple-safety-bubble-count" class="badge">…</span>
  </button>
  <div id="simple-safety-alerts-popover" class="safety-bubble-popover">
    <div class="safety-bubble-head">
      <h2>必须知道的安全警示</h2>
      <button id="simple-safety-bubble-close" type="button" aria-label="折叠安全警示">收起</button>
    </div>
    <div id="simple-safety-alerts-list"><p class="muted">正在载入…</p></div>
  </div>
</div>
"""
_JS = r"""
(function () { var SIMPLE_CLASS = "ui-simple", state = {alerts_state: "loading"}, reloadSeq = 0, boardWrapped = false, curProj = "";
  function byId(id) { return document.getElementById(id); }
  function esc(value) { return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) { return {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[ch]; }); }
  function sessionToken() { var node = document.querySelector('meta[name="coop-session-token"]'); return node && node.content ? node.content : ""; } function deviceToken() { try { return localStorage.getItem("synodx_device_token") || sessionStorage.getItem("synodx_device_token") || ""; } catch (error) { return ""; } }
  function authHeaders(json) {
    var out = {Accept: "application/json"}, session = sessionToken(), device = session ? "" : deviceToken();
    if (json) out["Content-Type"] = "application/json";
    if (session) out["X-Synodx-Session-Token"] = session; else if (device) out.Authorization = "Bearer " + device;
    return out;
  }
  function withProject(path, explicitProject) {
    var switcher = byId("project-switcher"), project = arguments.length > 1 ? explicitProject : (switcher && switcher.value ? switcher.value : "");
    if (!project) return path; return path + (path.indexOf("?") < 0 ? "?" : "&") + "project=" + encodeURIComponent(project);
  }
  function projectId() { var switcher = byId("project-switcher"); return switcher && switcher.value ? switcher.value : ""; }
  function activeProj() { return projectId() || curProj || "__default__"; }
  function rows(target, items, empty) {
    var box = byId(target); if (!box) return;
    var list = Array.isArray(items) ? items : [];
    if (!list.length) { box.innerHTML = '<p class="muted">' + esc(empty) + "</p>"; return; }
    box.innerHTML = list.map(function (item) {
      var title = esc(item.title || item.id || ""), detail = esc(item.detail || ""), label = item.observed_model_label;
      return '<div class="simple-row"><strong>' + title + "</strong>" +
        (label ? ' <span class="badge simple-model-chip">' + esc(label) + "</span>" : "") +
        (detail ? '<div class="muted">' + detail + "</div>" : "") + "</div>";
    }).join("");
  }
  function alertHtml(alert) {
    return '<div class="simple-safety-alert" data-alert-type="' + esc(alert.alert_type) + '" data-hideable="0"' + (alert.alert_id ? ' data-alert-id="' + esc(alert.alert_id) + '"' : "") + '><div class="simple-alert-title">' + esc(alert.title) + "</div>" + '<div class="muted">' + esc(alert.detail) + "</div>" + '<div class="simple-alert-label">' + esc(alert.observed_model_label) + "</div></div>";
  }
  function collapseBubble(focusTrigger) {
    var box = byId("simple-safety-alerts"), trigger = byId("simple-safety-bubble-trigger");
    if (box) box.setAttribute("data-expanded", "0");
    if (trigger) { trigger.setAttribute("aria-expanded", "false"); if (focusTrigger && typeof trigger.focus === "function") trigger.focus(); }
  }
  function toggleBubble() {
    var box = byId("simple-safety-alerts"), trigger = byId("simple-safety-bubble-trigger"); if (!box) return;
    var next = box.getAttribute("data-expanded") !== "1";
    box.setAttribute("data-expanded", next ? "1" : "0");
    if (trigger) trigger.setAttribute("aria-expanded", next ? "true" : "false");
  }
  function bubbleOpen() { var box = byId("simple-safety-alerts"); return !!(box && box.getAttribute("data-expanded") === "1"); }
  function bindBubble() {
    var box = byId("simple-safety-alerts"), trigger = byId("simple-safety-bubble-trigger");
    if (!box || !trigger || box.getAttribute("data-bubble-bound") === "1") return;
    box.setAttribute("data-bubble-bound", "1");
    trigger.addEventListener("click", function (ev) { if (ev && ev.stopPropagation) ev.stopPropagation(); toggleBubble(); });
    var close = byId("simple-safety-bubble-close");
    if (close) close.addEventListener("click", function () { collapseBubble(true); });
    if (document.addEventListener) {
      document.addEventListener("keydown", function (ev) { if (ev && (ev.key === "Escape" || ev.key === "Esc") && bubbleOpen()) collapseBubble(true); });
      document.addEventListener("click", function (ev) {
        if (!bubbleOpen()) return;
        var target = ev && ev.target, inside = !!(target && box.contains && box.contains(target));
        if (!inside) collapseBubble(false);
      });
    }
  }
  function renderAlerts(view) {
    var box = byId("simple-safety-alerts"); if (!box) return;
    var list = byId("simple-safety-alerts-list"), label = byId("simple-safety-bubble-label"), count = byId("simple-safety-bubble-count");
    var hasList = !!(list && (!box.querySelector || box.querySelector("#simple-safety-alerts-list") === list));
    var mode = view && view.alerts_state, head = "<h2>必须知道的安全警示</h2>";
    var state, empty, body, labelText, countText;
    if (mode === "loading") {
      state = "loading"; empty = "0"; labelText = "正在核验安全状态…"; countText = "…";
      body = '<p class="muted">正在核验当前项目安全状态…</p>' + (view && Array.isArray(view.safety_alerts) ? view.safety_alerts : []).filter(isRealAlert).map(alertHtml).join("");
    } else if (mode === "error" || !view || !Array.isArray(view.safety_alerts)) {
      state = "error"; empty = "0"; labelText = "安全状态暂不可核验"; countText = "!";
      var kept = (view && Array.isArray(view.safety_alerts) ? view.safety_alerts : []).filter(isRealAlert).map(alertHtml).join("");
      body = '<div class="simple-safety-alert" data-alert-type="snapshot_error" data-hideable="0"><div class="simple-alert-title">安全状态暂不可核验</div>' +
        '<div class="muted">当前项目快照读取失败，安全警示未确认清空，请刷新或检查连接。</div></div>' + kept +
        (view && Array.isArray(view._legacy_alerts) ? view._legacy_alerts : []).map(alertHtml).join("");
    } else {
      var alerts = view.safety_alerts.filter(isRealAlert);
      if (!alerts.length) {
        state = "ok"; empty = "1"; labelText = "安全警示"; countText = "0"; body = '<p class="muted">当前没有安全警示。</p>';
        collapseBubble(false);
      } else {
        state = "alert"; empty = "0"; labelText = "必须知道的安全警示"; countText = String(alerts.length); body = alerts.map(alertHtml).join("");
      }
    }
    box.setAttribute("data-empty", empty); box.setAttribute("data-alert-state", state);
    if (hasList) {
      list.innerHTML = body;
      if (label) label.textContent = labelText;
      if (count) count.textContent = countText;
    } else {
      box.innerHTML = head + body;
    }
  }
  function activeTabId() { var active = document.querySelector(".tab-pane:not(.hidden)"); return active && active.id ? active.id : ""; }
  function isExpertTab(tabId) { if (!tabId) return false; var tab = document.querySelector('[data-tab="' + tabId + '"]'); return !!(tab && tab.hasAttribute("data-expert-only")); }
  function activateTab(tabId) {
    if (!tabId) return; if (window.__coopActivateTab) return window.__coopActivateTab(tabId);
    var simpleBtn = document.querySelector('[data-tab="' + tabId + '"]'); if (simpleBtn) simpleBtn.click();
  }
  function applyMode(mode, opts) {
    var simple = mode === "simple", toggle = byId("ui-mode-toggle"), note = byId("simple-mode-note");
    var wasSimple = document.body.classList.contains(SIMPLE_CLASS); var autoTab = !opts || opts.autoTab !== false;
    document.body.classList.toggle(SIMPLE_CLASS, simple);
    if (toggle) {
      toggle.setAttribute("data-ui-mode", simple ? "simple" : "expert"); toggle.setAttribute("aria-pressed", simple ? "true" : "false"); toggle.textContent = simple ? "切换专家模式" : "切换简单模式";
    }
    if (note) note.textContent = simple ? "简单模式只显示你需要判断的事；安全警示始终显示，无法隐藏。" : "专家模式显示全部治理细节；安全警示同样始终显示。";
    var curTab = activeTabId(), keepMobile = !wasSimple && curTab === "view-mobile" && ((window.innerWidth && window.innerWidth <= 820) || (window.location && window.location.hash === "#view-mobile"));
    if (simple && autoTab && ((!wasSimple && !keepMobile) || isExpertTab(curTab))) activateTab("view-simple");
  }
  var ALERT_COUNT_KEYS = ["permission_request", "execution_failure", "pool_blocked", "executor_failover"];
  function isRealAlert(a) { return !!a && typeof a === "object" && !Array.isArray(a) && a.hideable !== true && typeof a.alert_id === "string" && a.alert_id.trim().length > 0 && typeof a.alert_type === "string" && a.alert_type.trim().length > 0 && a.alert_type !== "snapshot_error" && typeof a.title === "string" && a.title.trim().length > 0; }
  // safety_alert_counts is optional when omitted; when present, all 4 keys must exist and match per-type counts.
  function validSmv(v) {
    if (!v || typeof v !== "object" || Array.isArray(v) || v.ok === false || v.error != null) return false;
    if (v.alerts_state !== undefined && v.alerts_state !== "ok") return false;
    if (("non_hideable_enforced" in v) && v.non_hideable_enforced !== true) return false;
    if (!Array.isArray(v.safety_alerts) || !v.safety_alerts.every(isRealAlert)) return false;
    var seen = {}, i, aid;
    for (i = 0; i < v.safety_alerts.length; i += 1) { aid = v.safety_alerts[i].alert_id; if (Object.prototype.hasOwnProperty.call(seen, aid)) return false; seen[aid] = true; }
    if ("safety_alert_counts" in v) {
      var counts = v.safety_alert_counts; if (!counts || typeof counts !== "object" || Array.isArray(counts)) return false;
      for (i = 0; i < ALERT_COUNT_KEYS.length; i += 1) if (!Object.prototype.hasOwnProperty.call(counts, ALERT_COUNT_KEYS[i])) return false;
      if (!Object.keys(counts).every(function (k) { var n = counts[k]; return Number.isInteger(n) && n >= 0 && v.safety_alerts.filter(function (a) { return a.alert_type === k; }).length === n; })) return false;
      if (!v.safety_alerts.every(function (a) { return Object.prototype.hasOwnProperty.call(counts, a.alert_type); })) return false;
    }
    return true;
  }
  window.__coopIsRealAlert = isRealAlert; window.__coopValidSmv = validSmv;
  function mergeAlertList(lists) { var map = {}; lists.forEach(function (list) { (Array.isArray(list) ? list : []).forEach(function (a) { if (isRealAlert(a)) map[a.alert_id] = a; }); }); return Object.keys(map).map(function (k) { return map[k]; }); }
  function sameAlerts(a, b) {
    var x = Array.isArray(a) ? a : [], y = Array.isArray(b) ? b : [], map = {}, seen = {};
    if (x.length !== y.length) return false;
    x.forEach(function (a) { if (a && a.alert_id != null) map[a.alert_id] = a; });
    if (Object.keys(map).length !== x.length) return false;
    return y.every(function (item) {
      var prev = item && map[item.alert_id];
      if (!prev || seen[item.alert_id]) return false;
      seen[item.alert_id] = true;
      return prev.alert_type === item.alert_type && prev.severity === item.severity && prev.title === item.title && prev.detail === item.detail;
    });
  }
  var alertRecs = Object.create(null);
  function rec(pid) { return alertRecs[pid] || (alertRecs[pid] = {alerts: [], legacy: [], inFlightSeq: 0, settledSeq: 0, unverified: false}); }
  function renderBanner(mode, r) { state = Object.assign({}, state || {}, {alerts_state: mode, safety_alerts: r.alerts.slice(), _legacy_alerts: r.legacy.slice()}); renderAlerts(state); }
  function resetNeedsCount() { var node = byId("workbench-needs-count"); if (node) node.textContent = "待我处理：?"; }
  function rowsFail() { resetNeedsCount(); rows("simple-needs-me", [], "快照加载失败，暂无法核验待办"); rows("simple-in-progress", [], "快照加载失败"); rows("simple-recent-results", [], "快照加载失败"); }
  function beginLoad(pid) { var r = rec(pid), seq = ++r.inFlightSeq; if (pid === activeProj()) renderBanner("loading", r); return seq; }
  function failLoad(pid, seq) {
    var r = rec(pid); if (seq != null && seq < r.inFlightSeq) return; r.settledSeq = r.inFlightSeq; r.unverified = true;
    if (pid === activeProj()) { renderBanner("error", r); rowsFail(); }
  }
  function extractLegacy(list) {
    var out = []; (Array.isArray(list) ? list : []).forEach(function (a) { if (!isRealAlert(a) && a && typeof a === "object" && !Array.isArray(a) && a.hideable !== true && a.alert_type !== "snapshot_error" && typeof a.title === "string" && a.title.trim()) out.push(a); }); return out;
  }
  function ingest(pid, smv, opts) {
    opts = opts || {}; var r = rec(pid), raw = smv && Array.isArray(smv.safety_alerts) ? smv.safety_alerts : [];
    var real = raw.filter(isRealAlert), leg = extractLegacy(raw), ok = validSmv(smv);
    if (!ok) {
      r.alerts = mergeAlertList([r.alerts, real]); r.legacy = leg; r.unverified = true;
      if (opts.fromGet && (opts.seq == null || opts.seq >= r.inFlightSeq)) r.settledSeq = r.inFlightSeq;
      if (pid === activeProj()) renderBanner(r.inFlightSeq > r.settledSeq ? "loading" : "error", r);
    } else if (opts.fromGet && !opts.staleInterleaved) {
      if (opts.seq != null && opts.seq < r.inFlightSeq) { r.alerts = mergeAlertList([r.alerts, real]); if (pid === activeProj()) renderBanner("loading", r); }
      else { r.alerts = real.slice(); r.legacy = []; r.settledSeq = r.inFlightSeq; r.unverified = false; if (pid === activeProj()) renderBanner("ok", r); }
    } else if (opts.staleInterleaved) {
      r.alerts = mergeAlertList([r.alerts, real]);
      if (!opts.needsVerify && !r.unverified && (opts.seq == null || opts.seq >= r.inFlightSeq)) { r.settledSeq = r.inFlightSeq; r.legacy = []; }
      if (pid === activeProj()) renderBanner(r.inFlightSeq > r.settledSeq || opts.needsVerify ? "loading" : (r.unverified ? "error" : "ok"), r);
    } else {
      var inIds = {}; real.forEach(function (a) { inIds[a.alert_id] = true; });
      var dropped = r.alerts.some(function (a) { return !inIds[a.alert_id]; });
      r.alerts = mergeAlertList([r.alerts, real]);
      if (r.inFlightSeq > r.settledSeq || opts.needsVerify || dropped) { if (pid === activeProj()) renderBanner("loading", r); }
      else if (r.unverified) { if (pid === activeProj()) renderBanner("error", r); }
      else { r.alerts = real.slice(); r.legacy = []; if (pid === activeProj()) renderBanner("ok", r); }
    }
    return {ok: ok, alerts: r.alerts.slice(), unverified: r.unverified};
  }
  window.__coopAlertStore = {rec: rec, beginLoad: beginLoad, failLoad: failLoad, ingest: ingest, sameAlerts: sameAlerts};
  function render(view, skipIngest) {
    var p = activeProj(), plain = view && typeof view === "object" && !Array.isArray(view) ? view : null; curProj = p;
    if (!skipIngest) window.__coopAlertStore.ingest(p, plain, {fromGet: true, seq: null, staleInterleaved: false, needsVerify: false});
    if (plain && plain.ui_mode) applyMode(plain.ui_mode);
    renderAlerts(state);
    var pendingCount = plain && Array.isArray(plain.needs_me) ? plain.needs_me.length : 0;
    var countNode = byId("workbench-needs-count");
    if (countNode) countNode.textContent = "待我处理：" + pendingCount;
    rows("simple-needs-me", plain && plain.needs_me, "没有需要你处理的事");
    rows("simple-in-progress", plain && plain.in_progress, "当前没有进行中的任务");
    rows("simple-recent-results", plain && plain.recent_results, "最近没有已完成的任务");
  }
  async function snapshotSha(project) {
    var response = await fetch(withProject("/api/v1/snapshot", project), {cache: "no-store", credentials: "same-origin", headers: authHeaders(false)});
    if (!response.ok) throw new Error("snapshot_unavailable");
    var payload; try { payload = await response.json(); } catch (err) { throw new Error("invalid_snapshot_json"); }
    var view = (payload && payload.config_view) || {}; return view.project_sha256 || null;
  }
  async function persist(mode, project) {
    var sha = await snapshotSha(project);
    if (projectId() !== project) throw new Error("project_changed");
    var body = {patch: {ui_mode: mode}, target_scope: "project", expected_sha256: sha};
    if (project) body.project_id = project;
    var response = await fetch(withProject("/api/v1/config/apply", project), {method: "POST", credentials: "same-origin", headers: authHeaders(true), body: JSON.stringify(body), cache: "no-store"});
    if (!response.ok) { var errPayload = await response.json().catch(function () { return {}; }); throw new Error((errPayload && errPayload.error) || String(response.status)); }
    var payload; try { payload = await response.json(); } catch (err) { throw new Error("invalid_response_json"); }
    if (!payload || typeof payload !== "object" || payload.ok === false) throw new Error((payload && payload.error) || "invalid_response_json");
    return payload;
  }
  function toggleMode() {
    var toggle = byId("ui-mode-toggle"); if (toggle && toggle.disabled) return; if (toggle) toggle.disabled = true;
    var prev = document.body.classList.contains(SIMPLE_CLASS) ? "simple" : "expert";
    var prevTab = activeTabId();
    var reqProject = projectId();
    var next = prev === "simple" ? "expert" : "simple";
    applyMode(next); if (state) state.ui_mode = next;
    var afterTab = activeTabId();
    persist(next, reqProject).then(function () {
      if (projectId() === reqProject && window.dispatchEvent) window.dispatchEvent(new CustomEvent("coop:config-applied"));
    }).catch(function (error) {
      if (projectId() !== reqProject) return;
      applyMode(prev, {autoTab: false}); if (state) state.ui_mode = prev;
      if (prev === "simple") {
        if (activeTabId() === afterTab || isExpertTab(activeTabId())) {
          var target = (prevTab && !isExpertTab(prevTab)) ? prevTab : "view-simple";
          if (activeTabId() !== target) activateTab(target);
        }
      } else if (prevTab && activeTabId() === afterTab && activeTabId() !== prevTab) {
        activateTab(prevTab);
      }
      var note = byId("simple-mode-note");
      var msg = "模式未保存，已回滚：" + String((error && error.message) || error);
      if (note) note.textContent = msg;
      if (window.__coopToast) window.__coopToast(msg, "err");
    }).finally(function () { if (toggle) toggle.disabled = false; });
  }
  function bindToggle() { var toggle = byId("ui-mode-toggle"); if (!toggle || toggle.dataset.simpleBound) return; toggle.dataset.simpleBound = "1"; toggle.addEventListener("click", toggleMode); }
  function bindTab() {
    if (window.__coopActivateTab) return;
    Array.prototype.forEach.call(document.querySelectorAll("[data-tab]"), function (button) { button.addEventListener("click", function () { var pane = byId("view-simple"); if (pane) pane.classList.toggle("hidden", button.getAttribute("data-tab") !== "view-simple"); }); });
  }
  function wrapRender() {
    var original = window.render; if (typeof original !== "function" || original.__simpleModeWrapped) return boardWrapped;
    var wrapped = function (data) { reloadSeq++; original(data); render((data || {}).simple_mode_view, !!(data && data._alertIngested)); };
    wrapped.__simpleModeWrapped = true; window.render = wrapped; boardWrapped = true; return true;
  }
  async function reload() {
    var seq = ++reloadSeq, project = projectId(), pid = activeProj(), loadSeq = window.__coopAlertStore.beginLoad(pid);
    try {
      var response = await fetch(withProject("/api/v1/snapshot"), {cache: "no-store", credentials: "same-origin", headers: authHeaders(false)});
      if (!response.ok) throw new Error("snapshot_unavailable");
      var data = await response.json();
      if (project && (!data || data.project_id !== project)) throw new Error("project_mismatch");
      if (seq !== reloadSeq || projectId() !== project) return; render(data.simple_mode_view);
    } catch (error) { if (seq === reloadSeq && projectId() === project) window.__coopAlertStore.failLoad(pid, loadSeq); }
  }
  function clearProjectView() {
    reloadSeq++; var r = rec(activeProj()); renderBanner("loading", r);
    resetNeedsCount();
    rows("simple-needs-me", [], "正在加载当前项目…"); rows("simple-in-progress", [], "正在加载当前项目…"); rows("simple-recent-results", [], "正在加载当前项目…");
    if (!wrapRender() && typeof window.__coopDashboardRender !== "function") reload().catch(function () {});
  }
  function boot() {
    bindBubble(); bindToggle(); bindTab(); wrapRender();
    if (window.addEventListener) {
      window.addEventListener("coop:project-changed", clearProjectView);
      window.addEventListener("coop:snapshot-loading", function (ev) {
        if (!ev || !ev.detail || !ev.detail.project_id || ev.detail.project_id === projectId()) { if (ev && ev.detail && ev.detail._storeHandled) return; window.__coopAlertStore.beginLoad(projectId() || activeProj()); }
      });
      window.addEventListener("coop:snapshot-error", function (ev) {
        if (!ev || !ev.detail || !ev.detail.project_id || ev.detail.project_id === projectId()) { if (ev && ev.detail && ev.detail._storeHandled) return; window.__coopAlertStore.failLoad(projectId() || activeProj(), null); }
      });
    }
    if (!boardWrapped && typeof window.__coopDashboardRender !== "function") reload().catch(function () {});
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
})();
"""
def render_simple_mode_toggle_html() -> str:
    """Return the topbar entry point that switches between simple and expert."""
    return _TOGGLE

def render_simple_mode_pane_html() -> str:
    """Return the simple-mode pane with the three-column card flow."""
    return (
        _PANE.replace("__PRESET_TRIGGER__", render_preset_trigger_html())
        .replace("__PRESET_DRAWER__", render_preset_drawer_html())
        .strip("\n")
    )

def render_simple_safety_banner_html() -> str:
    """Return the non-hideable banner rendered outside every tab pane."""
    return _SAFETY_BANNER.strip("\n")

def get_simple_mode_css() -> str:
    """Return the styles that keep simple mode free of governance jargon."""
    return _CSS.strip("\n") + "\n" + get_preset_ui_css()

def get_simple_mode_client_js() -> str:
    """Return the client script that renders snapshot.simple_mode_view."""
    return _JS.strip("\n") + "\n" + get_preset_ui_client_js()
