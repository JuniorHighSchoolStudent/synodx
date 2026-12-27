"""Zero-build mobile PWA shell: manifest, network-only worker, and sync views."""

from urllib.parse import quote

from .dashboard_mobile_voice_ui import get_mobile_voice_and_autopair_js, get_mobile_voice_css, render_mobile_voice_panel_html
from .dashboard_session_ui import render_session_manager_pane_html

_ICON_SVG = "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='12' fill='#0f172a'/><path d='M18 42h28M32 16v26' stroke='#38bdf8' stroke-width='6' fill='none'/></svg>"

_SERVICE_WORKER_JS = r"""
"use strict";
self.addEventListener("install", (event) => { event.waitUntil(self.skipWaiting()); });
self.addEventListener("activate", (event) => { event.waitUntil(self.clients.claim()); });
self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url), accept = event.request.headers.get("accept") || "";
  if (accept.indexOf("text/event-stream") !== -1) { event.respondWith(fetch(event.request)); return; }
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/archify/')) { event.respondWith(fetch(event.request)); return; }
  event.respondWith(fetch(event.request));
});
""".strip() + "\n"

_MOBILE_CSS = r"""
.stale-banner { display: block; margin: 0 0 12px; padding: 12px 14px; background: #9a3412; color: #fffbeb; font-weight: 700; border: 2px solid #fbbf24; } .stale-banner.hidden { display: none; }
.mobile-grid { display: grid; gap: 12px; } .stage-mobile-list { display: grid; gap: 10px; }
.inbox-card, .qr-box { background: var(--panel, #fff); color: var(--ink, #0f172a); border: 1px solid var(--line, #d6e0ee); border-radius: 14px; padding: 12px; }
.diff-block { margin: 0 0 8px; } .diff-block pre { overflow-x: auto; margin: 8px 0 0; padding: 8px; white-space: pre; font-family: ui-monospace, "Cascadia Mono", monospace; background: var(--panel-2, #f8fafd); }
.qr-box svg { display: block; max-width: 240px; height: auto; background: #fff; } #pair-qr-host svg { margin: 0 auto; }
#mobile-recent-feedback { display: grid; gap: 8px; margin-top: 8px; } #mobile-recent-feedback .recent-item { padding: 8px 10px; border-radius: 12px; background: var(--panel-2, #f8fafc); }
.mob-approval-card .mob-approval-actions { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-top: 8px; }
.mob-approval-card .mob-approval-actions button { min-height: 44px; }
.mob-approval-card .mob-approval-scope-note { margin: 6px 0 0; font-size: 12px; color: var(--muted, #475569); }
.mob-approval-confirm { margin-top: 8px; padding: 10px 12px; border-radius: 10px; border: 1px solid var(--warning-border, #d97706); background: var(--panel, #fff); color: var(--ink, #0f172a); }
.mob-approval-confirm.hidden { display: none; }
.mob-approval-confirm-text { margin: 0 0 8px; font-size: 13px; }
.mob-approval-confirm-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.mob-approval-confirm-actions button { min-height: 44px; }
@media (max-width: 420px) { .mob-approval-card .mob-approval-actions { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 820px) { body.remote-phone[data-paired-mobile="1"] #mobile-pairing-box { display: none; } body.remote-phone:not([data-paired-mobile="1"]) #mobile-pairing-box > :not(details) { display: none; } body.remote-phone:not([data-paired-mobile="1"]) #mobile-pairing-box details > summary { font-size: 0; } body.remote-phone:not([data-paired-mobile="1"]) #mobile-pairing-box details > summary::after { content: "未配对？扫码或输入配对码"; font-size: 15px; font-weight: 700; } }
""".strip("\n")

_MOBILE_PANE = r"""
<section id="view-mobile" class="tab-pane hidden" aria-label="Mobile Sync, Action Inbox and Pairing">
  <div id="mobile-stale-banner" class="stale-banner hidden" role="status">Connection lost — state frozen at last verified revision</div>
  <div class="mobile-subtabs" role="tablist" aria-label="任务与会话视图切换">
    <button type="button" class="mobile-subtab is-active" role="tab" aria-selected="true" data-mobile-subview="inbox">待办、派发与手机互联</button>
    <button type="button" class="mobile-subtab" role="tab" aria-selected="false" data-mobile-subview="sessions">会话与语义收敛</button>
  </div>
  <div class="mobile-subview" data-mobile-panel="inbox">
    <div class="mobile-grid">
      <header class="mobile-hero"><div class="hero-status"><span id="mobile-dispatch-badge" class="badge">dispatch: active</span> <span id="mobile-cursor-badge" class="badge">cursor: initial</span> <p id="mobile-action-status" class="muted" role="status"></p></div><details class="mobile-fold hero-fold"><summary>派发控制</summary><div class="hero-actions"><button id="btn-pause-dispatch" type="button">⏸ 暂停派发</button> <button id="btn-resume-dispatch" type="button">▶ 恢复派发</button> <button id="btn-refresh-inbox" type="button">↻ 刷新</button> <button id="btn-mobile-logout" class="btn-danger-outline" type="button">退出本机</button></div></details></header>
      <div class="mobile-workspace">
        <div class="mobile-col-main"><section class="inbox-card" aria-label="Owner Action Inbox"><h2>📥 待你处理</h2><label>范围 <select id="mobile-inbox-scope"><option value="current">当前项目</option><option value="all">全部项目</option></select></label><div id="mobile-inbox-list"><p class="empty-state">暂无待处理审批</p></div><h3>最近提交与反馈</h3><div id="mobile-recent-feedback"><p class="empty-state">暂无最近提交</p></div></section><!-- voice-slot --></div>
        <div class="mobile-col-side"><section id="mobile-pairing-box" class="qr-box" aria-label="Zero-trust device pairing"><h2>📱 手机扫码互联</h2><p class="pair-guide">用 Android 手机相机直接扫码打开网页控制（无需安装 App，扫一次 30 天免再扫）</p><div class="pair-row"><label>扫码地址 <select id="pair-endpoint-select"><option value="">自动选择推荐地址</option></select></label> <label>Role <select id="pair-role"><option>owner</option><option>operator</option><option>viewer</option></select></label> <button id="btn-create-pair-qr" class="btn-primary" type="button">生成扫码二维码</button> <p id="pair-expiry" class="badge">QR expires in 60s</p></div><div id="pair-qr-host"></div><!-- tunnel-slot --><ul id="paired-devices-list"></ul><details class="mobile-fold"><summary>手动输入配对码（备用）</summary><form id="pair-exchange"><label>Challenge id <input id="pair-cid" autocomplete="off"></label> <label>Pairing code <input id="pair-code" autocomplete="off"></label> <button id="btn-complete-pair" type="submit">完成配对</button></form></details></section></div>
      </div>
      <details class="mobile-fold"><summary>📋 阶段进度总览（点击展开）</summary><div id="mobile-stage-list" class="stage-mobile-list"></div></details>
      <details class="mobile-fold"><summary>🔍 代码变更 Diff 与设备数（点击展开）</summary><div id="mobile-diff-list"></div></details>
    </div>
  </div>
  <div class="mobile-subview hidden" data-mobile-panel="sessions">__SESSION_MANAGER_PANE__</div>
</section>
""".strip("\n")

