"""Layer 6 pure HTML and client JS for the Plan Cross-Review UI panel."""

from __future__ import annotations

__all__ = [
    "render_plan_review_pane_html",
    "get_plan_review_client_js",
]

_PLAN_REVIEW_HTML = """<style>
#plan-review-panel { display: flex; flex-direction: column; gap: 12px; color: var(--ink); font-family: inherit; }
.plan-review-header { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
#plan-review-select { min-width: 220px; padding: 5px 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: inherit; font-size: 13px; }
#plan-review-refresh { padding: 5px 12px; border: 1px solid var(--border); border-radius: 999px; background: var(--surface-subtle); color: inherit; font-size: 12px; cursor: pointer; }
#plan-review-state, .plan-review-badge { display: inline-flex; align-items: center; border-radius: 999px; padding: 2px 9px; font-size: 11px; font-weight: 600; background: var(--surface-subtle); color: var(--ink); }
#plan-review-blind-banner { border: 1px solid var(--status-warn); background: var(--status-warn-bg); color: var(--status-warn); border-radius: 8px; padding: 8px 12px; font-size: 12px; font-weight: 600; }
#plan-review-blind-banner.is-sealed { border-color: var(--status-ok); background: var(--status-ok-bg); color: var(--status-ok); }
#plan-review-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); padding: 10px 12px; }
.plan-summary-item { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.plan-summary-label { font-size: 11px; color: var(--muted); }
.plan-summary-value { font-size: 12px; font-weight: 600; word-break: break-word; }
.plan-summary-value.is-redacted { color: var(--status-warn); font-style: italic; }
#plan-review-rounds { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; align-items: start; }
@media (max-width: 860px) { #plan-review-rounds { grid-template-columns: 1fr; } }
.plan-round-col { border: 1px solid var(--border); border-radius: 10px; background: var(--surface); padding: 12px; min-width: 0; }
.plan-round-title { margin: 0 0 8px; font-size: 14px; font-weight: 700; }
.plan-rule-indicator { border: 1px solid var(--status-err); background: var(--status-err-bg); color: var(--status-err); border-radius: 6px; padding: 6px 10px; font-size: 12px; font-weight: 600; margin-bottom: 8px; }
#plan-review-r1-list, #plan-review-r2-list { display: flex; flex-direction: column; gap: 8px; }
.plan-finding-card, .plan-r2-card { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px; }
.plan-finding-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 4px; }
.plan-sev-blocker { background: var(--status-err-bg); color: var(--status-err); }
.plan-sev-major { background: var(--status-warn-bg); color: var(--status-warn); }
.plan-sev-minor { background: var(--status-info-bg); color: var(--status-info); }
.plan-stance-endorse { background: var(--status-ok-bg); color: var(--status-ok); }
.plan-stance-challenge { background: var(--status-err-bg); color: var(--status-err); }
.plan-stance-supplement { background: var(--accent-soft); color: var(--accent-ink); }
.plan-kv { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 3px 10px; margin: 0; }
.plan-kv dt { font-weight: 600; color: var(--muted); }
.plan-kv dd { margin: 0; word-break: break-word; }
.plan-verdict-box { border: 1px solid var(--border); border-radius: 6px; padding: 6px 10px; background: var(--surface-subtle); font-size: 12px; }
.plan-empty { font-size: 12px; color: var(--muted); margin: 4px 0; }
.plan-redacted-box { border: 1px dashed var(--status-warn); border-radius: 8px; padding: 10px; background: var(--status-warn-bg); color: var(--status-warn); font-size: 12px; }
#plan-review-pagination-info { color: var(--muted); font-size: 12px; }
#plan-review-load-more { padding: 5px 12px; border: 1px solid var(--border); border-radius: 999px; background: var(--surface-subtle); color: var(--ink); font-size: 12px; cursor: pointer; }
#plan-review-load-more[hidden] { display: none; }
#plan-review-diagnostic-banner { border: 1px solid var(--status-warn); background: var(--status-warn-bg); color: var(--status-warn); border-radius: 8px; padding: 8px 12px; font-size: 12px; font-weight: 600; display: flex; flex-direction: column; gap: 4px; }
#plan-review-diagnostic-banner[hidden] { display: none; }
.plan-receipt-digest { margin-left: 6px; color: var(--muted); font-family: var(--font-mono); font-size: 11px; }
#plan-review-advisory-section { border: 1px dashed var(--border); border-radius: 10px; background: var(--surface); padding: 12px; min-width: 0; }
#plan-review-advisory-list { display: flex; flex-direction: column; gap: 8px; }
.plan-advisory-seat { border-style: dashed; }
.plan-advisory-zero-vote { border: 1px solid var(--status-warn); background: var(--status-warn-bg); color: var(--status-warn); }
.plan-advisory-verdict-clear { background: var(--status-ok-bg); color: var(--status-ok); }
.plan-advisory-verdict-concerns { background: var(--status-warn-bg); color: var(--status-warn); }
</style>
<section id="plan-review-panel" aria-label="Plan Cross-Review">
  <div class="plan-review-header">
    <select id="plan-review-select" aria-label="Select plan review">
      <option value="">未选择 Plan Review</option>
    </select>
    <button id="plan-review-refresh" type="button">刷新</button>
    <span id="plan-review-pagination-info">计划扫描分页：unknown</span>
    <button id="plan-review-load-more" type="button" hidden>加载更多计划</button>
    <span id="plan-review-state">unknown</span>
  </div>
  <div id="plan-review-diagnostic-banner" role="alert" hidden></div>
  <div id="plan-review-blind-banner" role="status" aria-live="polite" data-blind-isolated="true">Blind R1 盲审隔离中：未封轮前严禁展示同轮评审原文与 Finding</div>
  <div id="plan-review-summary" aria-label="Plan review summary">
    <div class="plan-summary-item"><span class="plan-summary-label">plan_sha256</span><span id="plan-review-sha" class="plan-summary-value">unknown</span></div>
    <div class="plan-summary-item"><span class="plan-summary-label">cross_review_mode</span><span id="plan-review-mode" class="plan-summary-value">unknown</span></div>
    <div class="plan-summary-item"><span class="plan-summary-label">required_seats</span><span id="plan-review-seats" class="plan-summary-value">unknown</span></div>
    <div class="plan-summary-item"><span class="plan-summary-label">tainted_families</span><span id="plan-review-tainted" class="plan-summary-value">unknown</span></div>
    <div class="plan-summary-item"><span class="plan-summary-label">r1_submitted_count</span><span id="plan-review-r1-count" class="plan-summary-value">unknown</span></div>
    <div class="plan-summary-item"><span class="plan-summary-label">open_blockers_count</span><span id="plan-review-open-blockers" class="plan-summary-value">unknown</span></div>
    <div class="plan-summary-item"><span class="plan-summary-label">plan-approval-receipt/1</span><span id="plan-review-receipt" class="plan-summary-value"><span class="plan-review-badge">unknown</span></span></div>
  </div>
  <div id="plan-review-rounds">
    <div class="plan-round-col">
      <h3 class="plan-round-title">Round 1 Blind Findings（Blocker / Major / Minor）</h3>
      <div id="plan-review-r1-list">
        <div class="plan-redacted-box">等待加载评审数据；未封轮或 blind_r1_redacted 为真时严禁展示 finding_id、claim、evidence 与 suggested_fix。</div>
      </div>
    </div>
    <div class="plan-round-col">
      <h3 class="plan-round-title">Round 2 Cross-Examination &amp; Convergence</h3>
      <div class="plan-rule-indicator">必需席位未解 Blocker 绝不可被多数票覆盖</div>
      <div id="plan-review-r2-list">
        <div class="plan-empty">等待加载交叉质询立场（endorse / challenge / supplement）与收敛裁定。</div>
      </div>
    </div>
  </div>
  <section id="plan-review-advisory-section" aria-label="0 票权同源顾问席">
    <h3 class="plan-round-title">0 票权同源顾问席（Advisory · voting_weight=0）</h3>
    <div id="plan-review-advisory-list">
      <div class="plan-redacted-box">Blind R1 盲审隔离中：未封轮前严禁展示 0 票权顾问席详情与 Finding。</div>
    </div>
  </section>
</section>"""

