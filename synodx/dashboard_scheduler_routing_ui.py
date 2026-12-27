"""Layer 6：配置中心「调度路由与执行器只读体检」卡片 —— 仅经 CAS 配置 API 写入。

卡片本体只渲染控件与只读体检表；``POST /api/v1/config/preview`` 与 ``/apply`` 是唯一写入路径，
``GET /api/v1/scheduler/routing`` 只读取实时状态，绝不在此落盘任何调度裁定。
"""

_CARD = """\
<details id="sched-routing-card" class="cfg-card sched-advanced-fold" aria-label="Scheduler routing and executor inspection">
  <summary><span class="cfg-head cfg-fold"><span><h2>高级调度路由与执行器只读体检</h2><span class="muted">default_route / allow_auto_failover / max_concurrent_projects 与 6 列执行器体检（默认折叠）</span></span></span></summary>
  <div class="cfg-body">
    <div class="cfg-actions">
      <button id="sched-routing-preview" type="button">预览调度路由变更</button>
      <button id="sched-routing-apply" type="button" disabled>应用 (CAS)</button>
      <button id="sched-routing-refresh" type="button">刷新执行器体检</button>
    </div>
    <p id="sched-routing-status" class="cfg-status" hidden></p>
    <div class="cfg-form">
      <label><span>默认路由（default_route）</span><select id="sched-default-route"><option value="direct_turn">direct_turn</option><option value="approval_gated">approval_gated</option></select></label>
      <label><span>默认偏好源池（default_preferred_pool，留空即未设置）</span><input id="sched-default-pool" type="text" placeholder="pool-id"><span class="muted">与上方 Scheduler 主卡共享同一 scheduler_routing.default_preferred_pool，任一处 CAS 保存后自动双向同步</span></label>
      <label><span>自动换池（allow_auto_failover）</span><span class="inline"><input id="sched-auto-failover" type="checkbox"><span class="muted">失败且已证停止后允许非 pinned 回合切池</span></span></label>
      <label><span>并行项目上限（max_concurrent_projects，1..8）</span><span class="inline"><input id="sched-max-projects" type="number" min="1" max="8" step="1"><span class="muted">作用域 hub_primary：仅约束本 Dashboard 并行项目数，与源池并发维度正交</span></span></label>
    </div>
    <h3 class="cfg-sub">执行器只读体检（GET /api/v1/scheduler/routing）</h3>
    <div class="table-wrap"><table><thead><tr><th>Pool</th><th>Model</th><th>Modes</th><th>命令</th><th>门禁</th><th>declared_readonly</th></tr></thead><tbody id="sched-executor-table"><tr><td colspan="6" class="muted">尚未加载</td></tr></tbody></table></div>
    <p id="sched-executor-guidance" class="cfg-sub" hidden></p>
  </div>
</details>
""".strip("\n")