_CLIENT_JS = r"""
  let pairedCount = 0, cursor = "1", source = null, countdown = 0, turnPoll = 0, pollMs = 0, epochSeq = 0, reqClock = 0, paintPending = false, fallback = null, intakesTriedProj = "", knownIds = [];
  const revisions = new Map(), counts = Object.create(null), countAt = Object.create(null), staleCounts = new Set(), projStamp = Object.create(null), inflight = new Map(), queuedIds = new Set(), cycleResults = new Map(), lastGood = new Map(), lastHelps = new Map(), helpDrafts = new Map(), lockedApprovals = new Set(), inflightApprovals = new Set(), pendingApprovalConfirm = new Map();
  function scoped(url, id) { return id ? url + (url.includes("?") ? "&" : "?") + "project=" + encodeURIComponent(id) : url; }
  function showStale() { if (!document.body?.dataset.pairingMobile) byId("mobile-stale-banner")?.classList.remove("hidden"); }
  function clearStale() { byId("mobile-stale-banner")?.classList.add("hidden"); }
  function fail(error) { status(error?.message); }
  function idempotencyKey() { return window.crypto?.getRandomValues?.(new Uint32Array(4)).join("-") || "mob-" + Date.now() + "-" + Math.random().toString(36).slice(2); }
  function projectBadge(id) { return '<span class="badge">[' + esc(id || "unknown") + ']</span>'; }
  function inboxCard(item, id) { const options = (item.options || []).map((opt) => "<option value=\"" + esc(opt) + "\">" + esc(opt) + "</option>").join(""); return "<article class=\"inbox-card\" data-project=\"" + esc(id) + "\" data-help=\"" + esc(item.help_id) + "\">" + projectBadge(id) + "<h3>" + esc(item.title || item.help_id) + "</h3><p>" + esc(item.question || "") + "</p><label>Option <select class=\"help-option\">" + options + "</select></label><label>Note <input class=\"help-note\" type=\"text\" maxlength=\"500\"></label>" + '<label><input class="crystallize-lesson" type="checkbox"> Crystallize answer as draft Lesson (unverified)</label>' + "<button class=\"btn-resolve-help btn-primary\" type=\"button\">提交决定</button></article>"; }
  function renderDiff(files) { const host = byId("mobile-diff-list"); if (!host) return; const blocks = (files || []).map((f) => "<details class=\"diff-block\"><summary>" + esc(f.path) + " +" + esc(f.additions) + " -" + esc(f.deletions) + "</summary><pre>" + esc(f.patch || "") + "</pre></details>").join(""); host.innerHTML = "<p class=\"badge\">paired devices: " + esc(pairedCount) + "</p>" + (blocks || "<p class=\"empty-state\">暂无代码变更</p>"); }
  function approvalCardKey(projectId, turnId, digest) { return String(projectId || "") + ":" + String(turnId || "") + ":" + String(digest || ""); }
  function approvalScopeText(action, turn) {
    const pid = turn?.project_id || "当前项目", sess = turn?.session_id || turn?.session || "默认会话", perm = turn?.permission || turn?.perm || "default", pool = turn?.approved_pool || turn?.frozen_pool || "unknown", model = turn?.approved_model || turn?.frozen_model_id || "unknown";
    if (action === "allow_session") return "本会话允许：对同项目(" + pid + ")、同会话(" + sess + ")、同模式/权限(" + perm + ")、同执行器(" + pool + "/" + model + ")与当前版本签发同绑定会话授权（默认上限 30 分钟 / 1800 秒或 20 次，以服务端实际核发为准，可随时撤销；不展示剩余次数）。";
    if (action === "deny") return "拒绝：拒绝后服务端核实将取消该回合。";
    return "允许一次：仅允许本次回合执行一次，不签发会话授权。";
  }
  function approvalCard(turn) {
    const {project_id, turn_id, approval_digest, mode, prompt} = turn, unv = !!(turn._unverifiedPid || !project_id || !approval_digest), shownPid = turn._unverifiedPid ? "" : project_id, ro = !!turn._viewerReadonly;
    const exp = turn.approval_expires_at ?? turn.expires_at ?? "", pool = turn.approved_pool || turn.frozen_pool || "unknown", model = turn.approved_model || turn.frozen_model_id || "unknown", sess = turn.session_id || turn.session || "", perm = turn.permission || turn.perm || "";
    const expired = Number(exp) > 0 && (Date.now() / 1000) > Number(exp), key = approvalCardKey(project_id, turn_id, approval_digest), locked = lockedApprovals.has(key);
    const bodyText = prompt ? esc(prompt) : "（只读脱敏）";
    const identity = ' data-project="' + esc(shownPid) + '" data-turn="' + esc(turn_id) + '" data-digest="' + esc(approval_digest) + '"';
    const attrs = ' data-project="' + esc(shownPid) + '" data-turn="' + esc(turn_id) + '" data-digest="' + esc(approval_digest) + '" data-perm="' + esc(perm) + '" data-pool="' + esc(pool) + '" data-model="' + esc(model) + '" data-session="' + esc(sess) + '"' + (unv ? ' data-unverified="1"' : '') + (ro ? ' data-readonly="1"' : '') + (expired ? ' data-expired="1"' : '') + (locked ? ' data-approval-locked="1"' : '') + ((unv || ro || expired || locked) ? ' disabled' : '');
    const statusMsg = ro ? "只读身份，审批操作已禁用" : (unv ? "缺少原始项目身份核验，审批已禁止" : (expired ? "审批已过期，请重新发起审批" : ""));
    const cardFlags = (expired ? ' data-expired="1"' : '') + (unv ? ' data-unverified="1"' : '') + (ro ? ' data-readonly="1"' : '') + (locked ? ' data-approval-locked="1"' : '');
    return '<article class="mob-approval-card"' + identity + ' data-expires-at="' + esc(exp) + '"' + cardFlags + '>' + projectBadge(shownPid) + " <strong>" + TURN_LABEL.awaiting_approval + "</strong><p>" + esc(mode || "unknown") + " · " + esc(pool) + " / " + esc(model) + (sess ? " · " + esc(sess) : "") + (perm ? " · " + esc(perm) : "") + "</p><p>" + bodyText + '</p><p class="mob-approval-scope-note">默认会话授权上限：30 分钟 / 20 次（以服务端实际核发为准）</p><div class="mob-approval-actions"><button type="button" class="btn-primary" data-approve-action="allow_once"' + attrs + '>✓ 允许一次</button><button type="button" class="btn-secondary" data-approve-action="allow_session"' + attrs + '>⟳ 本会话允许</button><button type="button" class="btn-danger-outline" data-approve-action="deny"' + attrs + '>✕ 拒绝</button></div><div class="mob-approval-confirm hidden" role="region" aria-label="审批二次确认"><p class="mob-approval-confirm-text"></p><div class="mob-approval-confirm-actions"><button type="button" class="btn-primary" data-approval-confirm="1"' + identity + '>确认提交</button><button type="button" data-approval-cancel="1">取消</button></div></div><p role="status" class="submit-feedback">' + esc(statusMsg) + "</p></article>";
  }
  function renderStages(snapshot) { const topo = snapshot?.swimlane_topology, host = byId("mobile-stage-list"); if (!topo || !host) return; const lanes = {}, groups = {}; (topo.lanes || []).forEach((l) => { lanes[String(l.id)] = l.label || l.title || l.id; }); (topo.nodes || []).forEach((n) => { const s = String(n.status || "pending"); (groups[s] = groups[s] || []).push(n); }); host.innerHTML = Object.keys(groups).map((s) => "<p class=\"stage-kicker\">" + esc(s) + "</p>" + groups[s].map((n) => "<article class=\"stage-chip\"><strong>" + esc(n.title || n.label || n.id) + "</strong><span>" + esc(lanes[String(n.lane_id)] || n.lane_id || "") + " · " + esc(s) + "</span></article>").join("")).join("") || "<p class=\"empty-state\">暂无阶段进度</p>"; }
  const TURN_LABEL = {awaiting_approval: "等待审批", queued: "⏳ 排队中", running: "⚡ 执行中", completed: "✅ 已回复", failed: "❌ 执行失败", cancelled: "🛑 已取消"};
  function turnMeta(t) { const bits = [t.mode || ""]; if (t.selected_pool) bits.push(t.selected_pool + (t.selected_model ? " / " + t.selected_model : "")); if (t.duration_ms != null && t.duration_ms !== "" && Number.isFinite(Number(t.duration_ms))) bits.push((Number(t.duration_ms) / 1000).toFixed(1) + "s"); return bits.filter(Boolean).map(esc).join(" · "); }
  function failoverNote(turn) { const switches = Array.isArray(turn.failover_switches) ? turn.failover_switches.filter((i) => i && i.switch_seq) : []; if (!switches.length) return ""; const hops = switches.map((i) => esc(i.from_pool || "") + (i.from_model ? " / " + esc(i.from_model) : "") + " → " + esc(i.to_pool || "") + (i.to_model ? " / " + esc(i.to_model) : "")).join("；"); const tail = turn.failover_exhausted ? "自动切换后仍未成功" : (turn.status === "cancelled" ? "切换后已取消" : (turn.status === "completed" ? "已切换并完成" : (turn.status === "failed" ? "切换后执行失败" : "已切换，执行中"))); return "<p class=\"turn-failover\" role=\"status\">⚠️ 执行器自动切换 " + switches.length + " 次：" + hops + "；" + tail + "</p>"; }
  function turnCard(turn) {
    const pid = turn._unverifiedPid ? "" : turn.project_id, id = esc(turn.turn_id || ""), status = String(turn.status || ""), live = status === "queued" || status === "running";
    const extra = turn.reply_text ? "<pre class=\"turn-reply\">" + esc(turn.reply_text) + "</pre>" : (turn.failure_reason ? "<p class=\"turn-error\">" + esc(turn.failure_reason) + "</p>" : (turn.error_code ? "<p class=\"turn-error\">" + esc(turn.error_code) + "</p>" : ""));
    const cancel = live ? "<button type=\"button\" class=\"btn-cancel-turn\" data-turn=\"" + id + "\" data-project=\"" + esc(pid) + "\"" + (turn._unverifiedPid ? " data-unverified=\"1\" disabled" : "") + ">取消</button>" : "";
    return "<article class=\"recent-item turn-card\" data-turn=\"" + id + "\">" + projectBadge(pid) + "<span class=\"turn-pill " + esc(status) + "\">" + esc(TURN_LABEL[status] || status) + "</span><p class=\"turn-meta\">" + turnMeta(turn) + "</p>" + failoverNote(turn) + "<p class=\"turn-prompt\">" + esc(turn.prompt || "") + "</p>" + extra + cancel + "</article>";
  }
  function watchTurns(rows) {
    const live = (rows || []).some((r) => r && (r.status === "queued" || r.status === "running" || r.status === "awaiting_approval")), ms = live ? 3000 : 15000;
    if (document.hidden) { window.clearInterval(turnPoll); turnPoll = pollMs = 0; return; }
    if (!turnPoll || pollMs !== ms) { window.clearInterval(turnPoll); pollMs = ms; turnPoll = window.setInterval(refreshRecent, ms); }
  }
  function dispatchControls(id, locked) { for (const [action, label] of [["pause", "⏸ 暂停"], ["resume", "▶ 恢复"]]) { const b = byId("btn-" + action + "-dispatch"); if (b) { b.disabled = locked; b.textContent = label + "（" + (id || "默认项目") + "）"; } } }
  async function loadProject(id, signal) {
    const isId = v => typeof v === "string" && !!v.trim() && v.trim() === v;
    const pKeys = window.__coopMobileRoutingHook?.pendingKeys?.(id) || [], pSet = new Set(pKeys), q12 = "/api/v1/turns?limit=12" + (pKeys.length ? "&check_keys=" + encodeURIComponent(pKeys.join(",")) : "");
    const [box, page] = await Promise.all([send(scoped("/api/v1/inbox", id), undefined, signal), send(scoped(q12, id), undefined, signal)]);
    const hasPending = Array.isArray(page?.pending_approvals), body = ((!hasPending || (pKeys.length && (!page?.key_lookup || typeof page.key_lookup !== "object"))) && page?.turns?.length >= 12) ? await send(scoped("/api/v1/turns?limit=100", id), undefined, signal) : page;
    const turns = body?.turns || body?.items || body, extra = hasPending ? page.pending_approvals : [], kl = page?.key_lookup && typeof page.key_lookup === "object" && !Array.isArray(page.key_lookup) ? page.key_lookup : null, actorId = typeof page?.actor_id === "string" ? page.actor_id.trim() : "";
    const actorBad = page?.actor_verifiable === false || !actorId;
    if (Object.values(kl || {}).some(v => !(v === null || v === "unverifiable" || (v && typeof v === "object" && !Array.isArray(v) && (!v.project_id || v.project_id === id))))) throw new Error("invalid_project_payload");
    if ([box, page, body].some(x => !x || typeof x !== "object" || x.ok === false || x.error != null) || !Number.isInteger(box?.inbox_revision) || !Array.isArray(box.help_requests) || !Array.isArray(turns) || [box, page, body, ...turns, ...extra, ...box.help_requests, ...Object.values(kl || {})].some(row => row?.project_id !== undefined && row.project_id !== id)) throw new Error("项目快照无效：" + id);
    const seen = new Set(), merged = [], okSt = s => typeof s === "string" && s in TURN_LABEL, ownTurn = t => { const ra = String(t?.created_actor_id || t?.actor_id || "").trim(); return !actorBad && !!ra && !!actorId && ra === actorId; };
    for (const [i, t] of turns.entries()) if (isId(t?.turn_id) && okSt(t?.status) && (i < 12 || t.status === "awaiting_approval" || (pSet.has(t?.idempotency_key) && ownTurn(t))) && !seen.has(t.turn_id)) { seen.add(t.turn_id); merged.push({...t, project_id: id, _unverifiedPid: !isId(t.project_id)}); }
    for (const t of Object.values(kl || {})) if (t && typeof t === "object" && ownTurn(t) && isId(t?.turn_id) && okSt(t?.status) && !seen.has(t.turn_id)) { seen.add(t.turn_id); merged.push({...t, project_id: id, _unverifiedPid: !isId(t.project_id)}); }
    for (const t of extra) if (isId(t?.turn_id) && t.status === "awaiting_approval" && !seen.has(t.turn_id)) { seen.add(t.turn_id); merged.push({...t, project_id: id, _unverifiedPid: !isId(t.project_id)}); }
    const viewerReadonly = !!(page?.viewer || body?.viewer), redacted = !!(page?.redacted || body?.redacted);
    for (const row of merged) { row._viewerReadonly = viewerReadonly; row._redacted = redacted; }
    const cap = body === page ? 12 : 100, unread = !!(body?.has_unreadable_turns || page?.has_unreadable_turns || body?.key_lookup_truncated || page?.key_lookup_truncated), complete = !unread && (body?.has_more === false || (body?.has_more !== true && !(Number(body?.total_turns) > turns.length) && turns.length < cap));
    return {id, box, help: box.help_requests.filter(item => item?.status === "open"), turns: merged, complete, key_lookup: kl, actor_id: actorId, actor_unverifiable: actorBad, unreadable: unread, truncated: !complete && (!hasPending || pKeys.length > 0), viewer_readonly: viewerReadonly, redacted};
  }
  function allPoolIds(proj = currentProject()) {
    return [...new Set([proj, ...knownIds, ...Array.from(byId("project-switcher")?.options || [], o => o.value), ...Array.from(byId("mob-route-project")?.options || [], o => o.value)].filter(Boolean))];
  }
  function activeIds() { const proj = currentProject(); return (byId("mobile-inbox-scope")?.value === "all" ? allPoolIds(proj) : [proj]).filter(Boolean); }
  function emitBadges() { window.dispatchEvent(new CustomEvent("coop:project-badges", {detail: {badges: {...counts}, stale: [...staleCounts], updated_at: {...countAt}}})); }
  function recordCount(item) { if (item.stamp < (projStamp[item.id] || 0)) return false; projStamp[item.id] = item.stamp; counts[item.id] = item.help.length + item.turns.filter(t => t.status === "awaiting_approval").length; staleCounts.delete(item.id); countAt[item.id] = Date.now(); return true; }
  function markCountFailed(id, stamp) { if (stamp < (projStamp[id] || 0)) return false; projStamp[id] = stamp; delete counts[id]; staleCounts.add(id); return true; }
  function helpKey(card) { const hid = card?.dataset?.help || card?.getAttribute?.("data-help"), pid = card?.dataset?.project || card?.getAttribute?.("data-project"); return pid && hid ? pid + ":" + hid : ""; }
  function captureHelp(card) { const k = helpKey(card); if (k) helpDrafts.set(k, {opt: card.querySelector?.(".help-option")?.value, note: card.querySelector?.(".help-note")?.value, lesson: card.querySelector?.(".crystallize-lesson")?.checked}); }
  function applyHelp(card) {
    const d = helpDrafts.get(helpKey(card)); if (!d) return;
    const opt = card.querySelector?.(".help-option"), note = card.querySelector?.(".help-note"), les = card.querySelector?.(".crystallize-lesson");
    if (opt && d.opt !== undefined) opt.value = d.opt; if (note && d.note !== undefined) note.value = d.note; if (les && d.lesson !== undefined) les.checked = !!d.lesson;
  }
  function isCardHardLocked(card, btn) {
    const attr = v => v === "1";
    if (attr(btn?.dataset?.approvalCancel) || btn?.getAttribute?.("data-approval-cancel") === "1") return false;
    if (attr(btn?.dataset?.readonly) || attr(btn?.dataset?.expired) || attr(btn?.dataset?.unverified) || attr(btn?.dataset?.approvalLocked)) return true;
    if (attr(card?.dataset?.readonly) || attr(card?.dataset?.expired) || attr(card?.dataset?.unverified) || attr(card?.dataset?.approvalLocked)) return true;
    if (card) {
      const d = card.dataset || {}, first = card.querySelector?.("[data-approve-action]")?.dataset || {};
      const key = approvalCardKey(d.project || first.project, d.turn || first.turn, d.digest || first.digest);
      if (lockedApprovals.has(key) || inflightApprovals.has(key)) return true;
    }
    return false;
  }
  function syncFrozenActions(list, recent, fallbackProj) {
    for (const btn of [...(list?.querySelectorAll?.("button") || []), ...(recent?.querySelectorAll?.("button") || [])]) {
      if (btn?.dataset?.approvalCancel === "1" || btn?.getAttribute?.("data-approval-cancel") === "1") { btn.disabled = false; continue; }
      const card = btn.closest?.(".mob-approval-card") || null;
      if (isCardHardLocked(card, btn)) { btn.disabled = true; continue; }
      const unv = btn.dataset?.unverified === "1" || btn.getAttribute?.("data-unverified") === "1";
      const pid = card ? (card.dataset?.project || card.querySelector?.("[data-approve-action]")?.dataset?.project || "") : (btn.dataset?.project || btn.closest?.("[data-project]")?.dataset?.project || (unv ? "" : fallbackProj));
      const hookFrozen = !!(pid && window.__coopMobileRoutingHook?.isStreamFrozen?.(pid));
      btn.disabled = unv || !pid || !revisions.has(pid) || hookFrozen;
    }
  }
  function patchInbox(list, entries, fullHtml) {
    if (!list) return;
    for (const old of Array.from(list.children || [])) captureHelp(old);
    if (list.dataset.rendered === fullHtml) return;
    const probe = document.createElement?.("div"); if (probe) probe.innerHTML = entries[0]?.[2] || fullHtml;
    if (!probe?.firstElementChild || typeof list.replaceChildren !== "function" || (!Array.isArray(list.children) && typeof list.children?.length !== "number")) { list.innerHTML = fullHtml; list.dataset.rendered = fullHtml; return; }
    const oldMap = new Map(Array.from(list.children || []).filter(n => n?.dataset?.cardKey).map(n => [n.dataset.cardKey, n]));
    const nextNodes = entries.length ? entries.map(([key, sig, html]) => {
      const prev = oldMap.get(key); if (prev && prev.dataset.cardSig === sig) return prev;
      const box = document.createElement("div"); box.innerHTML = html; const el = box.firstElementChild;
      if (el) { el.dataset.cardKey = key; el.dataset.cardSig = sig; applyHelp(el); } return el;
    }).filter(Boolean) : [probe.firstElementChild];
    if (typeof list.insertBefore === "function" && nextNodes.every(n => typeof n?.remove === "function")) {
      const keep = new Set(nextNodes); for (const child of Array.from(list.children || [])) if (!keep.has(child)) child.remove();
      let cur = list.firstElementChild || list.children?.[0] || null;
      for (const node of nextNodes) if (node === cur) cur = cur.nextElementSibling || null; else list.insertBefore(node, cur);
    } else list.replaceChildren(...nextNodes);
    list.dataset.rendered = fullHtml;
  }
  function fetchProj(id) {
    const cur = inflight.get(id); if (cur && cur.epoch === epochSeq) { window.__coopMobileRoutingHook?.notifySyncStart?.(id, cur.syncSeq); queuedIds.add(id); return cur.task; }
    cur?.ctrl?.abort?.();
    const stamp = ++reqClock, epoch = epochSeq, syncSeq = (window.__coopSyncSeq = (window.__coopSyncSeq || 0) + 1), Ctrl = typeof AbortController === "function" ? AbortController : window.AbortController, ctrl = Ctrl ? new Ctrl() : null; let timer = 0; window.__coopMobileRoutingHook?.notifySyncStart?.(id, syncSeq);
    const task = (window.setTimeout ? new Promise((res, rej) => {
      timer = window.setTimeout(() => { ctrl?.abort?.(); rej(Object.assign(new Error("项目请求超时：" + id), {stamp})); }, 8000);
      timer?.unref?.(); loadProject(id, ctrl?.signal).then(res, err => { ctrl?.abort?.(); rej(Object.assign(err || new Error("load_failed"), {stamp})); });
    }) : loadProject(id, ctrl?.signal).catch(err => { ctrl?.abort?.(); throw err; })).then(row => ({...row, stamp, epoch, syncSeq})).finally(() => {
      window.clearTimeout?.(timer); if (inflight.get(id)?.task === task) { inflight.delete(id); if (queuedIds.delete(id) && !document.hidden && epoch === epochSeq) pullProj(id); }
    });
    inflight.set(id, {task, ctrl, epoch, syncSeq}); return task;
  }
  function schedulePaint() { if (!paintPending) { paintPending = true; Promise.resolve().then(() => { paintPending = false; paintView(); }); } }
  function pullProj(id) {
    const epoch = epochSeq;
    return fetchProj(id).then(val => {
      if (epoch !== epochSeq || val?.epoch !== epochSeq) return;
      recordCount(val); lastGood.set(id, val); lastHelps.set(id, val.help); revisions.set(id, val.box.inbox_revision);
      const openKeys = new Set(val.help.map(h => id + ":" + h.help_id));
      for (const k of [...helpDrafts.keys()]) if (k.startsWith(id + ":") && !openKeys.has(k)) helpDrafts.delete(k);
      if (activeIds().includes(id)) { cycleResults.set(id, {ok: true, val}); schedulePaint(); } else emitBadges();
    }, err => {
      if (epoch !== epochSeq) return;
      window.__coopMobileRoutingHook?.notifySyncFailed?.(id); revisions.delete(id); lastGood.delete(id); markCountFailed(id, err?.stamp || ++reqClock);
      if (activeIds().includes(id)) { cycleResults.set(id, {ok: false, err}); schedulePaint(); } else emitBadges();
    });
  }
  function refreshPeerBadges(proj) { for (const id of allPoolIds(proj).filter(id => id && id !== proj && inflight.get(id)?.epoch !== epochSeq)) pullProj(id); }
  function paintView() {
    const proj = currentProject(), all = byId("mobile-inbox-scope")?.value === "all", ids = activeIds(); if (!ids.length) return;
    const failed = ids.filter(id => cycleResults.has(id) && !cycleResults.get(id).ok), waiting = ids.filter(id => !cycleResults.has(id) || inflight.has(id));
    const snapshots = ids.map(id => cycleResults.get(id)?.ok ? cycleResults.get(id).val : (waiting.includes(id) ? lastGood.get(id) : null)).filter(Boolean);
    const list = byId("mobile-inbox-list"), recent = byId("mobile-recent-feedback"), badge = byId("mobile-dispatch-badge");
    if (failed.includes(proj)) {
      dispatchControls(proj, true); showStale(); if (badge) badge.textContent = "dispatch: unknown";
      if (byId("mobile-diff-list")) byId("mobile-diff-list").innerHTML = '<p class="empty-state">当前项目状态暂不可用</p>';
    }
    if (!snapshots.length) {
      if (!waiting.length) { revisions.delete(proj); dispatchControls(proj, true); syncFrozenActions(list, recent, proj); showStale(); fail(cycleResults.get(ids[0])?.err || new Error("inbox_unavailable")); watchTurns([]); emitBadges(); }
      return;
    }
    const turns = snapshots.flatMap(item => item.turns), pending = turn => turn.status === "awaiting_approval", truncated = snapshots.filter(s => s.truncated).map(s => s.id);
    if (!turns.length && intakesTriedProj !== proj && !waiting.includes(proj) && !failed.includes(proj)) {
      const ep = epochSeq; intakesTriedProj = proj; send(scoped("/api/v1/voice/intakes?limit=8", proj)).then(b => { if (ep === epochSeq && proj === currentProject()) { fallback = b; schedulePaint(); } }).catch(() => {});
    }
    const own = snapshots.find(s => s.id === proj) || null, entries = [], helpEntry = (id, h) => ["help:" + id + ":" + h.help_id, JSON.stringify([h.title, h.question, h.options]), inboxCard(h, id)];
    if (truncated.length) { const w = '<p class="turn-failover" role="status">⚠️ 历史回合已达 100 条上限（' + esc(truncated.join(", ")) + "），更早待审批项可能未完整返回</p>"; entries.push(["warn:cap", w, w]); }
    for (const t of turns.filter(pending)) { const h = approvalCard(t); entries.push(["app:" + t.project_id + ":" + t.turn_id, h, h]); }
    for (const item of snapshots) for (const h of item.help) entries.push(helpEntry(item.id, h));
    for (const id of failed) for (const h of lastHelps.get(id) || []) entries.push(helpEntry(id, h));
    const fullHtml = entries.map(e => e[2]).join("") || '<p class="empty-state">暂无待处理审批</p>';
    patchInbox(list, entries, fullHtml); list?.closest?.(".mobile-col-main")?.classList?.toggle("has-pending", entries.some(e => !e[0].startsWith("warn:")));
    const intakes = (fallback?.intakes || []).map(row => '<article class="recent-item">' + projectBadge(proj) + esc(row.cleaned_text || row.raw_transcript) + "</article>");
    if (recent) recent.innerHTML = turns.filter(turn => !pending(turn)).map(turnCard).join("") || intakes.join("") || '<p class="empty-state">暂无最近提交</p>';
    syncFrozenActions(list, recent, proj);
    if (own) { if (badge) badge.textContent = "dispatch: " + (own.box.dispatch_state || "active"); renderDiff(own.box.git_diff?.files); const ownFresh = !!(cycleResults.get(proj)?.ok && cycleResults.get(proj).val === own && !inflight.has(proj)); window.__coopMobileRoutingHook?.syncTurns?.(own.turns, {project_id: proj, fresh: ownFresh, complete: !!own.complete, key_lookup: own.key_lookup || null, actor_id: own.actor_id || "", actor_unverifiable: !!own.actor_unverifiable, unreadable: !!own.unreadable, truncated: !!own.truncated, sync_seq: own.syncSeq || 0}); dispatchControls(proj, false); }
    else dispatchControls(proj, true);
    watchTurns(turns); if (document.body && !sessionToken()) document.body.dataset.pairedMobile = "1";
    if (failed.length) { showStale(); status("部分项目读取失败：" + failed.join(", ")); }
    else if (waiting.length) status("正在同步其余项目：" + waiting.join(", "));
    else { clearStale(); if (truncated.length) status("历史回合已达 100 条上限：" + truncated.join(", ")); else if (/^(部分项目读取失败|正在同步其余项目|历史回合已达)/.test(byId("mobile-action-status")?.textContent || "")) status(""); }
    emitBadges();
  }
  function refreshRecent() { const proj = currentProject(); for (const id of activeIds()) pullProj(id); if (byId("mobile-inbox-scope")?.value !== "all") refreshPeerBadges(proj); return Promise.resolve(); }
  function applyEvent(name, raw) {
    let data; try { data = JSON.parse(raw); } catch { return; }
    const snap = data?.snapshot || data, kind = String(data?.event_type || "");
    if (!snap || [data, snap].some(item => item.project_id && item.project_id !== currentProject())) return;
    if (name === "resync_required" || kind.includes("config") || data.config_revision) window.dispatchEvent(new CustomEvent("coop:remote-config-updated", {detail: {project_id: currentProject()}}));
    if (name === "resync_required" || (name === "delta" && (kind.indexOf("turn_") === 0 || kind.indexOf("voice_blurt_") === 0 || kind === "help_request_opened" || kind === "owner_intent_applied" || data.inbox_revision))) refreshRecent();
    if (!["snapshot", "resync_required"].includes(name) || snap.project_id !== currentProject() || !Array.isArray(snap.swimlane_topology?.nodes)) return;
    renderStages(snap);
    const badge = byId("mobile-cursor-badge"); if (badge) badge.textContent = "cursor: " + cursor;
    clearStale();
  }
  function consumeSse(block) {
    let name = "message"; const data = [];
    block.split(/\r?\n/).forEach((line) => { if (line.indexOf("event:") === 0) name = line.slice(6).trim(); else if (line.indexOf("data:") === 0) data.push(line.slice(5).replace(/^ /, "")); else if (line.indexOf("id:") === 0) cursor = line.slice(3).trim(); });
    applyEvent(name, data.join("\n"));
  }
  async function connect() {
    source?.abort(); const ctrl = source = new AbortController(), hdrs = authHeaders(false); hdrs.Accept = "text/event-stream";
    const url = cursor === "1" ? "/api/v1/events?cursor=1" : "/api/v1/events?cursor=" + encodeURIComponent(cursor);
    try {
      const response = await fetch(scoped(url, currentProject()), {credentials: "same-origin", headers: hdrs, signal: ctrl.signal});
      if (!response.ok || !response.body) throw new Error("event_stream_unavailable");
      const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = "";
      while (ctrl === source) {
        const chunk = await reader.read(); if (chunk.done || ctrl !== source) break;
        const parts = (buffer + decoder.decode(chunk.value, {stream: true})).split(/\r?\n\r?\n/); buffer = parts.pop(); parts.forEach(consumeSse);
      }
    } catch (error) { if (ctrl !== source) return; }
    if (ctrl === source) showStale();
    window.setTimeout?.(() => { if (ctrl === source && !document.hidden) wake(); }, 3000);
  }
  async function postIntent(intent_type, payload, id = currentProject()) {
    if (!revisions.has(id)) return;
    await send("/api/v1/intents", {intent_type, project_id: id || undefined, idempotency_key: idempotencyKey(), expected_revision: revisions.get(id), actor_id: "peer-device", payload});
    return refreshRecent();
  }
  function paintQr(body) {
    const host = byId("pair-qr-host"), supplied = String(body.qr_svg || body.svg || ""), usable = supplied.indexOf("<svg") >= 0 && supplied.toLowerCase().indexOf("<script") < 0;
    if (host) host.innerHTML = usable ? supplied : esc(body.qr_payload || body.challenge_id || "");
    if (host && body.scan_url) { const link = document.createElement("a"), raw = String(body.scan_url), row = document.createElement("p"); link.textContent = raw; if (/^https?:\/\//i.test(raw)) link.href = raw; row.appendChild(link); host.appendChild(row); }
    const cid = byId("pair-cid"); if (cid && body.challenge_id && !cid.value) cid.value = body.challenge_id;
    let left = Number(body.ttl_sec) > 0 ? Number(body.ttl_sec) : 60; const label = byId("pair-expiry"); window.clearInterval(countdown);
    const tick = () => { if (label) label.textContent = "QR expires in " + left + "s"; if (left <= 0) window.clearInterval(countdown); left -= 1; }; tick(); countdown = window.setInterval(tick, 1000);
  }
  function deviceItem(d) { return "<li>" + esc(d.device_label || d.device_id) + " · " + esc(d.role || "viewer") + (d.revoked ? " · revoked" : (" <button type=\"button\" class=\"btn-revoke\" data-device=\"" + esc(d.device_id) + "\">Revoke</button>")) + "</li>"; }
  async function loadDevices() { const body = await send("/api/v1/devices"), rows = Array.isArray(body) ? body : (body.devices || []), list = byId("paired-devices-list"); pairedCount = rows.filter((row) => row && !row.revoked).length; if (list) list.innerHTML = rows.map(deviceItem).join("") || "<li class=\"muted\">No paired devices.</li>"; const count = byId("mobile-diff-list")?.querySelector(".badge"); if (count) count.textContent = "paired devices: " + String(pairedCount); }
  function setCardStatus(card, msg) { const el = card?.querySelector?.('[role="status"]'); if (el) el.textContent = msg; }
  function approvalActionButtons(card) { return Array.from(card?.querySelectorAll?.("[data-approve-action]") || []); }
  function approvalStructuralLock(card) {
    const nodes = [card, card?.querySelector?.('[role="status"]'), ...approvalActionButtons(card)];
    let locked = false, httpStatus = "";
    for (const node of nodes) {
      if (node?.dataset?.approvalLocked === "1" || node?.getAttribute?.("data-approval-locked") === "1") locked = true;
      const status = String(node?.dataset?.approvalHttpStatus || node?.getAttribute?.("data-approval-http-status") || "");
      if (status) httpStatus = status;
    }
    return {locked, httpStatus};
  }
  function hasConflictLockSignal(card) {
    const buttons = approvalActionButtons(card);
    if (!buttons.length || buttons.some((btn) => !btn.disabled)) return false;
    const {locked, httpStatus} = approvalStructuralLock(card);
    if (httpStatus === "403") return false;
    if (locked || httpStatus === "409") return true;
    if (httpStatus) return false;
    const txt = String(card?.querySelector?.('[role="status"]')?.textContent || "");
    return /\b409\b/.test(txt) && !/\b403\b/.test(txt);
  }
  function openApprovalConfirm(card, action, turnData) {
    const panel = card?.querySelector?.(".mob-approval-confirm"), textEl = card?.querySelector?.(".mob-approval-confirm-text");
    if (!panel || !textEl) return;
    const key = approvalCardKey(turnData.project_id, turnData.turn_id, turnData.approval_digest);
    pendingApprovalConfirm.set(key, action);
    textEl.textContent = approvalScopeText(action, turnData);
    panel.classList.remove("hidden");
  }
  function closeApprovalConfirm(card, key) {
    const panel = card?.querySelector?.(".mob-approval-confirm");
    if (panel) panel.classList.add("hidden");
    if (key) pendingApprovalConfirm.delete(key);
  }
  function setCardApprovalButtonsDisabled(card, disabled) {
    for (const btn of card?.querySelectorAll?.("[data-approve-action], [data-approval-confirm]") || []) btn.disabled = disabled;
  }
  function findApprovalCard(pid, tid, dig, fallback) {
    return Array.from(document.querySelectorAll(".mob-approval-card[data-project][data-turn][data-digest]"))
      .find(c => c.dataset.project === pid && c.dataset.turn === tid && c.dataset.digest === dig) || fallback;
  }
  async function submitApprovalConfirm(card) {
    const firstBtn = card?.querySelector?.("[data-approve-action]"), d = firstBtn?.dataset || {};
    const pid = d.project || card?.dataset?.project || "", tid = d.turn || card?.dataset?.turn || "", dig = d.digest || card?.dataset?.digest || "";
    const key = approvalCardKey(pid, tid, dig), action = pendingApprovalConfirm.get(key);
    if (!["allow_once", "allow_session", "deny"].includes(action)) return;
    const statusEl = card?.querySelector?.('[role="status"]'), beforeMsg = statusEl?.textContent || "";
    if (card?.dataset?.readonly === "1" || d.readonly === "1") return;
    if (card?.dataset?.unverified === "1" || d.unverified === "1" || !pid || !dig) return;
    const exp = Number(card?.dataset?.expiresAt || card?.getAttribute?.("data-expires-at") || 0);
    if (exp > 0 && (Date.now() / 1000) > exp) { card.dataset.expired = "1"; setCardApprovalButtonsDisabled(card, true); closeApprovalConfirm(card, key); setCardStatus(card, "审批已过期，请重新发起审批"); return; }
    if (lockedApprovals.has(key) || inflightApprovals.has(key)) return;
    const hook = window.__coopMobileRoutingHook;
    const guarded = hook?.guardStreamWrite?.(pid);
    if (guarded === false || !revisions.has(pid) || !!hook?.isStreamFrozen?.(pid)) { if ((statusEl?.textContent || "") === beforeMsg) setCardStatus(card, "当前连接尚未同步，请等待恢复后再提交审批"); return; }
    inflightApprovals.add(key); setCardApprovalButtonsDisabled(card, true);
    try {
      const ok = await hook.approveTurn({project_id: pid, turn_id: tid, action, approval_digest: dig});
      const liveCard = findApprovalCard(pid, tid, dig, card), liveStatus = liveCard?.querySelector?.('[role="status"]');
      if (ok === true) { lockedApprovals.add(key); liveCard.dataset.approvalLocked = "1"; closeApprovalConfirm(liveCard, key); return; }
      if (ok === false && (hasConflictLockSignal(liveCard) || hasConflictLockSignal(card))) { lockedApprovals.add(key); liveCard.dataset.approvalLocked = "1"; closeApprovalConfirm(liveCard, key); }
      if (!liveStatus?.textContent || liveStatus.textContent === beforeMsg) setCardStatus(liveCard, "审批结果尚未核实，请等待同步或刷新待办确认");
    } catch (_err) {
      const liveCard = findApprovalCard(pid, tid, dig, card), liveStatus = liveCard?.querySelector?.('[role="status"]');
      if (!liveStatus?.textContent || liveStatus.textContent === beforeMsg) setCardStatus(liveCard, "审批结果尚未核实，请等待同步或刷新待办确认");
    } finally {
      inflightApprovals.delete(key);
      syncFrozenActions(byId("mobile-inbox-list"), byId("mobile-recent-feedback"), currentProject());
    }
  }
  function onInboxClick(event) {
    const target = event.target?.closest ? event.target : null;
    const cancelBtn = target?.closest?.("[data-approval-cancel]");
    if (cancelBtn) { const card = cancelBtn.closest?.(".mob-approval-card"), b = card?.querySelector?.("[data-approve-action]"); closeApprovalConfirm(card, approvalCardKey(b?.dataset?.project || "", b?.dataset?.turn || "", b?.dataset?.digest || "")); return; }
    const confirmBtn = target?.closest?.("[data-approval-confirm]");
    if (confirmBtn) { const card = confirmBtn.closest?.(".mob-approval-card"); if (card) submitApprovalConfirm(card); return; }
    const appNode = target?.closest?.("[data-approve-action]");
    if (appNode) {
      const card = appNode.closest?.(".mob-approval-card"), d = appNode.dataset || {};
      if (card?.dataset?.readonly === "1" || d.readonly === "1") { setCardStatus(card, "只读身份，审批操作已禁用"); return; }
      const turnData = {project_id: d.project || "", turn_id: d.turn || "", approval_digest: d.digest || "", session_id: d.session || "", permission: d.perm || "", approved_pool: d.pool || "", approved_model: d.model || ""};
      openApprovalConfirm(card, d.approveAction, turnData); return;
    }
    const button = target ? target.closest(".btn-resolve-help") : null;
    if (!button || button.disabled || button.dataset.busy === "1") return;
    const card = button.closest(".inbox-card"), option = card.querySelector(".help-option"), noteNode = card.querySelector(".help-note"), lesson = card.querySelector(".crystallize-lesson"), hid = card.getAttribute("data-help");
    if (!revisions.has(card.dataset.project)) { status("该项目状态未同步，请刷新后再试"); return; }
    button.dataset.busy = "1"; postIntent("resolve_help_request", {help_id: hid, selected_option: option ? option.value : "", note: noteNode ? noteNode.value : "", crystallize_draft_lesson: !!(lesson && lesson.checked)}, card.dataset.project).then(() => helpDrafts.delete(card.dataset.project + ":" + hid)).catch(fail).finally(() => { button.dataset.busy = ""; });
  }
  function createPairQr() { const role = byId("pair-role"); const ep = byId("pair-endpoint-select"); return send("/api/v1/pair/challenge", {role: role ? role.value : "owner", ttl_sec: 60, endpoint_url: ep && ep.value ? ep.value : undefined}).then(paintQr); }
  function onRecentClick(event) {
    const button = event.target?.closest?.(".btn-cancel-turn"), project = byId("mob-route-project");
    if (!button || button.disabled || button.dataset.busy === "1" || button.dataset.unverified === "1" || button.getAttribute?.("data-unverified") === "1") return;
    const pid = button.getAttribute("data-project") || project?.value || "";
    if (staleCounts.has(pid)) { status("该项目状态未同步，取消操作已冻结，请刷新后再试"); return; }
    button.dataset.busy = "1"; send("/api/v1/turns/cancel", pid ? {turn_id: button.getAttribute("data-turn"), project_id: pid} : {turn_id: button.getAttribute("data-turn")}).then(() => refreshRecent()).catch(fail).finally(() => { button.dataset.busy = ""; });
  }
  for (const action of ["pause", "resume"]) byId("btn-" + action + "-dispatch")?.addEventListener("click", () => postIntent("set_dispatch_control", {action, reason: "mobile-sync"}).catch(fail));
  byId("btn-refresh-inbox")?.addEventListener("click", () => { refreshRecent(); window.dispatchEvent(new CustomEvent("coop:routing-refresh")); });
  for (const t of ["input", "change"]) byId("mobile-inbox-list")?.addEventListener(t, e => captureHelp(e.target?.closest?.(".inbox-card")));
  byId("mobile-inbox-scope")?.addEventListener("change", resetView); byId("mobile-inbox-list")?.addEventListener("click", onInboxClick); byId("mobile-recent-feedback")?.addEventListener("click", onRecentClick);
  byId("paired-devices-list")?.addEventListener("click", (event) => { const b = event.target?.closest?.(".btn-revoke"); if (b) send("/api/v1/devices/revoke", {device_id: b.getAttribute("data-device")}).then(loadDevices).catch(fail); });
  byId("btn-create-pair-qr")?.addEventListener("click", () => { createPairQr().catch(fail); });
  byId("pair-endpoint-select")?.addEventListener("change", () => { if (byId("pair-qr-host")?.querySelector("svg")) createPairQr().catch(fail); });
  byId("pair-exchange")?.addEventListener("submit", (event) => { event.preventDefault(); send("/api/v1/pair/complete", {challenge_id: byId("pair-cid").value.trim(), one_time_code: byId("pair-code").value.trim()}).then(body => { if (body.device_token) writeToken(body.device_token); finishPair("已连接"); }).catch(fail); });
  if ('serviceWorker' in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  function wake() { connect(); refreshRecent(); }
  function resetView(event) {
    if (event?.detail?.project_id) { activeProj = String(event.detail.project_id).trim(); Promise.resolve().then(() => { activeProj = ""; }); }
    epochSeq++; window.__coopMobileRoutingHook?.notifySyncReset?.(); for (const v of inflight.values()) v.ctrl?.abort?.(); inflight.clear(); queuedIds.clear(); cycleResults.clear(); lastGood.clear(); lastHelps.clear(); revisions.clear(); fallback = null; intakesTriedProj = ""; window.clearInterval(turnPoll); turnPoll = pollMs = 0; cursor = "1";
    for (const old of Array.from(byId("mobile-inbox-list")?.children || [])) captureHelp(old);
    for (const id of ["mobile-inbox-list", "mobile-recent-feedback", "mobile-diff-list", "mobile-stage-list", "mobile-dispatch-badge", "mobile-cursor-badge"]) { const host = byId(id); if (host) { host.innerHTML = ""; host.replaceChildren?.(); delete host.dataset.rendered; } }
    byId("mobile-inbox-list")?.closest?.(".mobile-col-main")?.classList?.remove("has-pending"); dispatchControls(currentProject(), true); wake();
  }
  resetView(); loadDevices().catch(() => {});
  document.addEventListener("visibilitychange", () => { if (!document.hidden) wake(); }); window.addEventListener("online", wake);
  window.addEventListener("coop:paired", () => { if (document.body) document.body.dataset.pairedMobile = "1"; wake(); });
  window.addEventListener("coop:turns-updated", () => { refreshRecent(); }); window.addEventListener("coop:devices-changed", () => loadDevices().catch(fail));
  window.addEventListener("coop:projects-discovered", (e) => { knownIds = Array.isArray(e.detail?.project_ids) ? e.detail.project_ids : []; refreshPeerBadges(currentProject()); });
  window.addEventListener("coop:project-changed", resetView);
""".strip("\n")