_PLAN_REVIEW_JS = r"""(function () {
  "use strict";

  var BLIND_TEXT = 'Blind R1 盲审隔离中：未封轮前严禁展示同轮评审原文与 Finding';
  var SEALED_TEXT = 'R1 已封轮 · Blind R1 隔离解除，可审阅同轮 Finding';
  var BLOCKER_RULE_TEXT = '必需席位未解 Blocker 绝不可被多数票覆盖';
  var VALID_STANCES = { endorse: 1, challenge: 1, supplement: 1 };

  var state = {
    projectId: '',
    plans: [],
    selectedPlanId: '',
    selectedPlanSha: '',
    retainedPlan: null,
    pagination: null,
    listMeta: null,
    detailMeta: null,
    listSeq: 0,
    reqSeq: 0,
    selectionVersion: 0,
    listController: null,
    moreController: null,
    detailController: null
  };

  function esc(val) {
    if (val === null || val === undefined) {
      return '';
    }
    return String(val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function hasText(val) {
    return val !== null && val !== undefined && String(val).trim() !== '';
  }

  function textOrUnknown(val) {
    return hasText(val) ? String(val) : 'unknown';
  }

  function getEl(id) {
    return typeof document !== 'undefined' ? document.getElementById(id) : null;
  }

  function splitPlanOptionValue(raw) {
    var text = String(raw === undefined || raw === null ? '' : raw);
    var idx = text.indexOf('::');
    if (idx > 0) {
      return { planId: text.slice(0, idx).trim(), planSha256: text.slice(idx + 2).trim() };
    }
    return { planId: text.trim(), planSha256: '' };
  }

  function extractPlanSha(item) {
    if (!item || typeof item !== 'object') {
      return '';
    }
    if (hasText(item.plan_sha256)) {
      return String(item.plan_sha256).trim();
    }
    if (item.semantic_anchor && typeof item.semantic_anchor === 'object' &&
        hasText(item.semantic_anchor.plan_sha256)) {
      return String(item.semantic_anchor.plan_sha256).trim();
    }
    if (item.anchor && typeof item.anchor === 'object' &&
        hasText(item.anchor.plan_sha256)) {
      return String(item.anchor.plan_sha256).trim();
    }
    if (item.approval_receipt && typeof item.approval_receipt === 'object' &&
        hasText(item.approval_receipt.plan_sha256)) {
      return String(item.approval_receipt.plan_sha256).trim();
    }
    return '';
  }

  function normalizedPlanItem(raw) {
    return raw && typeof raw === 'object' ? raw : { plan_id: raw };
  }

  function planOptionId(item) {
    return textOrUnknown(item && (item.plan_id || item.id));
  }

  function findPlanItem(items, planId, planSha) {
    var targetId = String(planId || '').trim();
    var targetSha = String(planSha || '').trim();
    if (!targetId) {
      return null;
    }
    for (var i = 0; i < items.length; i += 1) {
      var item = normalizedPlanItem(items[i]);
      if (String(item.plan_id || item.id || '').trim() !== targetId) {
        continue;
      }
      if (targetSha && extractPlanSha(item) !== targetSha) {
        continue;
      }
      return item;
    }
    return null;
  }

  function allPlanItems() {
    var list = state.plans.slice();
    if (state.retainedPlan && typeof state.retainedPlan === 'object') {
      var rid = planOptionId(state.retainedPlan);
      var rsha = extractPlanSha(state.retainedPlan);
      var exists = false;
      for (var i = 0; i < list.length; i += 1) {
        var item = normalizedPlanItem(list[i]);
        if (planOptionId(item) === rid && extractPlanSha(item) === rsha) {
          exists = true;
          break;
        }
      }
      if (!exists) {
        list.push(state.retainedPlan);
      }
    }
    return list;
  }

  function planWarnings(payload) {
    var warnings = [];
    if (payload && typeof payload === 'object') {
      if (Array.isArray(payload.warnings)) warnings = warnings.concat(payload.warnings);
      if (payload.diagnostics && typeof payload.diagnostics === 'object' &&
          Array.isArray(payload.diagnostics.warnings)) {
        warnings = warnings.concat(payload.diagnostics.warnings);
      }
      if (payload.plan && payload.plan.diagnostics &&
          Array.isArray(payload.plan.diagnostics.warnings)) {
        warnings = warnings.concat(payload.plan.diagnostics.warnings);
      }
    }
    return warnings.filter(function (item) { return hasText(item); });
  }

  function planIsAmbiguous(payload, plans) {
    if (plans && plans.some(function (item) { return item && item.conflicting === true; })) return true;
    if (!payload || typeof payload !== 'object') return false;
    if (payload.ambiguous_plan_id === true) return true;
    if (payload.plan && payload.plan.ambiguous_plan_id === true) return true;
    if (payload.plan && payload.plan.conflicting === true) return true;
    if (Array.isArray(payload.conflicting_plan_ids) && payload.conflicting_plan_ids.length > 0) return true;
    if (typeof payload.conflicting_plan_count === 'number' && payload.conflicting_plan_count > 0) return true;
    return planWarnings(payload).indexOf('plan_id_version_conflict') !== -1;
  }

  function planIsTruncated(payload) {
    if (!payload || typeof payload !== 'object') return false;
    if (payload.complete_scan === false) return true;
    if (payload.scan_incomplete === true) return true;
    if (payload.unverified_plan_id_uniqueness === true) return true;
    if (payload.pagination && typeof payload.pagination === 'object' &&
        payload.pagination.complete_scan === false) return true;
    if (payload.diagnostics && typeof payload.diagnostics === 'object' &&
        payload.diagnostics.truncated === true) return true;
    var warnings = planWarnings(payload);
    return warnings.indexOf('plan_ledger_scan_truncated') !== -1 ||
      warnings.indexOf('unverified_plan_id_uniqueness') !== -1;
  }

  function diagnosticMessagesFor(payload, plans) {
    var messages = [];
    if (planIsAmbiguous(payload, plans)) {
      messages.push('检测到同名计划版本冲突（ambiguous_plan_id）：同一 plan_id 存在多个不同 plan_sha256 版本，请按 plan_sha256 精准选择目标版本。');
    }
    if (planIsTruncated(payload)) {
      messages.push('计划账本扫描未完成（complete_scan=false / plan_ledger_scan_truncated / scan_incomplete / unverified_plan_id_uniqueness）：计划 ID 唯一性未验证，仅可依据 plan_sha256 精确查看已扫描窗口内的版本。');
    }
    return messages;
  }

  function renderDiagnosticBanner() {
    var banner = getEl('plan-review-diagnostic-banner');
    if (!banner) return;
    var messages = [];
    var add = function (msg) { if (messages.indexOf(msg) === -1) messages.push(msg); };
    diagnosticMessagesFor(state.listMeta, state.plans).forEach(add);
    diagnosticMessagesFor(state.detailMeta, null).forEach(add);
    if (messages.length === 0) {
      banner.hidden = true;
      banner.innerHTML = '';
      banner.setAttribute('data-has-diagnostic', 'false');
      return;
    }
    banner.hidden = false;
    banner.setAttribute('data-has-diagnostic', 'true');
    banner.innerHTML = messages.map(function (msg) {
      return '<div class="plan-diagnostic-item">' + esc(msg) + '</div>';
    }).join('');
  }

  function renderPaginationInfo() {
    var infoEl = getEl('plan-review-pagination-info');
    var moreBtn = getEl('plan-review-load-more');
    var pg = state.pagination && typeof state.pagination === 'object' ? state.pagination : null;
    if (infoEl) {
      if (!pg) {
        infoEl.textContent = '计划扫描分页：unknown';
      } else {
        var total = typeof pg.total_plans === 'number' ? pg.total_plans : null;
        var scanned = typeof pg.scanned_dirs === 'number' ? pg.scanned_dirs : null;
        var dirs = typeof pg.total_request_dirs === 'number' ? pg.total_request_dirs : null;
        var parts = ['已加载 ' + String(state.plans.length) + (total !== null ? ' / ' + String(total) : '') + ' 个计划'];
        if (scanned !== null) {
          parts.push('扫描进度 ' + String(scanned) + (dirs !== null ? '/' + String(dirs) : '') + ' 个请求目录');
        } else if (dirs !== null) {
          parts.push('请求目录 ' + String(dirs));
        }
        if (pg.complete_scan === false || planIsTruncated(state.listMeta)) {
          parts.push('扫描截断（complete_scan=false）');
        }
        infoEl.textContent = parts.join(' · ');
      }
    }
    if (moreBtn) {
      var hasMore = Boolean(pg && pg.has_more);
      moreBtn.hidden = !hasMore;
      moreBtn.disabled = !hasMore || pg.next_offset === null || pg.next_offset === undefined;
      moreBtn.textContent = '加载更多计划';
    }
  }

  function isPlanPanelVisible() {
    var node = getEl('plan-review-panel');
    if (!node) return false;
    while (node) {
      if (node.hidden === true) return false;
      if (node.classList && typeof node.classList.contains === 'function' &&
          node.classList.contains('hidden')) return false;
      node = node.parentNode || null;
    }
    return true;
  }

  function onPlanLiveEvent(event) {
    var detail = event && event.detail && typeof event.detail === 'object' ? event.detail : {};
    var current = state.projectId ? String(state.projectId).trim() : '';
    if (!current) return;
    var raw = detail.project_id;
    var detailPid = raw !== undefined && raw !== null ? String(raw).trim() : '';
    if (detailPid) {
      if (detailPid !== current) return;
    } else if (!isPlanPanelVisible()) {
      return;
    }
    reload(current, { preserveSelection: true });
  }

  function safeStorageGet(storage, key) {
    try {
      return storage && typeof storage.getItem === 'function' ? storage.getItem(key) : '';
    } catch (_err) {
      return '';
    }
  }

  function readToken(globalName, storageKey) {
    var win = typeof window !== 'undefined' ? window : null;
    if (win && hasText(win[globalName])) {
      return String(win[globalName]).trim();
    }
    var fromLocal = win ? safeStorageGet(win.localStorage, storageKey) : '';
    if (hasText(fromLocal)) {
      return String(fromLocal).trim();
    }
    var fromSession = win ? safeStorageGet(win.sessionStorage, storageKey) : '';
    if (hasText(fromSession)) {
      return String(fromSession).trim();
    }
    return '';
  }

  function readMetaToken() {
    try {
      var node = document.querySelector('meta[name="coop-session-token"]');
      if (node && node.content && String(node.content).trim()) {
        return String(node.content).trim();
      }
    } catch (_err) {
      /* meta read is best effort */
    }
    return '';
  }

  function buildAuthHeaders() {
    var core = (typeof window !== 'undefined') ? window.__coopCore : null;
    if (core && typeof core.authHeaders === 'function') {
      return core.authHeaders();
    }
    var headers = { Accept: 'application/json' };
    var sessionToken = readMetaToken() || readToken('coop_session_token', 'coop_session_token');
    var deviceToken = readToken('synodx_device_token', 'synodx_device_token');
    if (sessionToken) {
      headers['X-Synodx-Session-Token'] = sessionToken;
    }
    if (deviceToken) {
      headers['Authorization'] = 'Bearer ' + deviceToken;
    }
    return headers;
  }

  function makeAbortController() {
    if (typeof AbortController === 'function') {
      return new AbortController();
    }
    return null;
  }

  function abortController(ctrl) {
    if (ctrl && typeof ctrl.abort === 'function') {
      try {
        ctrl.abort();
      } catch (_err) {
        /* ignore stale abort errors */
      }
    }
  }

  function isAbortError(err) {
    return Boolean(err && err.name === 'AbortError');
  }

  function extractPlans(payload) {
    if (Array.isArray(payload)) {
      return payload;
    }
    if (payload && typeof payload === 'object') {
      if (Array.isArray(payload.plan_reviews)) {
        return payload.plan_reviews;
      }
      if (Array.isArray(payload.plans)) {
        return payload.plans;
      }
      if (Array.isArray(payload.items)) {
        return payload.items;
      }
    }
    return [];
  }

  function normalizeSeverity(raw) {
    var low = String(raw || '').trim().toLowerCase();
    if (low === 'blocker') {
      return { label: 'Blocker', cls: 'plan-sev-blocker' };
    }
    if (low === 'major') {
      return { label: 'Major', cls: 'plan-sev-major' };
    }
    if (low === 'minor') {
      return { label: 'Minor', cls: 'plan-sev-minor' };
    }
    return { label: hasText(raw) ? String(raw) : 'unknown', cls: '' };
  }

  function normalizeStance(raw) {
    var low = String(raw || '').trim().toLowerCase();
    if (VALID_STANCES[low]) {
      return { label: low, cls: 'plan-stance-' + low };
    }
    return { label: hasText(raw) ? String(raw) : 'unknown', cls: '' };
  }

  function isBlindIsolated(detail) {
    if (!detail || typeof detail !== 'object') {
      return true;
    }
    if (detail.blind_r1_redacted === true || detail.blind_isolated === true) {
      return true;
    }
    if (detail.blind_isolated === false || detail.r1_sealed === true || Boolean(detail.r1_sealed_at)) {
      return false;
    }
    return true;
  }

  function r1SubmittedCount(detail) {
    if (!detail || typeof detail !== 'object') {
      return null;
    }
    if (typeof detail.r1_submitted_count === 'number' && isFinite(detail.r1_submitted_count)) {
      return detail.r1_submitted_count;
    }
    if (Array.isArray(detail.r1_submissions)) {
      return detail.r1_submissions.length;
    }
    if (typeof detail.r1_count === 'number' && isFinite(detail.r1_count)) {
      return detail.r1_count;
    }
    return null;
  }

  function openBlockersCount(detail) {
    if (!detail || typeof detail !== 'object') {
      return null;
    }
    if (typeof detail.open_blockers_count === 'number' && isFinite(detail.open_blockers_count)) {
      return detail.open_blockers_count;
    }
    var conv = detail.convergence && typeof detail.convergence === 'object' ? detail.convergence : null;
    if (conv && Array.isArray(conv.open_blocker_ids)) {
      return conv.open_blocker_ids.length;
    }
    if (typeof detail.open_blocker_count === 'number' && isFinite(detail.open_blocker_count)) {
      return detail.open_blocker_count;
    }
    if (Array.isArray(detail.open_blocker_ids)) {
      return detail.open_blocker_ids.length;
    }
    return null;
  }

  function setBlindBanner(isolated, detailText) {
    var banner = getEl('plan-review-blind-banner');
    if (!banner) {
      return;
    }
    banner.classList.toggle('is-sealed', !isolated);
    banner.setAttribute('data-blind-isolated', isolated ? 'true' : 'false');
    banner.textContent = isolated ? (detailText || BLIND_TEXT) : SEALED_TEXT;
  }

  function renderPlanSelect() {
    var sel = getEl('plan-review-select');
    if (!sel) {
      return;
    }
    var items = allPlanItems();
    if (items.length === 0) {
      sel.innerHTML = '<option value="">暂无 Plan Review</option>';
      sel.value = '';
      return;
    }
    var counts = {};
    for (var c = 0; c < items.length; c += 1) {
      var countItem = normalizedPlanItem(items[c]);
      var countKey = textOrUnknown(countItem.plan_id || countItem.id);
      counts[countKey] = (counts[countKey] || 0) + 1;
    }
    var html = [];
    var selectedValue = '';
    for (var i = 0; i < items.length; i += 1) {
      var item = normalizedPlanItem(items[i]);
      var pid = textOrUnknown(item.plan_id || item.id);
      var sha = extractPlanSha(item);
      var optionValue = sha ? pid + '::' + sha : pid;
      var label = textOrUnknown(item.title || item.plan_id || item.id);
      if (sha && (counts[pid] > 1 || item.conflicting === true)) {
        label += ' · ' + sha.slice(0, 12);
      }
      var selected = (pid === state.selectedPlanId && (!state.selectedPlanSha || sha === state.selectedPlanSha)) ? ' selected' : '';
      if (selected) selectedValue = optionValue;
      html.push('<option value="' + esc(optionValue) + '"' + selected + '>' + esc(label) + '</option>');
    }
    sel.innerHTML = html.join('');
    if (selectedValue) sel.value = selectedValue;
  }

  function resetDetailView(message) {
    var stateEl = getEl('plan-review-state');
    var advisoryEl = getEl('plan-review-advisory-list');
    if (advisoryEl) {
      advisoryEl.innerHTML = '<div class="plan-redacted-box">' + esc(message || BLIND_TEXT) + '</div>';
    }
    if (stateEl) {
      stateEl.textContent = 'unknown';
    }
    setBlindBanner(true, BLIND_TEXT);
    var ids = [
      'plan-review-sha',
      'plan-review-mode',
      'plan-review-seats',
      'plan-review-tainted',
      'plan-review-r1-count',
      'plan-review-open-blockers'
    ];
    for (var i = 0; i < ids.length; i += 1) {
      var el = getEl(ids[i]);
      if (el) {
        el.textContent = 'unknown';
        el.classList.remove('is-redacted');
        el.removeAttribute('data-redacted');
      }
    }
    var receiptEl = getEl('plan-review-receipt');
    if (receiptEl) {
      receiptEl.innerHTML = '<span class="plan-review-badge">unknown</span>';
    }
    var r1El = getEl('plan-review-r1-list');
    if (r1El) {
      r1El.innerHTML = '<div class="plan-redacted-box">' + esc(message || BLIND_TEXT) + '</div>';
    }
    var r2El = getEl('plan-review-r2-list');
    if (r2El) {
      r2El.innerHTML = '<div class="plan-empty">' + esc(message || '请选择 Plan Review 以查看交叉质询与收敛裁定。') + '</div>';
    }
  }

  function renderSummary(detail) {
    var stateEl = getEl('plan-review-state');
    if (stateEl) {
      stateEl.textContent = textOrUnknown(detail && (detail.state || detail.status));
    }
    var shaEl = getEl('plan-review-sha');
    if (shaEl) {
      var fullSha = extractPlanSha(detail);
      shaEl.textContent = fullSha ? fullSha.slice(0, 12) : 'unknown';
      if (fullSha) {
        shaEl.setAttribute('title', fullSha);
      } else {
        shaEl.removeAttribute('title');
      }
    }
    var modeEl = getEl('plan-review-mode');
    if (modeEl) {
      modeEl.textContent = textOrUnknown(detail && detail.cross_review_mode);
    }
    var seatsEl = getEl('plan-review-seats');
    if (seatsEl) {
      var seats = detail ? detail.required_seats : null;
      if (Array.isArray(seats)) {
        seatsEl.textContent = seats.length > 0 ? seats.join(', ') : '0';
      } else {
        seatsEl.textContent = textOrUnknown(seats);
      }
    }
    var taintedEl = getEl('plan-review-tainted');
    if (taintedEl) {
      var role = detail && hasText(detail.caller_role) ? String(detail.caller_role).trim().toLowerCase() : '';
      var hideTainted = Boolean(
        detail && (role === 'viewer' || detail.tainted_families_redacted === true || detail.redacted === true)
      );
      if (hideTainted) {
        taintedEl.textContent = 'redacted';
        taintedEl.classList.add('is-redacted');
        taintedEl.setAttribute('data-redacted', 'true');
      } else {
        taintedEl.classList.remove('is-redacted');
        taintedEl.removeAttribute('data-redacted');
        var tainted = detail ? detail.tainted_families : null;
        if (Array.isArray(tainted)) {
          taintedEl.textContent = tainted.length > 0 ? tainted.join(', ') : 'none';
        } else {
          taintedEl.textContent = textOrUnknown(tainted);
        }
      }
    }
    var r1CountEl = getEl('plan-review-r1-count');
    if (r1CountEl) {
      var cnt = r1SubmittedCount(detail);
      r1CountEl.textContent = (typeof cnt === 'number' && isFinite(cnt)) ? String(cnt) : 'unknown';
    }
    var blockersEl = getEl('plan-review-open-blockers');
    if (blockersEl) {
      var ob = openBlockersCount(detail);
      blockersEl.textContent = (typeof ob === 'number' && isFinite(ob)) ? String(ob) : 'unknown';
    }
    var receiptEl = getEl('plan-review-receipt');
    if (receiptEl) {
      var receiptObj = detail && detail.approval_receipt && typeof detail.approval_receipt === 'object' ? detail.approval_receipt : null;
      var receiptStatus = receiptObj && hasText(receiptObj.status)
        ? String(receiptObj.status)
        : (detail && hasText(detail.receipt_status)
          ? String(detail.receipt_status)
          : (detail && detail.has_approval_receipt === true ? 'receipt_present_redacted' : 'not_produced_yet'));
      var receiptSchema = receiptObj && hasText(receiptObj.schema) ? String(receiptObj.schema) : 'plan-approval-receipt/1';
      var receiptDigest = receiptObj && hasText(receiptObj.receipt_digest)
        ? String(receiptObj.receipt_digest).trim()
        : (detail && hasText(detail.approval_receipt_digest)
          ? String(detail.approval_receipt_digest).trim()
          : '');
      var digestHtml = receiptDigest
        ? '<span class="plan-receipt-digest" data-receipt-digest="' + esc(receiptDigest) + '" title="' + esc(receiptDigest) + '">' + esc(receiptDigest.slice(0, 12)) + '</span>'
        : '';
      receiptEl.innerHTML = '<span class="plan-review-badge" title="' + esc(receiptSchema) + '">' + esc(receiptStatus) + '</span>' + digestHtml;
    }
  }

  function renderFindingBlock(rawFinding, attrs) {
    var f = rawFinding && typeof rawFinding === 'object' ? rawFinding : {};
    var sev = normalizeSeverity(f.severity);
    return (
      '<div class="plan-finding-card"' + (attrs || '') + '>' +
      '<div class="plan-finding-head">' +
      '<span class="plan-review-badge ' + esc(sev.cls) + '">' + esc(sev.label) + '</span>' +
      '<code>' + esc(textOrUnknown(f.finding_id || f.id)) + '</code>' +
      '</div>' +
      '<dl class="plan-kv">' +
      '<dt>claim</dt><dd>' + esc(textOrUnknown(f.claim)) + '</dd>' +
      '<dt>evidence</dt><dd>' + esc(textOrUnknown(f.evidence)) + '</dd>' +
      '<dt>suggested_fix</dt><dd>' + esc(textOrUnknown(f.suggested_fix)) + '</dd>' +
      '</dl></div>'
    );
  }

  function renderR1SubmissionCard(sub) {
    var item = sub && typeof sub === 'object' ? sub : {};
    var seat = textOrUnknown(item.seat || item.role);
    var verdict = textOrUnknown(item.verdict);
    var family = textOrUnknown(item.origin_family);
    var actor = textOrUnknown(item.actor_id);
    var findings = Array.isArray(item.findings) ? item.findings : [];
    var verdictCls = verdict === 'PASS' ? 'plan-stance-endorse' : 'plan-stance-challenge';
    var html =
      '<article class="plan-r2-card plan-r1-submission" data-seat="' + esc(seat) + '">' +
      '<div class="plan-finding-head">' +
      '<span class="plan-review-badge">' + esc(seat) + '</span>' +
      '<span class="plan-review-badge ' + esc(verdictCls) + '">' + esc(verdict) + '</span>' +
      '<span class="plan-summary-label">origin_family: ' + esc(family) + '</span>' +
      '<span class="plan-summary-label">actor_id: ' + esc(actor) + '</span>' +
      '</div>';
    if (findings.length === 0) {
      html += '<div class="plan-empty plan-r1-seat-pass">' + esc(seat) + ' · ' + esc(verdict) + ' · 0 findings</div>';
    } else {
      for (var i = 0; i < findings.length; i += 1) {
        html += renderFindingBlock(findings[i], ' data-seat="' + esc(seat) + '"');
      }
    }
    return html + '</article>';
  }

  function renderRound1(detail, isolated) {
    var el = getEl('plan-review-r1-list');
    if (!el) {
      return;
    }
    if (isolated) {
      el.innerHTML =
        '<div class="plan-redacted-box">' +
        'Blind R1 尚未封轮（blind_r1_redacted / blind_isolated / r1_sealed=false），已严格隐藏同轮评审原文与 Finding。' +
        '</div>';
      return;
    }
    var submissions = [];
    if (detail && Array.isArray(detail.r1_submissions)) {
      submissions = detail.r1_submissions;
    } else if (detail && detail.r1 && Array.isArray(detail.r1.submissions)) {
      submissions = detail.r1.submissions;
    }
    var findings = [];
    if (detail && Array.isArray(detail.r1_findings)) {
      findings = detail.r1_findings;
    } else if (detail && Array.isArray(detail.round1_findings)) {
      findings = detail.round1_findings;
    } else if (detail && detail.r1 && Array.isArray(detail.r1.findings)) {
      findings = detail.r1.findings;
    }
    var html = [];
    var seenIds = {};
    for (var i = 0; i < submissions.length; i += 1) {
      var sub = submissions[i] && typeof submissions[i] === 'object' ? submissions[i] : {};
      var subFindings = Array.isArray(sub.findings) ? sub.findings : [];
      for (var k = 0; k < subFindings.length; k += 1) {
        var fid = subFindings[k] && (subFindings[k].finding_id || subFindings[k].id);
        if (hasText(fid)) seenIds[String(fid)] = true;
      }
      html.push(renderR1SubmissionCard(sub));
    }
    for (var j = 0; j < findings.length; j += 1) {
      var f = findings[j] && typeof findings[j] === 'object' ? findings[j] : {};
      var legacyId = f.finding_id || f.id;
      if (hasText(legacyId) && seenIds[String(legacyId)]) continue;
      html.push(renderFindingBlock(f, ''));
    }
    if (html.length === 0) {
      el.innerHTML = '<div class="plan-empty">R1 已封轮，暂无 Finding 记录。</div>';
      return;
    }
    el.innerHTML = html.join('');
  }

  function renderR2StanceBadge(rawStance, findingRef, note) {
    var st = normalizeStance(rawStance);
    var html =
      '<div class="plan-finding-head">' +
      '<span class="plan-review-badge ' + esc(st.cls) + '">' + esc(st.label) + '</span>' +
      '<span>finding_ref: <code>' + esc(textOrUnknown(findingRef)) + '</code></span>' +
      '</div>';
    if (hasText(note)) {
      html += '<div class="plan-empty">' + esc(String(note)) + '</div>';
    }
    return html;
  }

  function renderR2SubmissionCard(sub) {
    var item = sub && typeof sub === 'object' ? sub : {};
    var seat = textOrUnknown(item.seat || item.role);
    var verdict = textOrUnknown(item.verdict);
    var family = textOrUnknown(item.origin_family);
    var html =
      '<article class="plan-r2-card" data-seat="' + esc(seat) + '">' +
      '<div class="plan-finding-head">' +
      '<span class="plan-review-badge">' + esc(seat) + '</span>' +
      '<span class="plan-review-badge">' + esc(verdict) + '</span>' +
      '<span class="plan-summary-label">origin_family: ' + esc(family) + '</span>' +
      '</div>';
    var rendered = 0;
    if (hasText(item.stance)) {
      html += renderR2StanceBadge(item.stance, item.finding_ref, item.rationale || item.note || item.comment);
      rendered += 1;
    }
    if (Array.isArray(item.stances)) {
      for (var s = 0; s < item.stances.length; s += 1) {
        var stanceItem = item.stances[s];
        if (stanceItem && typeof stanceItem === 'object') {
          html += renderR2StanceBadge(
            stanceItem.stance, stanceItem.finding_ref || item.finding_ref,
            stanceItem.rationale || stanceItem.note || '');
        } else {
          html += renderR2StanceBadge(stanceItem, item.finding_ref, item.rationale || item.note || '');
        }
        rendered += 1;
      }
    }
    if (Array.isArray(item.cross_examinations)) {
      for (var x = 0; x < item.cross_examinations.length; x += 1) {
        var ce = item.cross_examinations[x] && typeof item.cross_examinations[x] === 'object'
          ? item.cross_examinations[x]
          : {};
        html += renderR2StanceBadge(ce.stance, ce.finding_ref, ce.rationale || ce.note || '');
        rendered += 1;
      }
    }
    if (!rendered) {
      html += '<div class="plan-empty">' + esc(seat) + ' · ' + esc(verdict) + '（无交叉质询立场条目）</div>';
    }
    var findings = [];
    if (Array.isArray(item.new_findings)) findings = findings.concat(item.new_findings);
    if (Array.isArray(item.findings)) findings = findings.concat(item.findings);
    for (var f = 0; f < findings.length; f += 1) {
      html += renderFindingBlock(findings[f], ' data-seat="' + esc(seat) + '"');
    }
    return html + '</article>';
  }

  function renderRound2(detail, isolated) {
    var el = getEl('plan-review-r2-list');
    if (!el) {
      return;
    }
    var conv = detail && detail.convergence && typeof detail.convergence === 'object'
      ? detail.convergence
      : null;
    var verdict = textOrUnknown(detail && (
      detail.convergence_verdict ||
      (conv && conv.converged_status) ||
      detail.converged_status ||
      (detail.r2 && detail.r2.verdict)
    ));
    var openBlockers = openBlockersCount(detail);
    var overrideBlocked = conv && typeof conv.majority_override_blocked === 'boolean'
      ? conv.majority_override_blocked
      : (detail && typeof detail.majority_override_blocked === 'boolean'
        ? detail.majority_override_blocked
        : null);
    var html = [
      '<div class="plan-verdict-box">收敛裁定：<strong>' + esc(verdict) + '</strong>' +
      (openBlockers !== null ? ' · open_blocker_ids: ' + esc(String(openBlockers)) : '') +
      (overrideBlocked !== null ? ' · majority_override_blocked: ' + esc(String(overrideBlocked)) : '') +
      '</div>'
    ];
    if (openBlockers !== null && openBlockers > 0) {
      html.push(
        '<div class="plan-redacted-box">' +
        esc(BLOCKER_RULE_TEXT) + '（当前 open_blockers_count=' + esc(String(openBlockers)) + '）。' +
        '</div>'
      );
    }
    if (isolated) {
      html.push(
        '<div class="plan-redacted-box">' +
        'Blind R1 隔离期间暂停展示 Round 2 交叉质询原文，防止未封轮内容经 R2 泄露。' +
        '</div>'
      );
      el.innerHTML = html.join('');
      return;
    }
    var submissions = [];
    if (detail && Array.isArray(detail.r2_submissions)) {
      submissions = detail.r2_submissions;
    } else if (detail && detail.r2 && Array.isArray(detail.r2.submissions)) {
      submissions = detail.r2.submissions;
    }
    var entries = [];
    if (detail && Array.isArray(detail.r2_entries)) {
      entries = detail.r2_entries;
    } else if (detail && Array.isArray(detail.round2_entries)) {
      entries = detail.round2_entries;
    } else if (detail && detail.r2 && Array.isArray(detail.r2.entries)) {
      entries = detail.r2.entries;
    }
    for (var s = 0; s < submissions.length; s += 1) {
      html.push(renderR2SubmissionCard(submissions[s]));
    }
    for (var i = 0; i < entries.length; i += 1) {
      var e = entries[i] && typeof entries[i] === 'object' ? entries[i] : {};
      var note = e.redacted === true ? 'content_redacted' : textOrUnknown(e.note || e.rationale || e.comment);
      html.push(
        '<article class="plan-r2-card">' +
        renderR2StanceBadge(e.stance, e.finding_ref, note) +
        '</article>'
      );
    }
    if (submissions.length === 0 && entries.length === 0) {
      html.push('<div class="plan-empty">暂无 Round 2 交叉质询记录。</div>');
    }
    el.innerHTML = html.join('');
  }

  function advisoryVerdictBadge(verdict) {
    var upper = String(verdict || '').trim().toUpperCase();
    if (upper === 'CLEAR') {
      return { cls: 'plan-advisory-verdict-clear', text: 'CLEAR · 无异议' };
    }
    if (upper === 'CONCERNS') {
      return { cls: 'plan-advisory-verdict-concerns', text: 'CONCERNS · 提示关注' };
    }
    return { cls: '', text: textOrUnknown(verdict) };
  }

  function renderAdvisorySubmissionCard(sub) {
    var item = sub && typeof sub === 'object' ? sub : {};
    var rawSeat = textOrUnknown(item.seat || item.role || 'ADVISORY-1');
    var seat = /^ADVISORY/i.test(rawSeat) ? rawSeat : 'ADVISORY · ' + rawSeat;
    var verdict = advisoryVerdictBadge(item.verdict);
    var family = textOrUnknown(item.origin_family);
    var actor = textOrUnknown(item.actor_id);
    var findings = Array.isArray(item.findings) ? item.findings : [];
    var html =
      '<article class="plan-r2-card plan-advisory-seat" data-advisory-seat="' + esc(seat) + '">' +
      '<div class="plan-finding-head">' +
      '<span class="plan-review-badge plan-advisory-seat-badge">' + esc(seat) + '</span>' +
      '<span class="plan-review-badge plan-advisory-zero-vote">0 票权顾问（不计入法定人数/无否决权）</span>' +
      '<span class="plan-review-badge ' + esc(verdict.cls) + '">' + esc(verdict.text) + '</span>' +
      '<span class="plan-summary-label">origin_family: ' + esc(family) + '</span>' +
      '<span class="plan-summary-label">actor_id: ' + esc(actor) + '</span>' +
      '</div>' +
      '<div class="plan-empty">voting_weight: 0 · advisory_only: true</div>';
    if (findings.length === 0) {
      html += '<div class="plan-empty">' + esc(seat) + ' · 0 findings</div>';
    } else {
      for (var i = 0; i < findings.length; i += 1) {
        html += renderFindingBlock(findings[i], ' data-advisory-seat="' + esc(seat) + '"');
      }
    }
    return html + '</article>';
  }

  function advisoryRedactedCount(detail) {
    if (!detail || typeof detail !== 'object') return null;
    var raw = detail.advisory_count !== undefined ? detail.advisory_count : detail.advisory_total;
    if (typeof raw === 'number' && isFinite(raw) && raw >= 0) return Math.floor(raw);
    return null;
  }

  function advisoryVerdictDistribution(detail) {
    var raw = detail && typeof detail === 'object' ? detail.advisory_verdicts : null;
    var clear = null, concerns = null;
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
      var keys = Object.keys(raw);
      for (var i = 0; i < keys.length; i += 1) {
        var key = String(keys[i]).trim().toUpperCase();
        var val = raw[keys[i]];
        if (typeof val === 'number' && isFinite(val) && val >= 0) {
          if (key === 'CLEAR') clear = (clear || 0) + Math.floor(val);
          if (key === 'CONCERNS') concerns = (concerns || 0) + Math.floor(val);
        }
      }
    } else if (Array.isArray(raw)) {
      for (var j = 0; j < raw.length; j += 1) {
        var token = String(raw[j] || '').trim().toUpperCase();
        if (token === 'CLEAR') clear = (clear || 0) + 1;
        if (token === 'CONCERNS') concerns = (concerns || 0) + 1;
      }
    }
    return { clear: clear, concerns: concerns };
  }

  function renderAdvisorySection(detail, isolated) {
    var el = getEl('plan-review-advisory-list');
    if (!el) return;
    if (isolated) {
      el.innerHTML =
        '<div class="plan-redacted-box">' +
        'Blind R1 盲审隔离中：未封轮前严禁展示 0 票权顾问席的席位、family、actor 与 findings。' +
        '</div>';
      return;
    }
    var submissions = detail && Array.isArray(detail.advisory_submissions)
      ? detail.advisory_submissions
      : [];
    if (submissions.length > 0) {
      var cards = [];
      for (var i = 0; i < submissions.length; i += 1) {
        cards.push(renderAdvisorySubmissionCard(submissions[i]));
      }
      el.innerHTML = cards.join('');
      return;
    }
    var count = advisoryRedactedCount(detail);
    var dist = advisoryVerdictDistribution(detail);
    if (count !== null || dist.clear !== null || dist.concerns !== null) {
      var parts = [];
      if (count !== null) parts.push('顾问席 ' + String(count) + ' 席');
      if (dist.clear !== null) parts.push('CLEAR ' + String(dist.clear));
      if (dist.concerns !== null) parts.push('CONCERNS ' + String(dist.concerns));
      el.innerHTML =
        '<div class="plan-empty" data-advisory-redacted="true">脱敏视图：' +
        esc(parts.join(' · ')) + '（仅粗粒度计数与结论分布）</div>';
      return;
    }
    el.innerHTML = '<div class="plan-empty">暂无 0 票权顾问席记录（advisory_submissions 为空）。</div>';
  }

  function renderPlanDetail(detail) {
    var isolated = isBlindIsolated(detail);
    setBlindBanner(isolated, BLIND_TEXT);
    renderSummary(detail);
    renderAdvisorySection(detail, isolated);
    if (detail && detail.plan === null && (planIsAmbiguous(detail, null) || planIsTruncated(detail))) {
      var msg = diagnosticMessagesFor(detail, null).join(' ');
      var r1El = getEl('plan-review-r1-list');
      if (r1El) {
        r1El.innerHTML = '<div class="plan-redacted-box">' + esc(msg) + '</div>';
      }
      var r2El = getEl('plan-review-r2-list');
      if (r2El) {
        r2El.innerHTML = '<div class="plan-empty">' + esc(msg) + '</div>';
      }
      return;
    }
    renderRound1(detail, isolated);
    renderRound2(detail, isolated);
  }

  function bindControls() {
    var root = getEl('plan-review-panel');
    if (!root || root.getAttribute('data-coop-plan-review-bound') === '1') {
      return;
    }
    root.setAttribute('data-coop-plan-review-bound', '1');
    var sel = getEl('plan-review-select');
    if (sel) {
      sel.addEventListener('change', function () {
        var picked = splitPlanOptionValue(sel.value);
        loadPlan(picked.planId, picked.planSha256);
      });
    }
    var btn = getEl('plan-review-refresh');
    if (btn) {
      btn.addEventListener('click', function () {
        reload(state.projectId);
      });
    }
    var moreBtn = getEl('plan-review-load-more');
    if (moreBtn) {
      moreBtn.addEventListener('click', function () {
        loadMorePlans();
      });
    }
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('coop:telemetry-updated', onPlanLiveEvent);
      window.addEventListener('coop:turns-updated', onPlanLiveEvent);
    }
  }

  function resolveTargetPlan() {
    var items = allPlanItems();
    var first = normalizedPlanItem(items.length > 0 ? items[0] : { plan_id: '' });
    var firstId = String(first.plan_id || first.id || '').trim();
    if (!hasText(state.selectedPlanId)) {
      return { planId: firstId, planSha256: extractPlanSha(first) };
    }
    for (var i = 0; i < items.length; i += 1) {
      var item = normalizedPlanItem(items[i]);
      var pid = String(item.plan_id || item.id || '').trim();
      var sha = extractPlanSha(item);
      if (pid !== state.selectedPlanId) continue;
      if (!state.selectedPlanSha || sha === state.selectedPlanSha) {
        return { planId: pid, planSha256: sha };
      }
    }
    return { planId: firstId, planSha256: extractPlanSha(first) };
  }

  function applyPagination(payload) {
    if (payload && typeof payload === 'object' && payload.pagination &&
        typeof payload.pagination === 'object') {
      state.pagination = payload.pagination;
    } else {
      state.pagination = null;
    }
    renderPaginationInfo();
  }

  function appendPlans(payload) {
    var incoming = extractPlans(payload);
    var seen = {};
    var existingItems = allPlanItems();
    for (var i = 0; i < existingItems.length; i += 1) {
      var existing = normalizedPlanItem(existingItems[i]);
      seen[textOrUnknown(existing.plan_id || existing.id) + '::' + extractPlanSha(existing)] = true;
    }
    for (var j = 0; j < incoming.length; j += 1) {
      var item = normalizedPlanItem(incoming[j]);
      var key = textOrUnknown(item.plan_id || item.id) + '::' + extractPlanSha(item);
      if (!seen[key]) {
        state.plans.push(item);
        seen[key] = true;
      }
    }
    state.listMeta = payload && typeof payload === 'object' ? payload : state.listMeta;
    applyPagination(payload);
    renderPlanSelect();
    renderDiagnosticBanner();
  }

  function clearListDiagnostics() {
    state.pagination = null;
    state.listMeta = null;
    state.detailMeta = null;
    renderPaginationInfo();
    renderDiagnosticBanner();
  }

  function reload(projectId, opts) {
    bindControls();
    var options = opts && typeof opts === 'object' ? opts : {};
    var preserveSelection = Boolean(options.preserveSelection);
    var nextProject = projectId === undefined || projectId === null ? '' : String(projectId).trim();
    var projectChanged = nextProject !== state.projectId;
    var prevId = (!projectChanged && preserveSelection) ? state.selectedPlanId : '';
    var prevSha = (!projectChanged && preserveSelection) ? state.selectedPlanSha : '';
    var prevItem = (hasText(prevId))
      ? (findPlanItem(allPlanItems(), prevId, prevSha) || state.retainedPlan)
      : null;
    state.projectId = nextProject;
    state.listSeq += 1;
    var seq = state.listSeq;
    abortController(state.listController);
    abortController(state.moreController);
    state.listController = makeAbortController();

    if (projectChanged) {
      state.reqSeq += 1;
      abortController(state.detailController);
      state.detailController = null;
      state.plans = [];
      state.selectedPlanId = '';
      state.selectedPlanSha = '';
      state.retainedPlan = null;
      clearListDiagnostics();
      state.detailMeta = null;
      renderPlanSelect();
      renderDiagnosticBanner();
      resetDetailView('项目已切换，等待加载 Plan Review…');
    }
    if (!nextProject) {
      state.plans = [];
      state.selectedPlanId = '';
      state.selectedPlanSha = '';
      state.retainedPlan = null;
      clearListDiagnostics();
      renderPlanSelect();
      resetDetailView('请先选择项目。');
      return Promise.resolve(null);
    }

    var startSelVer = state.selectionVersion;
    var url = '/api/v1/plan-reviews?project=' + encodeURIComponent(nextProject) +
      '&project_id=' + encodeURIComponent(nextProject) + '&offset=0&limit=32';
    var opts = { method: 'GET', headers: buildAuthHeaders() };
    if (state.listController) {
      opts.signal = state.listController.signal;
    }

    return fetch(url, opts)
      .then(function (resp) {
        if (seq !== state.listSeq || state.projectId !== nextProject) {
          return null;
        }
        if (resp.status === 404) {
          state.plans = [];
          state.selectedPlanId = '';
          state.selectedPlanSha = '';
          state.retainedPlan = null;
          clearListDiagnostics();
          renderPlanSelect();
          resetDetailView('评审资源不存在或无权访问 (404)。');
          return null;
        }
        if (!resp.ok) {
          throw new Error('HTTP ' + resp.status);
        }
        return resp.json();
      })
      .then(function (payload) {
        if (payload === null || seq !== state.listSeq || state.projectId !== nextProject) {
          return null;
        }
        var selectionChanged = state.selectionVersion !== startSelVer;
        var currentId = state.selectedPlanId;
        var currentSha = state.selectedPlanSha;
        var currentItem = hasText(currentId)
          ? (findPlanItem(state.plans, currentId, currentSha) || state.retainedPlan)
          : null;
        state.plans = extractPlans(payload);
        state.listMeta = payload && typeof payload === 'object' ? payload : null;
        applyPagination(payload);
        renderDiagnosticBanner();
        if (selectionChanged) {
          if (hasText(currentId) && !findPlanItem(state.plans, currentId, currentSha)) {
            state.retainedPlan = currentItem && typeof currentItem === 'object'
              ? currentItem
              : { plan_id: currentId, plan_sha256: currentSha };
          } else {
            state.retainedPlan = null;
          }
          renderPlanSelect();
          return payload;
        }
        var preservePrev = Boolean(
          !projectChanged && preserveSelection && hasText(prevId) &&
          !findPlanItem(state.plans, prevId, prevSha)
        );
        if (preservePrev) {
          state.retainedPlan = prevItem && typeof prevItem === 'object'
            ? prevItem
            : { plan_id: prevId, plan_sha256: prevSha };
          state.selectedPlanId = prevId;
          state.selectedPlanSha = prevSha;
          renderPlanSelect();
          return loadPlan(prevId, prevSha);
        }
        state.retainedPlan = null;
        if (state.plans.length === 0) {
          state.selectedPlanId = '';
          state.selectedPlanSha = '';
          renderPlanSelect();
          resetDetailView('当前项目暂无 Plan Review。');
          return payload;
        }
        var target = resolveTargetPlan();
        state.selectedPlanId = target.planId;
        state.selectedPlanSha = target.planSha256;
        renderPlanSelect();
        if (target.planId) {
          return loadPlan(target.planId, target.planSha256);
        }
        return payload;
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== state.listSeq || state.projectId !== nextProject) {
          return null;
        }
        state.plans = [];
        state.selectedPlanId = '';
        state.selectedPlanSha = '';
        state.retainedPlan = null;
        clearListDiagnostics();
        renderPlanSelect();
        resetDetailView('Plan Review 列表加载失败：' + (err && err.message ? err.message : 'unknown'));
        return null;
      });
  }

  function loadPlan(planId, planSha) {
    bindControls();
    var parsed = splitPlanOptionValue(planId);
    var pid = parsed.planId;
    var sha = planSha !== undefined && planSha !== null && hasText(planSha)
      ? String(planSha).trim()
      : parsed.planSha256;
    if (!sha) {
      var matches = [];
      var matchItems = allPlanItems();
      for (var i = 0; i < matchItems.length; i += 1) {
        var item = normalizedPlanItem(matchItems[i]);
        if (String(item.plan_id || item.id || '').trim() === pid) matches.push(item);
      }
      if (matches.length === 1 && extractPlanSha(matches[0])) sha = extractPlanSha(matches[0]);
    }
    var reqProject = state.projectId;
    state.reqSeq += 1;
    var seq = state.reqSeq;
    abortController(state.detailController);
    state.detailController = makeAbortController();
    state.selectedPlanId = pid;
    state.selectedPlanSha = sha;
    state.selectionVersion += 1;
    state.detailMeta = null;
    renderDiagnosticBanner();

    var encodedValue = sha ? pid + '::' + sha : pid;
    var sel = getEl('plan-review-select');
    if (sel && sel.value !== encodedValue) {
      sel.value = encodedValue;
    }
    if (!pid || !reqProject) {
      resetDetailView('请选择 Plan Review 以查看详情。');
      return Promise.resolve(null);
    }

    resetDetailView('加载 Plan Review 详情中…');
    var url = '/api/v1/plan-reviews/' + encodeURIComponent(pid) + '?';
    if (sha) {
      url += 'plan_sha256=' + encodeURIComponent(sha) + '&';
    }
    url += 'project=' + encodeURIComponent(reqProject) +
      '&project_id=' + encodeURIComponent(reqProject);
    var opts = { method: 'GET', headers: buildAuthHeaders() };
    if (state.detailController) {
      opts.signal = state.detailController.signal;
    }

    return fetch(url, opts)
      .then(function (resp) {
        if (seq !== state.reqSeq || state.projectId !== reqProject || state.selectedPlanId !== pid) {
          return null;
        }
        if (resp.status === 404) {
          var jsonPromise = typeof resp.json === 'function' ? resp.json() : Promise.resolve(null);
          return jsonPromise.then(function (errPayload) {
            if (seq !== state.reqSeq || state.projectId !== reqProject || state.selectedPlanId !== pid) {
              return null;
            }
            state.detailMeta = errPayload && typeof errPayload === 'object' ? errPayload : null;
            renderDiagnosticBanner();
            resetDetailView('所选 Plan Review 版本不存在或已不可用 (404)。');
            return null;
          }, function () {
            if (seq !== state.reqSeq || state.projectId !== reqProject || state.selectedPlanId !== pid) {
              return null;
            }
            resetDetailView('所选 Plan Review 版本不存在或已不可用 (404)。');
            return null;
          });
        }
        if (!resp.ok) {
          throw new Error('HTTP ' + resp.status);
        }
        return resp.json();
      })
      .then(function (detail) {
        if (detail === null || seq !== state.reqSeq || state.projectId !== reqProject || state.selectedPlanId !== pid) {
          return null;
        }
        state.detailMeta = detail && typeof detail === 'object' ? detail : null;
        renderDiagnosticBanner();
        renderPlanDetail(detail);
        return detail;
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== state.reqSeq || state.projectId !== reqProject || state.selectedPlanId !== pid) {
          return null;
        }
        state.detailMeta = null;
        renderDiagnosticBanner();
        resetDetailView('Plan Review 详情加载失败：' + (err && err.message ? err.message : 'unknown'));
        return null;
      });
  }

  function loadMorePlans() {
    bindControls();
    var pg = state.pagination;
    var pid = state.projectId ? String(state.projectId) : '';
    if (!pid || !pg || !pg.has_more || pg.next_offset === null || pg.next_offset === undefined) {
      return Promise.resolve(null);
    }
    var offset = Number(pg.next_offset);
    if (!isFinite(offset) || offset < 0) {
      return Promise.resolve(null);
    }
    var seq = state.listSeq;
    abortController(state.moreController);
    state.moreController = makeAbortController();
    var url = '/api/v1/plan-reviews?project=' + encodeURIComponent(pid) +
      '&project_id=' + encodeURIComponent(pid) +
      '&offset=' + encodeURIComponent(String(offset)) + '&limit=32';
    var opts = { method: 'GET', headers: buildAuthHeaders() };
    if (state.moreController) {
      opts.signal = state.moreController.signal;
    }
    return fetch(url, opts)
      .then(function (resp) {
        if (seq !== state.listSeq || state.projectId !== pid) {
          return null;
        }
        if (!resp.ok) {
          throw new Error('HTTP ' + resp.status);
        }
        return resp.json();
      })
      .then(function (payload) {
        if (payload === null || seq !== state.listSeq || state.projectId !== pid) {
          return null;
        }
        appendPlans(payload);
        return payload;
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== state.listSeq || state.projectId !== pid) {
          return null;
        }
        return null;
      });
  }

  if (typeof window !== 'undefined') {
    window.__coopPlanReviewUI = {
      reload: reload,
      loadPlan: loadPlan,
      loadMorePlans: loadMorePlans
    };
  }
  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', bindControls);
    } else {
      bindControls();
    }
  }
})();"""


def render_plan_review_pane_html() -> str:
    """Return the Layer 6 HTML markup for the Plan Cross-Review pane."""
    return _PLAN_REVIEW_HTML


def get_plan_review_client_js() -> str:
    """Return the self-contained client JS for window.__coopPlanReviewUI."""
    return _PLAN_REVIEW_JS