_CLIENT_JS = r"""
(function () {
  "use strict";
  const byId = (id) => document.getElementById(id);
  let preview = null, fetchSeq = 0, editSeq = 0, bound = false, currentProject = null, loaded = false, loadedSha = undefined, loadedDigest = "", dirty = false, selfApplying = false;
  const applyNotices = new Map();
  const applyingOps = new Map(), isApplying = (p = currentProject || activeProject()) => applyingOps.has(p);
  const okSha = v => typeof v === "string" && /^[0-9a-f]{64}$/.test(v);
  const fields = ["sched-default-route", "sched-default-pool", "sched-auto-failover", "sched-max-projects"];
  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[ch]));
  }
  function sessionToken() {
    const node = document.querySelector('meta[name="coop-session-token"]');
    return node && node.content ? node.content : "";
  }
  function deviceToken() {
    return [localStorage, sessionStorage].map((store) => { try { return store.getItem("synodx_device_token") || ""; } catch (error) { return ""; } }).filter(Boolean)[0] || "";
  }
  function headers(json) {
    const out = {Accept: "application/json"}, session = sessionToken(), device = deviceToken();
    if (json) out["Content-Type"] = "application/json";
    if (session) out["X-Synodx-Session-Token"] = session;
    if (device) out.Authorization = "Bearer " + device;
    return out;
  }
  async function api(method, path, body) {
    const init = {method: method, credentials: "same-origin", headers: headers(body !== undefined)};
    if (body !== undefined) init.body = JSON.stringify(body);
    const response = await fetch(path, init), payload = await response.json();
    if (!response.ok || !payload || typeof payload !== "object" || Array.isArray(payload) || payload.ok === false || payload.error != null) throw new Error(payload?.error || ("http_" + response.status));
    return payload;
  }
  function activeProject() {
    const switcher = byId("project-switcher");
    if (switcher && switcher.value) return switcher.value;
    return new URLSearchParams(window.location.search || "").get("project") || "";
  }
  function withProject(path, project) {
    return project ? path + (path.indexOf("?") === -1 ? "?" : "&") + "project=" + encodeURIComponent(project) : path;
  }
  function setApply(enabled) { const node = byId("sched-routing-apply"); if (node) node.disabled = !enabled; }
  function writeStatus(text) {
    const node = byId("sched-routing-status");
    if (!node) return;
    node.textContent = text || ""; node.hidden = !String(text || "").trim();
  }
  function buildPatch() {
    const route = byId("sched-default-route"), pool = byId("sched-default-pool"), auto = byId("sched-auto-failover"), max = byId("sched-max-projects");
    const count = Math.min(8, Math.max(1, Math.trunc(Number(max && max.value ? max.value : 2)) || 2)), preferred = pool && pool.value ? String(pool.value).trim() : "";
    const full = {default_route: route && route.value ? route.value : "direct_turn", default_preferred_pool: preferred || null, allow_auto_failover: !!(auto && auto.checked), max_concurrent_projects: count};
    const map = {"sched-default-route": "default_route", "sched-default-pool": "default_preferred_pool", "sched-auto-failover": "allow_auto_failover", "sched-max-projects": "max_concurrent_projects"}, sr = {}, hasBase = Object.keys(baseVals).length > 0;
    const sameBase = id => !hasBase ? false : (id === "sched-default-pool" ? (full.default_preferred_pool ?? "") === (baseVals[id] ?? "") : id === "sched-max-projects" ? String(full.max_concurrent_projects) === String(baseVals[id] ?? "") : full[map[id]] === baseVals[id]);
    for (const id of (dirtyFields.size ? dirtyFields : fields)) if (map[id] && !sameBase(id)) sr[map[id]] = full[map[id]];
    return {scheduler_routing: sr};
  }
  function fillForm(routing, keepDirty = false) {
    const cfg = routing && typeof routing === "object" ? routing : {};
    const vals = {
      "sched-default-route": cfg.default_route === "approval_gated" ? "approval_gated" : "direct_turn",
      "sched-default-pool": cfg.default_preferred_pool == null ? "" : String(cfg.default_preferred_pool),
      "sched-auto-failover": cfg.allow_auto_failover !== false,
      "sched-max-projects": String(cfg.max_concurrent_projects == null ? 2 : cfg.max_concurrent_projects),
    };
    for (const [id, val] of Object.entries(vals)) {
      const node = byId(id), had = Object.hasOwn(baseVals, id), prev = baseVals[id]; baseVals[id] = val;
      if (!keepDirty || !dirtyFields.has(id)) { if (node) { if (id === "sched-auto-failover") node.checked = val; else node.value = val; } }
      else if (had && prev !== val) conflictFields.add(id);
    }
  }
  function executorRow(row) {
    const missing = row && row.declared_readonly !== true;
    const mark = missing ? '<strong class="probe-badge err">missing</strong>' : '<span class="probe-badge ok">true</span>';
    return "<tr" + (missing ? ' class="is-disabled"' : "") + "><td>" + esc(row && row.pool) + "</td><td>" + esc(row && row.resolved_model) + "</td><td>" + esc((row && row.modes || []).join("/")) + "</td><td>" + esc(row && row.command_basename) + "</td><td>" + esc((row && row.pool_gate_allowed) ? "open" : "blocked") + "</td><td>" + mark + "</td></tr>";
  }
  function renderInspection(payload) {
    const inspection = payload && payload.executor_inspection ? payload.executor_inspection : {};
    const rows = Array.isArray(inspection.executors) ? inspection.executors : [];
    const body = byId("sched-executor-table"), guidance = byId("sched-executor-guidance");
    if (body) body.innerHTML = rows.length ? rows.map(executorRow).join("") : '<tr><td colspan="6" class="muted">未配置执行器（turn-executors.json 为空）</td></tr>';
    const missing = rows.filter((row) => row && row.declared_readonly !== true).map((row) => String(row.pool || ""));
    if (guidance) {
      guidance.textContent = missing.length ? ("升级影响披露：" + missing.join("、") + " 未声明 declared_readonly: true。observe 项目在此状态下会被拒绝派发 executor_readonly_not_declared；请在 turn-executors.json 为对应执行器声明只读，或由 owner 把该项目 mode 切为 active。") : "";
      guidance.hidden = !missing.length;
    }
  }
  function invalidate() { preview = null; setApply(false); return ++editSeq; }
  function currentFetch(seq, projectId) { return seq === fetchSeq && projectId === currentProject && projectId === activeProject(); }
  function currentEdit(seq, projectId) { return seq === editSeq && projectId === currentProject && projectId === activeProject(); }
  function lockForm(locked) {
    const off = locked || isApplying();
    for (const id of [...fields, "sched-routing-preview"]) if (byId(id)) byId(id).disabled = off;
  }
  const dirtyFields = new Set(), conflictFields = new Set(), baseVals = Object.create(null);
  function sameSchedBase(id) {
    if (!Object.hasOwn(baseVals, id)) return false;
    if (id === "sched-default-route") return (byId(id)?.value || "direct_turn") === baseVals[id];
    if (id === "sched-default-pool") return String(byId(id)?.value || "").trim() === String(baseVals[id] ?? "");
    if (id === "sched-auto-failover") return !!byId(id)?.checked === Boolean(baseVals[id]);
    if (id === "sched-max-projects") {
      const raw = String(byId(id)?.value ?? "").trim();
      if (!raw) return false;
      const n = Math.min(8, Math.max(1, Math.trunc(Number(raw)) || 2));
      return String(n) === String(baseVals[id]);
    }
    return false;
  }
  async function refresh(keepDirty = false) {
    if (isApplying()) { lockForm(true); return; }
    invalidate(); const seq = ++fetchSeq, projectId = currentProject, hasBase = keepDirty === true && Object.keys(baseVals).length > 0;
    loaded = false; lockForm(true);
    try {
      const payload = await api("GET", withProject("/api/v1/scheduler/routing", projectId)), sr = payload?.scheduler_routing;
      if (!currentFetch(seq, projectId)) return;
      const okPool = v => v === null || (typeof v === "string" && !!v.trim() && v.trim() === v && !["unknown", "__follow_default__"].includes(v));
      const okCfg = payload?.ok !== false && payload?.error == null && !payload?.viewer_redacted && sr && Object.keys(sr).every(k => ["default_route", "default_preferred_pool", "allow_auto_failover", "max_concurrent_projects"].includes(k)) && ["direct_turn", "approval_gated"].includes(sr.default_route) &&
        typeof sr.allow_auto_failover === "boolean" && Number.isInteger(sr.max_concurrent_projects) &&
        sr.max_concurrent_projects >= 1 && sr.max_concurrent_projects <= 8 &&
        Object.hasOwn(sr, "default_preferred_pool") && okPool(sr.default_preferred_pool);
      const pid = payload?.project_id, keep = hasBase && dirtyFields.size > 0;
      if (!okCfg || payload.config_status === "error" || (payload.project_sha256 != null && !okSha(payload.project_sha256)) || typeof pid !== "string" || !pid.trim() || pid.trim() !== pid || (projectId && pid !== projectId)) {
        throw new Error("路由数据与当前项目不匹配");
      }
      loadedSha = Object.hasOwn(payload, "project_sha256") ? payload.project_sha256 : undefined; loadedDigest = payload.effective_digest || "";
      if (!keep) { dirtyFields.clear(); conflictFields.clear(); }
      fillForm(payload.scheduler_routing, keep);
      renderInspection(payload);
      loaded = true; dirty = keep; lockForm(false);
      const note = applyNotices.get(pid || projectId);
      if (!keep && note && !note.failed && loadedSha && note.sha !== loadedSha) applyNotices.delete(pid || projectId);
      writeStatus(!keep && note && (note.failed || note.sha === loadedSha) ? note.msg : keep ? (conflictFields.size ? "远端已更新同字段（" + [...conflictFields].join(", ") + "），已保留未提交草稿，请核对后重新预览" : "配置基线已更新，已合并远端未编辑字段并保留未提交草稿，请重新预览") : ("已加载实时调度路由与执行器体检 · " + (pid || projectId)));
    } catch (error) {
      if (!currentFetch(seq, projectId)) return;
      loaded = false; lockForm(true);
      setApply(false);
      writeStatus("体检读取失败，请刷新：" + error.message);
    }
  }
  function switchProject(event) {
    const projectId = event?.detail?.project_id || activeProject();
    if (projectId === currentProject) return;
    const initial = currentProject === null;
    currentProject = projectId; loadedSha = undefined; loadedDigest = ""; loaded = dirty = false; dirtyFields.clear(); conflictFields.clear(); for (const k of Object.keys(baseVals)) delete baseVals[k];
    invalidate(); fillForm({});
    renderInspection({});
    byId("sched-executor-table").textContent = "";
    writeStatus(initial ? "加载调度路由…" : "已切换项目，请重新加载/预览");
    refresh(false);
  }
  async function onPreview() {
    if (isApplying() || !loaded || byId("sched-routing-preview").disabled || currentProject !== activeProject()) return;
    const seq = invalidate(), fSeq = fetchSeq, projectId = currentProject, patch = buildPatch(), scope = "project";
    if (!Object.keys(patch.scheduler_routing).length) { dirty = false; dirtyFields.clear(); writeStatus("当前无调度路由变更"); return; }
    try {
      const result = await api("POST", withProject("/api/v1/config/preview", projectId),
        {patch, target_scope: scope, project_id: projectId});
      if (isApplying(projectId) || !currentEdit(seq, projectId) || fSeq !== fetchSeq || !loaded) return;
      if (!Object.hasOwn(result, "base_sha256") || (result.base_sha256 !== null && !okSha(result.base_sha256))) throw new Error("缺少预览基线");
      if (result.target_scope !== undefined && result.target_scope !== scope) throw new Error("预览响应作用域不匹配");
      const nPid = result.next_effective?.project_id;
      if (typeof nPid === "string" && scope === "project" && projectId && nPid !== projectId) throw new Error("预览响应项目不匹配");
      const oldSr = (result.changed_fields || []).find(r => r?.field === "scheduler_routing")?.old_value, keyMap = {"sched-default-route": "default_route", "sched-default-pool": "default_preferred_pool", "sched-auto-failover": "allow_auto_failover", "sched-max-projects": "max_concurrent_projects"};
      const sameDrift = oldSr && typeof oldSr === "object" && [...dirtyFields].some(id => { const k = keyMap[id], v = k === "default_preferred_pool" ? (oldSr[k] ?? "") : (k === "max_concurrent_projects" ? String(oldSr[k] ?? 2) : oldSr[k]); return v !== baseVals[id]; });
      if (sameDrift || (!dirtyFields.size && loadedSha !== undefined && result.base_sha256 !== loadedSha)) { await refresh(true); writeStatus("检测到远端调度路由已更新，已同步合并最新基线，请核对后重新预览"); return; }
      preview = {projectId, scope, baseSha: result.base_sha256, patch, seq};
      writeStatus("预览通过，可应用：default_route=" + (patch.scheduler_routing.default_route || byId("sched-default-route")?.value || "direct_turn"));
      setApply(true);
    } catch (error) {
      if (currentEdit(seq, projectId)) writeStatus("预览失败：" + error.message);
    }
  }
  function matrixSyncSuffix(ms) {
    if (!ms || typeof ms !== "object") return "";
    if (ms.status === "synced") return " · 能力矩阵已同步";
    if (ms.status === "skipped") return " · 能力矩阵未启用同步";
    return " · ⚠️ 配置已保存（请勿重复提交），但能力矩阵同步失败（" + String(ms.error || ms.status || "unknown") + "），请点击配置中心「扫描模型」重试同步";
  }
  async function onApply() {
    const project = currentProject;
    if (isApplying(project) || !preview || !currentEdit(preview.seq, preview.projectId)) return;
    const {scope, baseSha, patch} = preview, op = {};
    invalidate(); applyingOps.set(project, op); lockForm(true);
    let result = null, failure = null;
    try {
      result = await api("POST", withProject("/api/v1/config/apply", project),
        {patch, project_id: project, target_scope: scope, expected_sha256: baseSha});
      if (result.applied !== true) throw new Error("配置未生效");
      if (!okSha(result.applied_sha256)) throw new Error("应用结果缺少可核验摘要");
      if (result.target_scope !== undefined && result.target_scope !== scope) throw new Error("应用响应作用域不匹配");
      if (result.previous_sha256 !== undefined && result.previous_sha256 !== baseSha) throw new Error("应用响应基线摘要不匹配");
      if (scope === "project" && project) { const rPid = result.effective_config?.effective?.project_id ?? result.effective_config?.project_id; if (typeof rPid === "string" && rPid !== project) throw new Error("应用响应项目不匹配"); }
    } catch (error) { failure = error; }
    finally { if (applyingOps.get(project) === op) applyingOps.delete(project); }
    if (project !== activeProject() || project !== currentProject) return;
    if (failure) { if (loaded) lockForm(false); else await refresh(false); writeStatus("应用失败，请重新预览：" + (failure.message || "apply failed")); return; }
    const msg = "已应用调度路由（CAS）· " + String(result.applied_sha256 || "ok") + matrixSyncSuffix(result.matrix_sync);
    applyNotices.set(project, {sha: result.applied_sha256, scope, digest: result.effective_config?.effective_digest || result.matrix_sync?.config_digest || "", msg, failed: !!(result.matrix_sync && result.matrix_sync.status && result.matrix_sync.status !== "synced")});
    dirty = false; dirtyFields.clear(); conflictFields.clear(); selfApplying = true;
    try { window.dispatchEvent(new CustomEvent("coop:config-applied", {detail: {project_id: project, source: "sched-routing-card", applied_sha256: result.applied_sha256}})); } finally { selfApplying = false; }
    await refresh(false);
    if (project === activeProject() && project === currentProject) writeStatus(msg);
  }
  function bind() {
    if (bound) return;
    bound = true;
    byId("sched-routing-preview").addEventListener("click", onPreview);
    byId("sched-routing-apply").addEventListener("click", onApply);
    byId("sched-routing-refresh").addEventListener("click", () => {
      if (!applyNotices.get(currentProject)?.failed) applyNotices.delete(currentProject);
      dirty = false; dirtyFields.clear(); conflictFields.clear(); refresh(false); window.dispatchEvent(new CustomEvent("coop:routing-refresh"));
    });
    for (const id of fields) {
      for (const type of ["input", "change"]) byId(id).addEventListener(type, () => {
        if (!loaded && !Object.keys(baseVals).length) return;
        if (!applyNotices.get(currentProject)?.failed) applyNotices.delete(currentProject);
        conflictFields.delete(id);
        if (sameSchedBase(id)) dirtyFields.delete(id);
        else dirtyFields.add(id);
        dirty = dirtyFields.size > 0;
        invalidate();
        writeStatus(dirty ? "控件已修改，请重新预览" : "已恢复为当前基线值");
      });
    }
    const onExternalUpdate = () => {
      if (isApplying() || selfApplying) return;
      invalidate(); refresh(true);
    };
    const onConfigApplied = (event) => {
      const detail = event?.detail || {};
      if (detail.source === "sched-routing-card" || selfApplying || isApplying()) return;
      if (detail.project_id && detail.project_id !== currentProject) return;
      invalidate(); refresh(true);
    };
    byId("project-switcher")?.addEventListener("change", switchProject);
    window.addEventListener("coop:project-changed", switchProject);
    window.addEventListener("coop:config-applied", onConfigApplied);
    window.addEventListener("coop:remote-config-updated", onExternalUpdate);
    window.addEventListener("coop:matrix-synced", (ev) => { const d = ev?.detail || {}, p = d.project_id, note = p ? applyNotices.get(p) : null; if (!note?.failed) return;
      const okDigest = (p === currentProject && loaded && loadedSha !== undefined) ? (loadedDigest && d.config_digest ? loadedDigest === d.config_digest : (d.project_sha256 === undefined || d.project_sha256 === loadedSha)) : (note.digest && d.config_digest ? note.digest === d.config_digest : d.project_sha256 === note.sha);
      if (okDigest) { applyNotices.delete(p); if (p === currentProject && !dirty) writeStatus("能力矩阵已通过模型扫描恢复同步 · " + p); } });
    window.addEventListener("coop:paired", refresh);
    switchProject();
  }
  document.addEventListener("DOMContentLoaded", bind);
  if (document.readyState !== "loading") bind();
})();
""".strip("\n")


def render_scheduler_routing_card_html() -> str:
    """配置中心调度路由卡片（专家视图内，写入只经 CAS 配置 API）。"""
    return _CARD


def get_scheduler_routing_client_js() -> str:
    """卡片客户端：CAS 预览/应用控制与只读执行器体检渲染。"""
    return _CLIENT_JS
