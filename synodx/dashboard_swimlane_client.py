"""Browser client for the interactive swimlane dashboard."""
from .dashboard_control_center_layout import RUNTIME_CONTROLS_JS
from .dashboard_swimlane_styles import SWIMLANE_DRAW_JS

_CLIENT_BOOT = r"""
function $(id) { return document.getElementById(id); }
function readSessionToken() { return document.querySelector('meta[name="coop-session-token"]')?.content || ""; }
let swimlaneAuthEpoch = 0, inViewerDomain = false;
let snapshot = null, preview = null, dirty = false, selectedNodeId = null, zoom = 1, eventStream = null, loadedSnapshotProject = "", loadedCfgSha = "";
let graph = {nodes: [], edges: [], lanes: [], width: 0, height: 0, maxCol: 0, source: "", activeTasks: 0}; const TAB_PANES = ["view-swimlane", "view-simple", "view-mobile", "view-config"];
let activeProject = new URLSearchParams(location.search).get("project") || $("project-switcher").value; function withProj(url) { return activeProject ? url + (url.includes("?") ? "&" : "?") + "project=" + encodeURIComponent(activeProject) : url; }
function esc(value) { return String(value ?? "").replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[ch])); }
"""
_CLIENT_GRAPH = r"""
function classifyStage(rawStatus, activeTasks) {
  const raw = String(rawStatus || "pending").trim(), isRunWord = /^(running|in_progress|executing|dispatched)$/i.test(raw);
  if (activeTasks > 0 && isRunWord) return {kind: "running", label: "running", tone: "var(--accent)", running: true};
  if (activeTasks === 0 && (isRunWord || /^active$/i.test(raw))) return {kind: "idle", label: "idle", tone: "var(--muted)", running: false};
  if (/^(done|completed|merged|merged_to_main|component_accepted|accepted|aligned|pass|clear)$/i.test(raw)) return {kind: "done", label: /^component_accepted$/i.test(raw) ? "accepted" : raw, tone: "var(--emerald)", running: false};
  if (/^ready$/i.test(raw)) return {kind: "ready", label: "ready · idle", tone: "var(--muted)", running: false};
  if (/^(block|blocked|failed|error|hold|stalled|paused|unaligned)/i.test(raw)) return {kind: "blocked", label: raw, tone: "var(--rose)", running: false};
  return {kind: "pending", label: raw || "pending", tone: "var(--muted)", running: false};
}
function textUnits(text) { let n = 0; for (let i = 0; i < text.length; i += 1) n += text.charCodeAt(i) > 127 ? 2 : 1; return n; }
function splitLanePiece(rest, budget, hard) {
  let used = 0, cut = 0, brk = -1;
  for (let i = 0; i < rest.length; i += 1) { const w = rest.charCodeAt(i) > 127 ? 2 : 1; if (used + w > budget) break; used += w; cut = i + 1; if (" /&-_".includes(rest[i])) brk = i; }
  const at = !hard && brk > 0 ? brk : Math.max(cut, 1);
  let piece = rest.slice(0, at).replace(/[\s/&_-]+$/, ""), next = rest.slice(at).replace(/^[\s/&_-]+/, "");
  if (!piece) { piece = rest.slice(0, Math.max(cut, 1)); next = rest.slice(piece.length); }
  return {piece: piece, rest: next};
}
function wrapLaneLabel(text) {
  let rest = String(text || "").replace(/\s+/g, " ").trim(), lines = []; while (rest && lines.length < 3) {
    if (textUnits(rest) <= 16) { lines.push(rest); break; }
    const last = lines.length === 2, part = splitLanePiece(rest, last ? 14 : 16, last);
    lines.push(last ? part.piece + "…" : part.piece); rest = last ? "" : part.rest;
  } return lines.length ? lines : [""]; }
function buildGraph(data) {
  const activeTasks = Math.max(0, Number(((data || {}).dev_execution_telemetry || {}).active_count) || 0); data = data || {}; const topo = data.swimlane_topology || {lanes: [], nodes: [], edges: [], topology_source: "empty"};
  const source = topo.topology_source || "empty", badge = $("topology-source");
  if (badge) badge.textContent = source + " · " + (topo.lanes || []).length + " lanes · " + (topo.cross_lane_edge_count || 0) + " cross-lane transitions";
  let lanes = (topo.lanes || []).map((lane) => ({id: String(lane.id || lane.label || "lane"), title: String(lane.label || lane.title || lane.id || "Lane"), variant: lane.variant || "normal"}));
  let raw = Array.isArray(topo.nodes) ? topo.nodes.map((node) => Object.assign({}, node)) : [];
  if (!lanes.length) { lanes = [{id: "project-workflow", title: String(data.project_id || "Project") + " Workflow", variant: "normal"}]; raw = [{id: "empty-workflow", lane_id: "project-workflow", col: 0, row: 0, title: "No workflow stages discovered", sublabel: source, status: "pending", depends_on: []}]; }
  const nodes = raw.map((node) => { const st = classifyStage(node.status, activeTasks); return {id: String(node.id), laneId: String(node.lane_id || lanes[0].id), col: Number(node.col) || 0, row: Number(node.row) || 0, w: 182, h: 58, title: node.title || node.id, sub: node.sublabel || node.sub || "", status: String(node.status || "pending"), stateKind: st.kind, stateLabel: st.label, stateTone: st.tone, isRunning: st.running, depends: Array.isArray(node.depends_on) ? node.depends_on.map(String) : [], meta: Object.assign({topology_source: source, sublabel: node.sublabel || ""}, node.kind ? {kind: node.kind} : {}, node.tag ? {tag: node.tag} : {}, node.meta || {})}; });
  lanes.forEach((lane) => { let maxRow = -1; nodes.forEach((node) => { if (node.laneId === lane.id) maxRow = Math.max(maxRow, node.row || 0); }); lane.h = Math.max(1, maxRow + 1) * 68 + 16; });
  const edges = (topo.edges || []).map((edge) => ({from: String(edge.from), to: String(edge.to), cross_lane: !!edge.cross_lane, dashed: !!edge.dashed, label: edge.label || ""}));
  const laid = layoutGraph(lanes, nodes, edges, source, Array.isArray(topo.phases) ? topo.phases : []); laid.activeTasks = activeTasks; return laid;
}
function portDy(idx, len) { return Math.max(-18, Math.min(18, Math.round((idx - (len - 1) / 2) * 8))); } function assignEdgePorts(nodes, edges) {
  const byId = {}; nodes.forEach((node) => { byId[node.id] = node; }); const forward = (edge) => !!(byId[edge.from] && byId[edge.to] && byId[edge.to].x > byId[edge.from].x);
  nodes.forEach((node) => {
    const out = edges.filter((edge) => edge.from === node.id && forward(edge)).sort((a, b) => (byId[a.to].y - byId[a.from].y) - (byId[b.to].y - byId[b.from].y));
    const inc = edges.filter((edge) => edge.to === node.id && forward(edge)).sort((a, b) => (byId[a.from].y - byId[a.to].y) - (byId[b.from].y - byId[b.to].y));
    out.forEach((edge, idx) => { edge.outDy = portDy(idx, out.length); }); inc.forEach((edge, idx) => { edge.inDy = portDy(idx, inc.length); });
  });
}
function layoutGraph(lanes, nodes, edges, source, phases) { const gutter = 148, colW = 272; let maxCol = 0, y = 30; const byId = {};
  lanes.forEach((lane, index) => { lane.y = y; lane.index = index; byId[lane.id] = lane; y += lane.h + 8; });
  nodes.forEach((item) => { maxCol = Math.max(maxCol, item.col || 0); const lane = byId[item.laneId] || lanes[0]; item.x = gutter + item.col * colW; item.y = lane.y + 8 + (item.row || 0) * 68; item.laneTitle = lane.title; });
  assignEdgePorts(nodes, edges); return {lanes: lanes, nodes: nodes, edges: edges, phases: phases, maxCol: maxCol, source: source, width: gutter + (maxCol + 1) * colW + 24, height: y + 12}; }
function edgePath(from, to, edge) { const port = edge || {};
  if (Math.abs(from.x - to.x) < 8) { const below = to.y >= from.y, x1 = from.x + from.w / 2, y1 = below ? from.y + from.h : from.y, x2 = to.x + to.w / 2, y2 = below ? to.y : to.y + to.h; return "M " + x1 + " " + y1 + " L " + x2 + " " + y2; }
  const forward = to.x > from.x, x1 = forward ? from.x + from.w : from.x, y1 = from.y + from.h / 2 + (port.outDy || 0);
  const x2 = forward ? to.x : to.x + to.w, y2 = to.y + to.h / 2 + (port.inDy || 0), dir = forward ? 1 : -1, sx = x1 + 8 * dir, tx = x2 - 10 * dir, span = Math.max(16, (tx - sx) * dir), bend = Math.min(60, span * 0.48);
  return "M " + x1 + " " + y1 + " L " + sx + " " + y1 + " C " + (sx + bend * dir) + " " + y1 + ", " + (tx - bend * dir) + " " + y2 + ", " + tx + " " + y2 + " L " + x2 + " " + y2;
}
"""
_CLIENT_FOCUS = r"""
function syncEdges(activeId) { const only = $("cross-lane-only") && $("cross-lane-only").checked; document.querySelectorAll("#swimlane-svg .edge-path, #swimlane-svg .edge-flow").forEach((path) => {
    const linked = !!activeId && (path.getAttribute("data-from") === activeId || path.getAttribute("data-to") === activeId), intra = path.getAttribute("data-cross") !== "1";
    path.classList.toggle("highlighted", linked && !(only && intra)); path.classList.toggle("dimmed", (activeId ? !linked : false) || (only && intra));
  });
}
function focusNode(id) { selectedNodeId = id; const near = new Set([id]);
  const item = graph.nodes.find((node) => node.id === id); (item && item.depends || []).forEach((dep) => near.add(String(dep)));
  graph.edges.forEach((edge) => { if (edge.from === id || edge.to === id) { near.add(edge.from); near.add(edge.to); } });
  document.querySelectorAll("#swimlane-svg .node-group").forEach((group) => { const on = near.has(group.getAttribute("data-id")); group.classList.toggle("dimmed", !on); group.classList.toggle("selected", group.getAttribute("data-id") === id); });
  syncEdges(id); paintPassport(item || null);
}
"""
_CLIENT_UI = r"""
function setText(id, value) { const node = $(id); if (!node) return; (node.querySelector("[data-value], strong, b") || node).textContent = String(value); }
const switcher = $("project-switcher"), quickBar = $("project-quick-bar");
let badges = {}, staleBadges = new Set(), badgeAt = {}, projectIds = [], lastSeen = "", getSeq = 0, refreshSeq = 0, refreshController = null, sseEpoch = 0, verifyingSse = -1, maxSnapRev = -1;
let clientDisposed = false, lastSchedulerMode = "", lastDispatchState = "";
function currentProjectId() {
  const sw = $("project-switcher");
  return activeProject ? String(activeProject) : (sw && sw.value ? String(sw.value) : "");
}
function updateSchedulerShortcut(mode, dispatchState) {
  const node = $("topbar-scheduler-shortcut"); if (!node) return;
  if (typeof mode === "string" && mode.trim()) lastSchedulerMode = mode.trim();
  if (typeof dispatchState === "string" && dispatchState.trim()) lastDispatchState = dispatchState.trim();
  const label = [lastSchedulerMode, lastDispatchState].filter(Boolean).join(" · ");
  node.textContent = "Scheduler: " + (label || "unknown");
}
function resetSchedulerShortcut() {
  lastSchedulerMode = ""; lastDispatchState = "";
  const node = $("topbar-scheduler-shortcut");
  if (node) node.textContent = "Scheduler: …";
}
function fillSwitcher(rows = []) {
  const ids = [...new Set(rows.map(row => row.project_id || row).filter(id => typeof id === "string"))]; if (!ids.includes(activeProject)) ids.push(activeProject);
  const changed = JSON.stringify(ids) !== JSON.stringify(projectIds);
  if (changed) { projectIds = ids; switcher.replaceChildren(...ids.map(id => new Option(id, id))); quickBar.innerHTML = ids.map(id => '<button class="proj-chip" type="button">' + esc(id) + '<span class="proj-badge"></span></button>').join(""); }
  switcher.value = activeProject;
  const total = ids.reduce((sum, id) => sum + (!staleBadges.has(id) && Number(badges[id]) > 0 ? Number(badges[id]) : 0), 0), hasStale = staleBadges.size > 0;
  Array.from(quickBar.children).forEach((chip, i) => {
    const id = ids[i], selected = id === activeProject, stale = staleBadges.has(id), count = !stale && Number(badges[id]) > 0 ? Number(badges[id]) : 0;
    chip.classList.toggle("active", selected); chip.setAttribute("aria-pressed", String(selected)); chip.title = stale ? id + " · 状态不可核验" : (badgeAt[id] ? id + " · " + new Date(badgeAt[id]).toTimeString().slice(0, 8) : id);
    chip.lastElementChild.textContent = stale ? "?" : (count > 0 ? String(count) : "");
  });
  const mobTab = document.querySelector('[data-tab="view-mobile"]');
  if (mobTab) mobTab.textContent = total > 0 || hasStale ? "任务与会话 (" + (total > 0 ? total + (hasStale ? "+?" : "") : "?") + ")" : "任务与会话";
  const todoPill = $("project-todo-pill");
  if (todoPill) {
    todoPill.textContent = "待办 " + (total > 0 ? total + (hasStale ? "+?" : "") : "?");
    todoPill.hidden = !(total > 0 || hasStale);
  }
  if (changed) window.dispatchEvent(new CustomEvent("coop:projects-discovered", {detail: {project_ids: [...ids]}}));
}
function syncArchifyLinks() {
  const href = url => withProj(String(url || "").split("?")[0]);
  const links = new Set(document.querySelectorAll('a[href*="/archify/"]'));
  ["archify-external-link", "archify-spec-link"].forEach(id => { const link = $(id); if (link) links.add(link); });
  links.forEach(link => {
    if (!link || typeof link.getAttribute !== "function") return;
    const raw = link.getAttribute("href") || link.href || "";
    if (raw) link.href = href(raw);
  });
}
function reloadArchify() {}
function render(data) {
  snapshot = data; if (data.project_id && $("project-title")) $("project-title").textContent = String(data.project_id);
  $("bound-root").textContent = data.bound_project?.target_root || data.config_view?.project_root || "";
  $("digest").title = $("digest").textContent = data.config_view?.effective_digest || "";
  updateSchedulerShortcut(data.config_view?.effective?.mode, data.mobile_sync?.dispatch_state);
  fillSwitcher(data.projects || data.registered_projects || projectIds);
  const tel = data.dev_execution_telemetry || {}, devNode = $("dev-exec-status");
  if (devNode) devNode.textContent = Number(tel.active_count) > 0 ? ("Dev Tasks: " + tel.active_count + " running (Watchdog armed)") : (tel.execution_state === "watchdog_intervened" ? ("Dev Tasks: Idle (" + tel.recent_timeout_kills + " watchdog timeout kills)") : "Dev Tasks: Idle (0 running)");
  const ownerPools = Array.isArray(data.pools), viewer = isRedactedViewerSnapshot(data) || !ownerPools;
  const pools = viewer ? [] : data.pools, watch = ((data.multi_agent_collaboration || {}).watchdog_summary) || {}, topo = data.swimlane_topology || {lanes: [], nodes: []};
  if (viewer) {
    const count = value => typeof value === "number" && Number.isFinite(value) ? value : "unknown";
    const summary = data.pools && typeof data.pools === "object" && !Array.isArray(data.pools) ? data.pools : {};
    setText("kpi-pools", count(summary.allowed_count) + "/" + count(summary.pool_count));
  } else setText("kpi-pools", pools.filter((pool) => pool.gate_status === "open" || pool.allowed).length + "/" + pools.length);
  setText("kpi-slices", (topo.nodes || []).length + " stages / " + (topo.lanes || []).length + " lanes");
  setText("kpi-watchdog", (watch.completed_count || 0) + "/" + (watch.total_invocations || 0)); setText("kpi-quorum", (topo.cross_lane_edge_count || 0) + " cross-lane");
  drawPools(pools);
  if (viewer) lockRuntime(true, true); else fillControls(data.config_view || {});
  drawSwimlanes(data);
}
async function post(path, body) {
  const device = readDevice(), headers = {"Content-Type": "application/json"};
  const token = readSessionToken();
  if (token) headers["X-Synodx-Session-Token"] = token; else if (device) headers.Authorization = "Bearer " + device;
  const response = await fetch(path, {method: "POST", credentials: "same-origin", body: JSON.stringify(body), headers: headers});
  const value = await response.json().catch(() => null);
  if (!response.ok || !value || typeof value !== "object" || Array.isArray(value) || value.ok === false || value.error != null) {
    const err = Error(value?.error || response.status || "invalid_response"); err.status = response.status; throw err;
  }
  return value;
}
function readDevice() {
  if (!readSessionToken()) for (const get of [() => localStorage.getItem("synodx_device_token"), () => sessionStorage.getItem("synodx_device_token")]) {
    try { const device = get(); if (device) return device; } catch {}
  }
  return "";
}
function notifyRemoteCfg(syncing) {
  clearPreview(); if (syncing) { cfgSyncing = true; lockRuntime(true, false); }
  if ($("impact")) { const cur = $("impact").textContent || "", cfl = conflictFields.size ? "外部已更新同字段（" + [...conflictFields].join(", ") + "），已保留你的草稿值，请核对后重新预览" : ""; $("impact").textContent = cfl || (runtimeDirty ? "配置基线已更新，已保留未提交草稿，请重新预览" : (syncing ? "配置已更新，正在同步最新基线…" : (cur.startsWith("配置已更新") ? "" : cur))); }
  window.dispatchEvent(new CustomEvent("coop:remote-config-updated", {detail: {project_id: activeProject, _fromSwimlane: true}}));
}
function hasValidBaseline(d) {
  const cv = d?.config_view, eff = cv?.effective, okN = v => typeof v === "number" && Number.isFinite(v) && v > 0;
  return !!(d && typeof d === "object" && !Array.isArray(d) && d.ok !== false && d.error == null && cv && typeof cv === "object" && !Array.isArray(cv) && cv.ok !== false && cv.error == null && eff && typeof eff === "object" && !Array.isArray(eff) && ["observe", "active"].includes(eff.mode) && okN(eff.watchdog_idle_timeout_sec) && okN(eff.watchdog_wall_timeout_sec) && eff.watchdog_wall_timeout_sec >= eff.watchdog_idle_timeout_sec);
}
function isRedactedViewerSnapshot(d) {
  return !!(d && typeof d === "object" && !Array.isArray(d) && d.ok !== false && d.error == null && (d.viewer === true || d.redacted === true || d.config_view?.redacted === true));
}
function hasAcceptableSnapshot(d) { return hasValidBaseline(d) || isRedactedViewerSnapshot(d); }
function wipePrivilegedRuntimeState(reasonText = "") {
  snapshot = null; window.__coopLastSnapshot = null; loadedSnapshotProject = ""; runtimeDirty = false; runtimeFields.clear(); conflictFields.clear(); dirtyPools.clear(); basePools.clear();
  for (const k of Object.keys(runtimeBase)) delete runtimeBase[k]; rtApplyNotices.clear(); clearPreview(); loadedCfgSha = ""; getBaselineReady = false; cfgSyncing = false;
  if ($("bound-root")) $("bound-root").textContent = "";
  if ($("digest")) $("digest").title = $("digest").textContent = "";
  if (window.__coopAlertStore && typeof window.__coopAlertStore.rec === "function" && activeProject) {
    const r = window.__coopAlertStore.rec(activeProject); r.alerts.length = 0; r.legacy.length = 0; r.unverified = false;
  }
  const alertList = $("simple-safety-alerts-list"), alertBox = $("simple-safety-alerts");
  if (alertList) alertList.innerHTML = "";
  if ($("simple-safety-alerts-count")) $("simple-safety-alerts-count").textContent = "0";
  if ($("simple-safety-bubble-count")) $("simple-safety-bubble-count").textContent = "0";
  if (alertBox) {
    if (!alertList) alertBox.innerHTML = "";
    alertBox.setAttribute("data-empty", "1"); alertBox.setAttribute("data-alert-state", "ok");
  }
  lockRuntime(true, true); const impact = $("impact"); if (impact) impact.textContent = reasonText || "";
}
function handlePrivilegedAuthFailure(status, reasonText = "") {
  if (status !== 401 && status !== 403) return false;
  swimlaneAuthEpoch++; inViewerDomain = true; wipePrivilegedRuntimeState(reasonText);
  reconnectEventSource(false);
  window.__coopInvalidateControlCenterAuth?.();
  return true;
}
function isRealAlert(a) { return typeof window !== "undefined" && typeof window.__coopIsRealAlert === "function" && window.__coopIsRealAlert(a); }
function validSmv(v) { return typeof window !== "undefined" && typeof window.__coopValidSmv === "function" && window.__coopValidSmv(v); }
function acceptSnapshot(data, fromGet = false, startSse = -1, loadSeq = 0) {
  if (!data || typeof data !== "object" || Array.isArray(data) || data.ok === false || data.error != null || data.project_id !== activeProject) return;
  const viewerSnapshot = isRedactedViewerSnapshot(data);
  if (viewerSnapshot) {
    if (!inViewerDomain) { swimlaneAuthEpoch++; inViewerDomain = true; wipePrivilegedRuntimeState(); }
    loadedSnapshotProject = activeProject; render(data); window.__coopLastSnapshot = data;
    window.dispatchEvent(new CustomEvent("coop:snapshot-updated", {detail: data})); lockRuntime(true, true);
    lastSeen = new Date().toTimeString().slice(0, 8); setConnection("已同步 · " + lastSeen, "badge-ok"); return;
  }
  if (!fromGet && inViewerDomain) return;
  if (isRtApplying()) return;
  if (fromGet && !hasValidBaseline(data)) return;
  const rev = Number.isInteger(data.snapshot_seq) ? data.snapshot_seq : null;
  if (rev != null && rev < maxSnapRev) return; if (rev != null) maxSnapRev = rev;
  if (fromGet && inViewerDomain) inViewerDomain = false;
  const nextSha = JSON.stringify([data.config_view?.effective_digest || "", data.config_view?.project_sha256 || "", data.config_view?.effective || {}, data.scheduler_routing || null]);
  const smv = data.simple_mode_view, smvOk = validSmv(smv), alertList = smvOk ? smv.safety_alerts : null;
  const realAlerts = (Array.isArray(smv?.safety_alerts) ? smv.safety_alerts : []).filter(isRealAlert);
  const staleInterleaved = fromGet && startSse < sseEpoch, store = window.__coopAlertStore;
  const prevRec = store && typeof store.rec === "function" ? store.rec(activeProject) : null;
  let willVerify = false;
  if (!fromGet) {
    sseEpoch++;
    const baseAlerts = prevRec ? prevRec.alerts : [], inIds = {};
    (alertList || []).forEach(a => { inIds[a.alert_id] = true; });
    const dropped = !!(baseAlerts.length && (!alertList || baseAlerts.some(a => !inIds[a.alert_id])));
    const cfgChangedNow = loadedSnapshotProject === activeProject && loadedCfgSha && nextSha !== loadedCfgSha;
    const blocked = !getBaselineReady || cfgSyncing || !hasValidBaseline(data) || (cfgChangedNow && rev == null);
    willVerify = !!(dropped || blocked) && verifyingSse !== sseEpoch;
  } else if (staleInterleaved) {
    const prevAlerts = prevRec ? prevRec.alerts : [];
    const same = smvOk && realAlerts.length === (alertList ? alertList.length : 0) && store && store.sameAlerts(prevAlerts, realAlerts);
    const need = !getBaselineReady || cfgSyncing || !smvOk || Boolean(prevRec && prevRec.unverified) || !same;
    willVerify = !!need && (verifyingSse !== sseEpoch || loadSeq >= (prevRec ? prevRec.inFlightSeq : 0));
  }
  if (store) store.ingest(activeProject, smv, {fromGet, seq: loadSeq, staleInterleaved, needsVerify: willVerify});
  data = {...data, _alertIngested: true};
  if (staleInterleaved) {
    if (!getBaselineReady || (loadedCfgSha && nextSha !== loadedCfgSha)) notifyRemoteCfg(true);
    if (willVerify) { verifyingSse = sseEpoch; refresh(); }
    return;
  }
  const cfgChanged = loadedSnapshotProject === activeProject && loadedCfgSha && nextSha !== loadedCfgSha;
  if (!fromGet && (!getBaselineReady || cfgSyncing || !hasValidBaseline(data) || (cfgChanged && rev == null))) {
    const safeBase = inViewerDomain || snapshot?.project_id !== activeProject || isRedactedViewerSnapshot(snapshot) || isRedactedViewerSnapshot(data) ? {config_view: {}, pools: []} : {config_view: snapshot?.config_view || {}, pools: Array.isArray(snapshot?.pools) ? snapshot.pools : []};
    render({...data, ...safeBase}); lockRuntime(true, false);
    if (getBaselineReady) notifyRemoteCfg(true);
    if (willVerify) { verifyingSse = sseEpoch; refresh(); }
    return;
  }
  if (willVerify) { verifyingSse = sseEpoch; refresh(); }
  getBaselineReady = true; cfgSyncing = false; loadedSnapshotProject = activeProject; loadedCfgSha = nextSha; render(data);
  window.__coopLastSnapshot = data;
  window.dispatchEvent(new CustomEvent("coop:snapshot-updated", {detail: data}));
  lockRuntime(false, false);
  if (cfgChanged) notifyRemoteCfg(false);
  lastSeen = new Date().toTimeString().slice(0, 8); setConnection("已同步 · " + lastSeen, "badge-ok");
}
window.__coopDashboardRender = data => acceptSnapshot(data, false, -1);
async function refresh() {
  if (clientDisposed || isRtApplying()) return;
  if (runtimeDirty || preview) { clearPreview(); if (runtimeDirty && !conflictFields.size && $("impact")) $("impact").textContent = "其他配置已更新，已保留未提交草稿，请重新预览"; }
  if (refreshController && typeof refreshController.abort === "function") refreshController.abort();
  refreshController = typeof AbortController === "function" ? new AbortController() : null;
  const controller = refreshController;
  const seq = ++refreshSeq, reqAuthEpoch = swimlaneAuthEpoch, startSse = sseEpoch, proj = activeProject, device = readDevice();
  const loadSeq = window.__coopAlertStore ? window.__coopAlertStore.beginLoad(proj) : 0;
  window.dispatchEvent(new CustomEvent("coop:snapshot-loading", {detail: {project_id: proj, _storeHandled: true}}));
  const token = readSessionToken();
  const headers = token ? {"X-Synodx-Session-Token": token} : (device ? {Authorization: "Bearer " + device} : {});
  const fetchOpts = {cache: "no-store", credentials: "same-origin", headers};
  if (controller) fetchOpts.signal = controller.signal;
  try {
    const response = await fetch(withProj("/api/v1/snapshot"), fetchOpts);
    if (reqAuthEpoch !== swimlaneAuthEpoch) return;
    if (!response.ok) { if (response.status === 401 || response.status === 403) throw Object.assign(Error("auth_required"), {status: response.status}); throw Error("Snapshot unavailable"); }
    const data = await response.json();
    if (reqAuthEpoch !== swimlaneAuthEpoch) return;
    if (!hasAcceptableSnapshot(data) || data.project_id !== proj) throw Error(data?.error || "Invalid snapshot baseline");
    if (seq === refreshSeq && proj === activeProject) acceptSnapshot(data, true, startSse, loadSeq);
  } catch (error) {
    if (error && error.name === "AbortError") return;
    if (reqAuthEpoch !== swimlaneAuthEpoch) return;
    if (handlePrivilegedAuthFailure(error?.status)) { disconnected(); return; }
    else if (/auth|token|session|role|pair|cookie/i.test(String(error?.message || ""))) { swimlaneAuthEpoch++; inViewerDomain = true; wipePrivilegedRuntimeState(); window.__coopInvalidateControlCenterAuth?.(); disconnected(); }
    if (seq === refreshSeq && proj === activeProject) { getBaselineReady = false; lockRuntime(true, false); disconnected(); if (window.__coopAlertStore) window.__coopAlertStore.failLoad(proj, loadSeq); window.dispatchEvent(new CustomEvent("coop:snapshot-error", {detail: {project_id: activeProject, _storeHandled: true}})); }
  } finally {
    if (refreshController === controller) refreshController = null;
  }
}
window.__coopToast = (text, kind, actionTab) => {
  const toast = $("global-action-toast"); toast.className = "global-toast " + (kind || ""); toast.textContent = text;
  if (actionTab) {
    const button = document.createElement("button"); button.textContent = "前往配置中心查看审计结果";
    button.onclick = () => {
      window.__coopActivateTab(actionTab);
      if (typeof window.__coopRevealSettingsTarget === "function") window.__coopRevealSettingsTarget("audit-result");
      const target = $("audit-result");
      if (!target) return;
      const details = target.closest ? target.closest("details") : null;
      if (details) details.open = true;
      if (typeof target.focus === "function") target.focus();
    };
    toast.appendChild(button);
  }
};
async function onAudit() {
  const stream = eventStream; window.__coopToast("正在执行文档审计…");
  try {
    const audit = await post("/api/v1/docs/audit", {project_id: activeProject}); if (stream !== eventStream) return;
    $("audit-result").innerHTML = auditCards(audit); window.__coopToast(audit.aligned ? "文档审计通过" : "文档审计需复核", audit.aligned ? "ok" : "err", "view-config");
  } catch (error) {
    if (stream !== eventStream) return; $("audit-result").textContent = String(error); window.__coopToast("文档审计失败", "err", "view-config");
  }
}
window.__coopActivateTab = tabId => {
  if (!TAB_PANES.includes(tabId)) return;
  if (document.body.classList.contains("ui-simple") && tabId === "view-config") return;
  TAB_PANES.forEach(id => $(id).classList.toggle("hidden", id !== tabId));
  document.querySelectorAll("[data-tab]").forEach(button => {
    const selected = button.dataset.tab === tabId;
    button.classList.toggle("active", selected); button.setAttribute("aria-selected", String(selected));
  });
  window.dispatchEvent(new CustomEvent("coop:tab-activated", {detail: {tab_id: tabId}}));
};
function changeProject(id, notify) {
  if (!id || id === activeProject) return;
  activeProject = id; loadedSnapshotProject = ""; loadedCfgSha = ""; getBaselineReady = false; cfgSyncing = false; getSeq++; refreshSeq++; if (refreshController && typeof refreshController.abort === "function") refreshController.abort(); sseEpoch = 0; verifyingSse = -1; maxSnapRev = -1;
  resetSchedulerShortcut();
  fillSwitcher(projectIds);
  const chip = quickBar.children[projectIds.indexOf(id)];
  if (chip && quickBar.clientWidth) quickBar.scrollLeft = Math.max(0, (chip.offsetLeft || 0) - (quickBar.clientWidth - (chip.offsetWidth || 0)) / 2);
  history.replaceState(null, "", withProj(location.pathname || "/") + (location.hash || ""));
  dirty = runtimeDirty = false; runtimeFields.clear(); dirtyPools.clear(); basePools.clear(); conflictFields.clear(); for (const k of Object.keys(runtimeBase)) delete runtimeBase[k]; selectedNodeId = null; snapshot = null; lastSeen = "";
  clearPreview(); lockRuntime(true, true); $("swimlane-svg")?.replaceChildren(); paintPassport(null);
  for (const k of ["kpi-pools", "kpi-slices", "kpi-watchdog", "kpi-quorum"]) setText(k, "…");
  $("project-title").textContent = id; $("digest").title = "";
  if ($("topology-source")) $("topology-source").textContent = "loading…";
  if ($("dev-exec-status")) $("dev-exec-status").textContent = "Dev Tasks: …";
  for (const key of ["audit-result", "impact", "bound-root", "digest"]) $(key).textContent = "";
  window.__coopToast(""); syncArchifyLinks(); connectEvents();
  if (notify) window.dispatchEvent(new CustomEvent("coop:project-changed", {detail: {project_id: id}}));
  else switcher.dispatchEvent(new Event("change", {bubbles: true}));
}
function setConnection(text, kind) { const node = $("connection"); node.textContent = text; node.className = "badge " + kind; }
function disconnected() { setConnection("连接中断（保留最后状态）" + (lastSeen ? " · " + lastSeen : ""), "badge-warn"); }
function reconnectEventSource(allowReconnect = true) {
  eventStream?.close(); eventStream = null;
  if (!allowReconnect || clientDisposed) return;
  connectEvents();
}
function connectEvents() {
  eventStream?.close(); const stream = eventStream = new EventSource(withProj("/api/v1/events"));
  const listen = (name, fn) => stream.addEventListener(name, event => { if (stream === eventStream) fn(event); });
  setConnection("连接中…", "badge-warn"); stream.onerror = () => { if (stream === eventStream) disconnected(); };
  listen("snapshot", event => { try { acceptSnapshot(JSON.parse(event.data), false, -1); } catch { refresh(); } });
  listen("delta", event => {
    try {
      const parsed = JSON.parse(event?.data || "{}");
      const eventType = String(parsed?.event_type || "");
      if (eventType === "telemetry_updated") {
        window.dispatchEvent(new CustomEvent("coop:telemetry-updated", {detail: {project_id: parsed.project_id || activeProject, revision: parsed.revision || ""}}));
      }
      if (eventType.includes("config")) notifyRemoteCfg(true);
    } catch {}
    refresh();
  });
  listen("caught_up", refresh);
  listen("resync_required", () => { setConnection("重同步中", "badge-warn"); notifyRemoteCfg(true); refresh(); });
  refresh();
}
function bindDisclosure(id, host, css, inverted, labels) {
  const button = $(id); button.onclick = () => { const expanded = host.classList.toggle(css) !== inverted; button.setAttribute("aria-expanded", String(expanded)); button.textContent = labels[Number(expanded)]; };
}
bindDisclosure("sidebar-toggle", document.body, "nav-collapsed", true, ["展开导航", "收起导航"]);
bindDisclosure("btn-toggle-passport", document.querySelector(".swimlane-layout"), "passport-collapsed", true, ["展开详情", "收起详情"]);
bindDisclosure("mobile-more-toggle", document.querySelector(".topbar"), "more-open", false, ["更多", "收起"]);
function setZoom(value) { zoom = value; applyZoom(); }
$("zoom-in").onclick = () => setZoom(Math.min(2.4, zoom + 0.15)); $("zoom-out").onclick = () => setZoom(Math.max(0.1, zoom - 0.15));
$("zoom-reset").onclick = () => setZoom(1); $("btn-fit-swimlane").onclick = () => setZoom(document.querySelector(".svg-viewport").clientWidth / graph.width);
$("cross-lane-only").onchange = () => syncEdges(selectedNodeId);
document.querySelectorAll("[data-tab]").forEach(button => button.onclick = () => window.__coopActivateTab(button.dataset.tab));
quickBar.onclick = event => {
  const i = Array.from(quickBar.children).indexOf(event.target.closest(".proj-chip"));
  if (i >= 0) { switcher.value = projectIds[i]; switcher.dispatchEvent(new Event("change", {bubbles: true})); }
};
const onSwitcherChange = () => changeProject(switcher.value, true);
const onProjectChanged = event => changeProject(event.detail?.project_id, false);
const onProjectBadges = event => { badges = event.detail.badges || event.detail; staleBadges = new Set(event.detail.stale || []); badgeAt = event.detail.updated_at || {}; fillSwitcher(projectIds); };
const onSchedulerStatus = event => {
  const detail = event && event.detail ? event.detail : {};
  if (Object.prototype.hasOwnProperty.call(detail, "project_id") && detail.project_id !== undefined && detail.project_id !== null) {
    if (String(detail.project_id) !== currentProjectId()) return;
  }
  const mode = detail.project_mode !== undefined && detail.project_mode !== null ? detail.project_mode : detail.mode;
  const dispatchState = detail.dispatch_state !== undefined && detail.dispatch_state !== null ? detail.dispatch_state : detail.dispatchState;
  updateSchedulerShortcut(mode, dispatchState);
};
function handleAuthChanged(event) {
  swimlaneAuthEpoch++; wipePrivilegedRuntimeState();
  const allowReconnect = !["coop:logout", "coop:devices-changed"].includes(event?.type) || !!(readSessionToken() || readDevice());
  if (!allowReconnect) { inViewerDomain = true; disconnected(); }
  reconnectEventSource(allowReconnect);
}
const onPaired = handleAuthChanged;
const onAuthChanged = handleAuthChanged;
const onLogout = handleAuthChanged;
const onAuthStorage = event => { if (event && event.key && /auth|token|session|role|pair|cookie/i.test(event.key)) handleAuthChanged(event); };
const onConfigAppliedLock = () => { cfgSyncing = true; lockRuntime(true, false); clearPreview(); };
switcher.addEventListener("change", onSwitcherChange);
window.addEventListener("coop:project-changed", onProjectChanged);
window.addEventListener("coop:project-badges", onProjectBadges);
window.addEventListener("coop:scheduler-status-updated", onSchedulerStatus);
window.addEventListener("coop:paired", onPaired);
window.addEventListener("coop:auth-changed", onAuthChanged);
window.addEventListener("coop:logout", onLogout);
window.addEventListener("coop:devices-changed", onAuthChanged);
window.addEventListener("storage", onAuthStorage);
window.addEventListener("coop:config-applied", onConfigAppliedLock);
window.addEventListener("coop:config-applied", () => { dirty = false; refresh().catch(() => {}); });
$("audit").onclick = onAudit;
function releaseClientResources() {
  clientDisposed = true;
  refreshSeq++;
  if (refreshController && typeof refreshController.abort === "function") refreshController.abort();
  refreshController = null;
  try { eventStream?.close(); } catch (error) {}
  eventStream = null;
  if (switcher && typeof switcher.removeEventListener === "function") switcher.removeEventListener("change", onSwitcherChange);
  if (typeof window.removeEventListener === "function") {
    window.removeEventListener("coop:project-changed", onProjectChanged);
    window.removeEventListener("coop:project-badges", onProjectBadges);
    window.removeEventListener("coop:scheduler-status-updated", onSchedulerStatus);
    window.removeEventListener("coop:paired", onPaired);
    window.removeEventListener("coop:auth-changed", onAuthChanged);
    window.removeEventListener("coop:logout", onLogout);
    window.removeEventListener("coop:devices-changed", onAuthChanged);
    window.removeEventListener("storage", onAuthStorage);
    window.removeEventListener("coop:config-applied", onConfigAppliedLock);
  }
  if (quickBar) quickBar.onclick = null;
  if ($("audit")) $("audit").onclick = null;
}
if (window.__coopCore?.registerCleanup) window.__coopCore.registerCleanup(releaseClientResources);
else if (typeof window.addEventListener === "function") window.addEventListener("pagehide", releaseClientResources);
lockRuntime(true, false);
syncArchifyLinks();
connectEvents();
"""
def get_dashboard_client_js() -> str:
    """Return the vanilla swimlane studio client script."""
    parts = (_CLIENT_BOOT, _CLIENT_GRAPH, SWIMLANE_DRAW_JS, _CLIENT_FOCUS, RUNTIME_CONTROLS_JS, _CLIENT_UI)
    return "\n".join(part.strip("\n") for part in parts)
