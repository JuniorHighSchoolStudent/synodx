"""Layer 6：手机端项目/源池路由控件、状态刷新与幂等键生命周期。"""
from .dashboard_mobile_routing_recovery_js import get_mobile_routing_recovery_js_fragment

_MOBILE_ROUTING_CLIENT_JS = r"""(function () {
  "use strict";
  const FOLLOW = "__follow_default__", VALID_ST = ["awaiting_approval", "queued", "running", "completed", "failed", "cancelled"], byId = id => document.getElementById(id), isId = v => typeof v === "string" && !!v.trim() && v.trim() === v, isRev = v => typeof v === "string" && /^[0-9a-f]{40}$/.test(v), sending = new Set(), routeCtrls = new Map(), recCtrls = new Map(), postCtrls = new Map(), txOutcomes = new Map(), wantedPools = Object.create(null), routeTrusted = Object.create(null);
  const cPool = p => !p || p === FOLLOW ? FOLLOW : (p === "auto" ? "auto" : String(p).replace(/^pinned:/, "")), okTurnMatch = (t, b, topRoute) => ((expRt) => (topRoute === undefined || topRoute === expRt) && (t.approval_required === undefined || (typeof t.approval_required === "boolean" && t.approval_required === (expRt === "approval_gated"))))(b?.route || route?.value || "direct_turn") && (t.prompt === undefined || t.prompt === b?.prompt) && (t.mode === undefined || t.mode === (b?.mode === "work" ? "work" : "ask")) && (t.revision === undefined || t.revision === b?.expected_revision) && (t.expected_revision === undefined || t.expected_revision === b?.expected_revision) && (t.route === undefined || t.route === (b?.route || route?.value || "direct_turn")) && (t.requested_pool === undefined || cPool(t.requested_pool) === cPool(b?.requested_pool));
  let rows = [], key = "", payloadSig = "", live = null, routeTouched = false, loading = false, refreshSeq = 0, recoverSeq = 0;
  let project, route, pool, status, input, mode, primary, ui, active = "", loadedProject = "", targetProject = "", armedRecover = "", pendingPoolProject = "", pendingPoolSeq = 0;
  function esc(v) { const m = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}; return String(v ?? "").replace(/[&<>"']/g, c => m[c]); }
  function abortMap(m, code = "routing_aborted") { for (const [c, rej] of m) { c?.abort?.(); rej(Object.assign(new Error(code), {code})); } m.clear(); }
  function bumpRecover(warn) { const had = recCtrls.size > 0; recoverSeq++; armedRecover = ""; abortMap(recCtrls, "recover_aborted"); ui?.abortRecover?.(had && warn); }
  async function api(method, path, body, ctrlMap = postCtrls) {
    const headers = {Accept: "application/json"}, meta = document.querySelector('meta[name="coop-session-token"]'), txId = path === "/api/v1/scheduler/dispatch" ? body?.idempotency_key : "";
    if (txId) txOutcomes.set(txId, "unknown"); if (meta?.content) headers["X-Synodx-Session-Token"] = meta.content;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    for (const read of [() => localStorage, () => sessionStorage]) try { const token = read().getItem("synodx_device_token"); if (token) { headers.Authorization = "Bearer " + token; break; } } catch {}
    const Ctrl = typeof AbortController === "function" ? AbortController : window.AbortController, ctrl = Ctrl ? new Ctrl() : {}, st = window.setTimeout || setTimeout, ct = window.clearTimeout || clearTimeout; let timer = 0;
    const [response, data, badJson] = await new Promise((res, rej) => {
      ctrlMap?.set(ctrl, rej);
      if (st) { timer = st(() => { ctrl.abort?.(); rej(Object.assign(new Error("request_timeout"), {code: "network_error"})); }, 8000); timer?.unref?.(); }
      fetch(path, {method, credentials: "same-origin", headers, body: JSON.stringify(body), signal: ctrl.signal})
        .then(r => r.json().then(d => res([r, d, false]), () => res([r, null, true])), err => rej(Object.assign(new Error(err?.message || "network_error"), {code: "network_error"})));
    }).finally(() => { ct?.(timer); ctrlMap?.delete(ctrl); });
    if (!response.ok) {
      const errCode = !badJson && typeof data?.error === "string" ? data.error : "";
      if (txId && response.status >= 400 && response.status < 500 && response.status !== 408 && errCode) txOutcomes.set(txId, /idempotency/i.test(errCode) ? "conflict_keep" : "rejected");
      throw Object.assign(new Error(errCode || "http_" + response.status), {code: errCode || "invalid_response_body", status: response.status, reason: data?.reason || data?.message || data?.detail});
    }
    if (badJson || !data || typeof data !== "object") throw Object.assign(new Error("invalid_response_body"), {code: "invalid_response_body"});
    const t = data.turn, okTurn = data.ok !== false && data.error == null && t && typeof t === "object" && t.error == null && isId(t.turn_id) && typeof t.status === "string" && VALID_ST.includes(t.status) && okTurnMatch(t, body, data.route);
    const okId = ui ? (isId(t?.project_id) && t.project_id === body?.project_id && isId(t?.idempotency_key) && t.idempotency_key === txId) : ((t?.project_id === undefined || t?.project_id === body?.project_id) && (t?.idempotency_key === undefined || t?.idempotency_key === txId));
    if (txId && okTurn && okId) txOutcomes.set(txId, "confirmed");
    return data;
  }
  const newKey = () => (window.crypto && window.crypto.randomUUID?.()) || "mob-" + Date.now() + "-" + Math.random().toString(36).slice(2, 8);
  function setStatus(text, kind) { status.textContent = text || ""; status.classList.toggle("ok", kind === "ok"); status.classList.toggle("err", kind === "err"); }
  const draft = (id = active || project.value) => ({project_id: id, route: ui ? ui.routeValue(id, route.value) : route.value, mode: mode.value || "ask", requested_pool: (id === project.value && pool.value) || wantedPools[id] || FOLLOW, prompt: input.value});
  function signature(payload) { return JSON.stringify([payload.project_id, payload.route, payload.mode, payload.requested_pool, payload.prompt, live]); }
  function ensureKey(payload) { const current = signature(payload); if (!key || current !== payloadSig) { key = newKey(); payloadSig = current; } return key; }
  function resetKey() { key = ""; payloadSig = ""; }
  function selectedRow() { return rows.find(row => row && row.project_id === project.value); }
  function syncControls() {
    const row = selectedRow(), badge = byId("mob-route-badge"), busy = sending.has(project.value);
    const ready = !loading && loadedProject && loadedProject === project.value && !!pool.value && row?.revision_status === "ok" && isRev(row?.live_revision) && !row.worktree_isolated;
    live = ready ? row.live_revision : null;
    pool.disabled = loading; if (byId("mob-route-retry")) byId("mob-route-retry").hidden = !loading && !busy && !!loadedProject && live != null;
    if (badge) badge.textContent = !row ? "未选择" : row.worktree_isolated ? "隔离" : ready ? row.execution_mode || "active" : "未就绪";
    for (const button of [primary, byId("mob-route-submit"), byId("voice-submit-btn")]) if (button) button.disabled = !row || live == null || busy;
    ui?.render(busy);
    if (row?.worktree_isolated) setStatus("⛔ 该项目工作树已隔离，需 owner 解除后才可派发", "err");
    else if (loading && !status.classList.contains?.("err")) setStatus("正在刷新调度路由…", "");
    else if (row && (row.revision_status !== "ok" || !isRev(row.live_revision))) setStatus("实时版本 unknown：提交已禁用，请刷新后再试", "err");
    else if (ready && status.textContent === "正在刷新调度路由…") setStatus("");
  }
  function fillPools(payload) {
    ui?.loaded?.(project.value || active, payload.scheduler_routing?.default_route, selectedRow()?.live_revision, payload);
    pool.replaceChildren();
    [[FOLLOW, "跟随默认池"], ["auto", "自动选择（按权重）"], ...(payload.executor_inspection?.available_pools || []).map(name => [name, name])]
      .forEach(([value, textContent]) => pool.appendChild(Object.assign(document.createElement("option"), {value, textContent})));
  }
  function selectProject(id, keepRecover = false) {
    if (!id || id === active) return;
    if (!keepRecover) bumpRecover(false); if (ui) routeTouched = !!ui.restore(id); else { resetKey(); routeTouched = false; } active = project.value = id; targetProject = id;
  }
  function applyRouting(payload, preferred, keepRecover = false) {
    rows = Array.isArray(payload.projects) ? payload.projects.filter(row => isId(row?.project_id)) : [];
    const selected = preferred || (isId(payload.project_id) ? payload.project_id : "") || project.value || rows[0]?.project_id;
    project.replaceChildren();
    for (const row of rows) { const option = document.createElement("option"); option.value = String(row.project_id); option.textContent = option.value + " / " + (row.execution_mode || "active"); project.appendChild(option); }
    project.value = rows.some(row => row.project_id === selected) && (ui ? payload.project_id === selected : (payload.project_id === undefined || payload.project_id === selected)) ? selected : "";
    if (preferred && !project.value) return;
    selectProject(project.value, keepRecover); const current = ui?.takePool() || wantedPools[project.value] || pool.value || FOLLOW; wantedPools[project.value] = current; fillPools(payload);
    pool.value = Array.from(pool.options).some(option => option.value === current) ? current : "";
    ui?.loaded?.(project.value, payload.scheduler_routing?.default_route, selectedRow()?.live_revision, payload);
    if (!routeTouched && payload.scheduler_routing?.default_route) route.value = payload.scheduler_routing.default_route;
  }
  function fetchRouting(id, forRec = false) {
    const url = id ? "/api/v1/scheduler/routing?project=" + encodeURIComponent(id) : "/api/v1/scheduler/routing";
    return api("GET", url, undefined, forRec ? recCtrls : routeCtrls).then(data => {
      const okPool = v => v === null || (typeof v === "string" && !!v.trim() && v.trim() === v && v !== "unknown" && v !== FOLLOW), sr = data?.scheduler_routing;
      const full = sr && Object.keys(sr).every(k => ["default_route", "default_preferred_pool", "allow_auto_failover", "max_concurrent_projects"].includes(k)) && ["direct_turn", "approval_gated"].includes(sr.default_route) && typeof sr.allow_auto_failover === "boolean" && Number.isInteger(sr.max_concurrent_projects) && sr.max_concurrent_projects >= 1 && sr.max_concurrent_projects <= 8 && (data?.viewer_redacted ? !("default_preferred_pool" in sr) : ("default_preferred_pool" in sr && okPool(sr.default_preferred_pool)));
      const okSr = ui ? full : (!sr || (["direct_turn", "approval_gated"].includes(sr.default_route) && (sr.default_preferred_pool === undefined || okPool(sr.default_preferred_pool)) && (sr.max_concurrent_projects === undefined || (Number.isInteger(sr.max_concurrent_projects) && sr.max_concurrent_projects >= 1 && sr.max_concurrent_projects <= 8))));
      const badPid = ui ? !isId(data?.project_id) : (data?.project_id !== undefined && !isId(data.project_id));
      if (data?.ok === false || data?.error != null || data?.config_status === "error" || !okSr || badPid) throw new Error("invalid_routing_config");
      return data;
    });
  }
  async function refresh(projectId) {
    abortMap(routeCtrls); if (projectId) targetProject = String(projectId);
    const selected = String(projectId || targetProject || project.value || active || byId("project-switcher")?.value || ""), seq = ++refreshSeq, previous = active;
    if (selected) targetProject = selected;
    selectProject(selected); pendingPoolProject = ""; pendingPoolSeq = 0; loadedProject = ""; loading = true; setStatus("正在刷新调度路由…", ""); syncControls();
    try {
      const data = await fetchRouting(selected); if (seq !== refreshSeq) return {ok: false, projectId: selected, seq};
      applyRouting(data, selected);
      if (selected && !project.value) { active = ""; routeTrusted[selected] = false; disableRecoveries(selected); throw new Error("目标项目（" + selected + "）当前未在统一调度器中注册，无法派发" + (ui?.retain(previous, selected) || "")); }
      if (project.value && !pool.value) { pendingPoolProject = project.value; pendingPoolSeq = seq; routeTrusted[project.value] = false; disableRecoveries(project.value); throw new Error("原指定源池已不可用，请重新选择源池后再提交"); }
      loadedProject = project.value; if (loadedProject) routeTrusted[loadedProject] = true; loading = false; syncControls(); ui?.loaded?.(loadedProject, data.scheduler_routing?.default_route || route.value, live, data);
      return {ok: true, projectId: loadedProject, seq};
    } catch (error) {
      if (seq === refreshSeq) { if (selected) { routeTrusted[selected] = false; disableRecoveries(selected); } setStatus("调度路由读取失败：" + (error.message || "routing_unavailable"), "err"); }
      return {ok: false, projectId: selected, seq};
    } finally { if (seq === refreshSeq && loading) { loading = false; syncControls(); } }
  }
  function markEdited(poolChanged) {
    if (poolChanged && !loading && pendingPoolProject === project.value && pendingPoolSeq === refreshSeq && pool.value) {
      loadedProject = project.value; ui?.loaded?.(loadedProject, null, selectedRow()?.live_revision); pendingPoolProject = ""; pendingPoolSeq = 0;
    }
    ui?.onEdit?.(); resetKey(); ui?.save(); syncControls();
    if (!status.classList.contains?.("err")) setStatus("控件已修改：下次提交将使用新的幂等键");
  }
__RECOVERY_FRAGMENT__
  function submit(override, compatibility = false) {
    if (!project || sending.has(project.value)) return false;
    const payload = draft(), id = payload.project_id;
    if (loading || !loadedProject || loadedProject !== id || live == null) {
      if (!status.classList.contains?.("err") && !status.textContent.includes("不可用")) setStatus("当前项目不可提交（实时版本 unknown 或工作树已隔离）", "err");
      return false;
    }
    for (const field of ["prompt", "mode"]) if (override?.[field]) payload[field] = String(override[field]);
    if (!payload.prompt.trim()) { if (ui?.previewEmpty) return ui.previewEmpty(payload); setStatus("请先输入任务内容", "err"); return false; }
    if (ui?.guardTx && !ui.guardTx(payload, live, !!override)) return false;
    const startEditSeq = ui?.editSeq?.(id) ?? 0;
    const txKey = ensureKey(payload); if (ui && !ui.beginTx(payload, txKey, payloadSig, live, compatibility)) return false;
    sending.add(id); window.dispatchEvent(new CustomEvent("coop:voice-clear")); ui?.save(true); syncControls();
    dispatch(payload).then(result => ui?.sent(payload, result?.turn, compatibility, result?.route, startEditSeq)).finally(() => {
      ui?.endTx?.(payload, txKey, txOutcomes.get(txKey) || "unknown"); txOutcomes.delete(txKey); if (active === id) ui?.save(true); sending.delete(id); syncControls();
    });
    return true;
  }
  function mount() {
    const host = byId("mobile-routing-controls"); if (!host || host.dataset.mounted === "1") return;
    host.dataset.mounted = "1"; host.innerHTML = [
      '<div class="mob-compact-bar"><select id="mob-route-project" aria-label="目标项目"></select><span id="mob-route-badge" class="badge"></span><button id="mob-route-retry" type="button" hidden>↻ 重试路由</button>',
      '<details id="mob-route-advanced" class="mob-advanced-drawer"><summary id="mob-route-adv-summary">⚙️ 路由与源池</summary><label>调度方式 <select id="mob-route-route"><option value="direct_turn">直接派发</option><option value="approval_gated">审批后派发</option></select></label>',
      '<label>源池 <select id="mob-route-pool"><option value="__follow_default__">跟随默认池</option><option value="auto">自动选择</option></select></label><button id="mob-route-submit" type="button" hidden>按调度路由提交</button></details></div>',
      '<p id="mob-route-status" class="submit-feedback" role="status"></p><p id="mob-route-recovery" class="submit-feedback err" hidden></p>'].join("");
    [project, route, pool, status] = ["project", "route", "pool", "status"].map(name => byId("mob-route-" + name));
    [input, mode, primary] = ["voice-blurt-input", "voice-turn-mode", "btn-voice-submit-help"].map(byId);
    input.addEventListener("input", () => { bumpRecover(true); ui?.onEdit?.(); resetKey(); ui?.save(); syncControls(); });
    mode.addEventListener("change", () => { bumpRecover(true); markEdited(); });
    project.addEventListener("change", () => { targetProject = project.value; bumpRecover(false); window.dispatchEvent(new CustomEvent("coop:project-changed", {detail: {project_id: project.value}})); });
    window.addEventListener("coop:project-changed", ({detail}) => {
      if (detail?.project_id) { targetProject = String(detail.project_id); if (detail.project_id !== active || !loadedProject) refresh(detail.project_id); else if (detail.project_id === loadedProject) ui?.save(); }
    });
    const retry = force => { if (force || !loadedProject || live == null) refresh(targetProject); };
    window.addEventListener("coop:paired", () => refresh(targetProject)); window.addEventListener("coop:config-applied", () => refresh(targetProject));
    window.addEventListener("coop:remote-config-updated", (e) => { if (!e?.detail?.project_id || e.detail.project_id === (targetProject || project.value || active)) refresh(targetProject); });
    window.addEventListener("coop:routing-refresh", () => retry(true)); window.addEventListener("online", () => retry(false));
    document.addEventListener?.("visibilitychange", () => { if (!document.hidden) retry(false); });
    window.addEventListener("coop:turns-updated", syncControls); byId("mob-route-retry")?.addEventListener("click", () => { abortMap(postCtrls, "network_error"); refresh(targetProject); });
    route.addEventListener("change", () => { bumpRecover(true); routeTouched = true; ui?.touchRoute?.(); markEdited(); });
    pool.addEventListener("change", () => { if (pool.value) wantedPools[project.value] = pool.value; bumpRecover(true); markEdited(true); });
    byId("mob-route-submit").addEventListener("click", () => submit(null, true));
    if (primary && !primary.dataset.voiceBound) primary.addEventListener("click", () => submit());
    refresh(byId("project-switcher")?.value);
  }
  window.__coopMobileRoutingHook = {refresh, syncTurns, submit, disableRecoveries, dropRecoveries, attach(controls) {
    ui = controls;
    return {byId, draft, FOLLOW, resetKey, setStatus, signature, setPool: (id, p) => { if (id && p) wantedPools[id] = p; }, armRecover: id => { armedRecover = id; }, cancelRecover: () => bumpRecover(false), getLive: () => ({live, loading, loadedProject}), getState: () => ({key, payloadSig, routeTouched}), setState: (k, s, t) => { key = k; payloadSig = s; routeTouched = t; }, approve: body => api("POST", "/api/v1/scheduler/approve", body)};
  }};
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount); else Promise.resolve().then(mount);
})();
""".strip("\n")

def get_mobile_routing_client_js() -> str:
    """手机端调度路由控件、状态刷新、幂等键生命周期与恢复动作（注入恢复片段）。"""
    return _MOBILE_ROUTING_CLIENT_JS.replace("__RECOVERY_FRAGMENT__", get_mobile_routing_recovery_js_fragment())