def build_pwa_manifest(project_id: str = "synodx") -> dict:
    """Return a W3C Web App Manifest for the mobile cooperation shell."""
    icon = "data:image/svg+xml," + quote(_ICON_SVG, safe="")
    return {"name": f"{project_id} · Coop Mobile", "short_name": "CoopSync", "start_url": "/#view-mobile",
            "display": "standalone", "background_color": "#0b1020", "theme_color": "#0f172a",
            "icons": [{"src": icon, "sizes": "any", "type": "image/svg+xml"}]}
def build_pwa_service_worker_js() -> str:
    """Return a service worker that never caches API, archify, or event streams."""
    return _SERVICE_WORKER_JS
def get_mobile_pwa_css() -> str:
    """Return mobile pane styles. Navigation belongs to the dashboard."""
    return _MOBILE_CSS + "\n" + get_mobile_voice_css()
def render_mobile_sync_pane_html() -> str:
    """Return the Mobile Sync pane with voice inside the main column."""
    from .dashboard_tunnel_ui import render_mobile_tunnel_box_html
    pane = _MOBILE_PANE.replace("<!-- voice-slot -->", render_mobile_voice_panel_html(), 1)
    pane = pane.replace("<!-- tunnel-slot -->", render_mobile_tunnel_box_html(), 1)
    return pane.replace("__SESSION_MANAGER_PANE__", render_session_manager_pane_html().strip("\n"), 1)
def get_mobile_pwa_client_js() -> str:
    """Return the mobile client that syncs inbox state, pairing, and voice."""
    from .dashboard_tunnel_ui import get_tunnel_client_js
    return get_mobile_voice_and_autopair_js(_CLIENT_JS) + "\n" + get_tunnel_client_js()
