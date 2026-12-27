"""Layer 6 pure HTML and client JS for the Master-Detail session manager UI."""

from __future__ import annotations

__all__ = [
    "render_session_manager_pane_html",
    "get_session_manager_client_js",
]

_SESSION_MANAGER_HTML = """<style>
#session-manager-panel { display: flex; flex-direction: column; gap: 12px; color: var(--ink); font-family: inherit; }
.master-detail-grid { display: grid; grid-template-columns: minmax(260px, 340px) minmax(0, 1fr); gap: 12px; align-items: start; }
@media (max-width: 820px) { .master-detail-grid { grid-template-columns: 1fr; } }
#session-list-pane, #session-detail-pane { border: 1px solid var(--border); border-radius: 10px; background: var(--surface); padding: 12px; min-width: 0; }
.session-toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; margin-bottom: 8px; }
.session-bucket-bar { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.session-bucket-pill, #session-refresh-btn, .session-subtab { border: 1px solid var(--border); background: var(--surface-subtle); color: inherit; border-radius: 999px; padding: 4px 10px; font-size: 12px; cursor: pointer; }
.session-bucket-pill.is-active, .session-subtab.is-active { background: var(--accent); border-color: var(--accent); color: var(--surface); }
.session-archived-label { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); cursor: pointer; }
#session-show-archived { margin: 0; }
#session-list-status { font-size: 12px; color: var(--muted); margin-bottom: 8px; }
#session-list-items { display: flex; flex-direction: column; gap: 6px; max-height: 540px; overflow-y: auto; }
.session-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 8px; width: 100%; text-align: left; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: inherit; padding: 8px 10px; cursor: pointer; }
.session-row.is-selected { border-color: var(--accent); background: var(--accent-soft); }
.session-row-title { font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.session-row-ts, .session-row-count { font-size: 11px; color: var(--muted); }
.session-row-count { text-align: right; }
.session-lifecycle-badge, .session-badge { display: inline-flex; align-items: center; border-radius: 999px; padding: 2px 8px; font-size: 11px; font-weight: 600; background: var(--surface-subtle); color: var(--ink); }
.badge-active { background: var(--status-ok-bg); color: var(--status-ok); }
.badge-resumable { background: var(--accent-soft); color: var(--accent-ink); }
.badge-gc_candidate { background: var(--status-warn-bg); color: var(--status-warn); }
.badge-unknown, .badge-not-produced { background: var(--surface-subtle); color: var(--muted); }
.session-detail-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 10px; padding-bottom: 8px; border-bottom: 1px solid var(--border); }
.session-detail-title { font-size: 15px; font-weight: 700; }
.session-detail-id { font-size: 12px; color: var(--muted); font-family: monospace; }
.session-subtab-bar { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
#session-sub-models, #session-sub-stage, #session-sub-messages { min-width: 0; }
.session-table-wrap { overflow-x: auto; }
.session-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.session-table th, .session-table td { border-bottom: 1px solid var(--border); padding: 6px 8px; text-align: left; vertical-align: top; white-space: nowrap; }
.session-section-title { font-size: 12px; font-weight: 700; margin: 10px 0 6px; color: var(--ink); }
.session-readonly-banner { display: inline-flex; align-items: center; gap: 6px; border: 1px solid var(--accent); background: var(--accent-soft); color: var(--accent-ink); border-radius: 6px; padding: 4px 10px; font-size: 12px; font-weight: 600; margin-bottom: 8px; }
.session-redacted-banner { border: 1px solid var(--status-warn); background: var(--status-warn-bg); color: var(--status-warn); border-radius: 6px; padding: 8px 10px; font-size: 12px; margin-bottom: 8px; }
.session-checkpoint-card { border: 1px dashed var(--border); border-radius: 8px; padding: 10px; margin-top: 8px; background: var(--surface-subtle); }
.session-note, .session-empty { font-size: 12px; color: var(--muted); margin: 6px 0; }
.session-kv { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 4px 12px; font-size: 12px; margin: 0; }
.session-kv dt { font-weight: 600; color: var(--muted); }
.session-kv dd { margin: 0; word-break: break-word; }
.session-stage-list, .session-grant-list { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 6px; font-size: 12px; }
.session-stage-item { display: flex; justify-content: space-between; align-items: center; gap: 8px; border: 1px solid var(--border); border-radius: 6px; padding: 6px 8px; }
.session-msg-card { border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; margin-bottom: 6px; font-size: 12px; }
.session-msg-card.is-redacted { background: var(--status-warn-bg); border-color: var(--status-warn); }
.session-msg-meta { display: flex; flex-wrap: wrap; gap: 8px; font-size: 11px; color: var(--muted); margin-bottom: 4px; }
.session-msg-body { white-space: pre-wrap; word-break: break-word; }
.session-owner-rotation-actions { border: 1px solid var(--accent); border-radius: 10px; background: var(--surface-subtle); padding: 10px; margin: 10px 0; }
.session-rotation-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 8px; margin-top: 8px; }
.session-rotation-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
.session-rotation-field input { border: 1px solid var(--border); border-radius: 6px; background: var(--surface); color: var(--ink); padding: 5px 7px; font-size: 12px; min-width: 0; }
.session-rotation-action-btn { border: 1px solid var(--accent); background: var(--accent); color: var(--surface); border-radius: 6px; padding: 6px 10px; font-size: 12px; font-weight: 600; cursor: pointer; }
.session-rotation-action-btn.is-secondary { background: var(--surface); color: var(--accent-ink); }
#session-rotation-action-status { font-size: 12px; margin-top: 8px; color: var(--ink); white-space: pre-wrap; word-break: break-word; }
</style>
<section id="session-manager-panel" aria-label="Session Manager">
  <div class="master-detail-grid">
    <aside id="session-list-pane" aria-label="Session List">
      <div class="session-toolbar">
        <label class="session-archived-label" for="session-show-archived">
          <input id="session-show-archived" type="checkbox" />
          <span>显示归档 / gc_candidate</span>
        </label>
        <button id="session-refresh-btn" type="button">刷新</button>
      </div>
      <div class="session-bucket-bar" role="group" aria-label="Session lifecycle filters">
        <button type="button" class="session-bucket-pill is-active" data-session-bucket="all" aria-pressed="true">all</button>
        <button type="button" class="session-bucket-pill" data-session-bucket="active" aria-pressed="false">active</button>
        <button type="button" class="session-bucket-pill" data-session-bucket="resumable" aria-pressed="false">resumable</button>
        <button type="button" class="session-bucket-pill" data-session-bucket="gc_candidate" aria-pressed="false">gc_candidate</button>
      </div>
      <div id="session-list-status" role="status" aria-live="polite">等待加载会话…</div>
      <div id="session-list-items">
        <div class="session-empty">请先选择项目并加载会话列表。</div>
      </div>
    </aside>
    <div id="session-detail-pane" aria-label="Session Detail">
      <div id="session-detail-header" class="session-detail-head">未选择会话</div>
      <div class="session-subtab-bar" role="tablist" aria-label="Session detail tabs">
        <button type="button" class="session-subtab is-active" role="tab" data-session-subtab="models" aria-controls="session-sub-models" aria-selected="true">Tracing &amp; 模型调用</button>
        <button type="button" class="session-subtab" role="tab" data-session-subtab="stage" aria-controls="session-sub-stage" aria-selected="false">Stage 与语义检查点</button>
        <button type="button" class="session-subtab" role="tab" data-session-subtab="messages" aria-controls="session-sub-messages" aria-selected="false">消息、授权与生命周期</button>
      </div>
      <section id="session-owner-rotation-actions" class="session-owner-rotation-actions" data-owner-only="1" hidden aria-label="Owner Session Rotation Actions">
        <div class="session-section-title">Owner 续传、手动轮换与中止恢复</div>
        <div id="session-rotation-decision-status" data-section="rotation-decision">rotation_decision: unknown</div>
        <div class="session-rotation-grid">
          <label class="session-rotation-field">续传 expected_head<input id="session-continue-expected-head" type="text" autocomplete="off" /></label>
          <label class="session-rotation-field">续传 idempotency_key<input id="session-continue-idempotency-key" type="text" autocomplete="off" /></label>
          <button id="session-continue-btn" class="session-rotation-action-btn" type="button" data-session-action="continue">续传 Continue</button>
          <label class="session-rotation-field">轮换 anchor_id<input id="session-rotate-anchor-id" type="text" autocomplete="off" /></label>
          <label class="session-rotation-field">轮换 checkpoint_id<input id="session-rotate-checkpoint-id" type="text" autocomplete="off" /></label>
          <label class="session-rotation-field">轮换 expected_head<input id="session-rotate-expected-head" type="text" autocomplete="off" /></label>
          <label class="session-rotation-field">rotation_id（可选）<input id="session-rotate-rotation-id" type="text" autocomplete="off" /></label>
          <label class="session-rotation-field">new_permission_set（可选）<input id="session-rotate-permission-set" type="text" autocomplete="off" /></label>
          <button id="session-rotate-btn" class="session-rotation-action-btn" type="button" data-session-action="rotate">手动轮换 Rotate</button>
          <label class="session-rotation-field">恢复 rotation_id<input id="session-recover-rotation-id" type="text" autocomplete="off" /></label>
          <label class="session-rotation-field">expected_old_session_id（可选）<input id="session-recover-expected-old" type="text" autocomplete="off" /></label>
          <button id="session-recover-btn" class="session-rotation-action-btn is-secondary" type="button" data-session-action="recover">中止恢复 Recover</button>
        </div>
        <div id="session-rotation-action-status" role="status" aria-live="polite">等待 owner 选择会话</div>
      </section>
      <div id="session-sub-models" role="tabpanel" class="is-active">
        <div class="session-empty">请选择左侧会话以查看 configured_model / selected_model / observed_model_id、duration_ms、status 与 token_usage / cost_estimate（缺省显式标注 unknown）。</div>
      </div>
      <div id="session-sub-stage" role="tabpanel" hidden>
        <div class="session-checkpoint-card">
          <div class="session-section-title">SemanticCheckpoint</div>
          <span class="session-badge badge-not-produced">not_produced_yet</span>
          <p class="session-note">语义检查点尚未由 Slice C 生产者生成（not_produced_yet），绝不伪造完成状态。</p>
        </div>
      </div>
      <div id="session-sub-messages" role="tabpanel" hidden>
        <div class="session-readonly-banner">只读快照 · 不改写投递状态</div>
        <div class="session-empty">请选择左侧会话以查看消息快照、授权与生命周期；viewer 或无正文权限调用方将显式展示 content_redacted 提示。</div>
      </div>
    </div>
  </div>
</section>"""

_SESSION_MANAGER_JS = r"""(function () {
  "use strict";

  var VALID_BUCKETS = { all: 1, active: 1, resumable: 1, gc_candidate: 1 };
  var VALID_LIFECYCLES = { active: 1, resumable: 1, gc_candidate: 1 };
  var VALID_SUBTABS = { models: 1, stage: 1, messages: 1 };

  var state = {
    projectId: '',
    authEpoch: 0,
    lastGlobalViewer: null,
    selectedContentRedacted: null,
    sessions: [],
    selectedSessionId: '',
    activeBucket: 'all',
    showArchived: false,
    activeSubtab: 'models',
    listSeq: 0,
    detailSeq: 0,
    listController: null,
    detailController: null,
    rotationKeySession: ''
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

  function resolveDefaultProjectId() {
    var switcher = getEl('project-switcher');
    if (switcher && hasText(switcher.value)) {
      return String(switcher.value).trim();
    }
    var panel = getEl('session-manager-panel');
    if (panel && typeof panel.getAttribute === 'function') {
      var attr = panel.getAttribute('data-project-id');
      if (hasText(attr)) {
        return String(attr).trim();
      }
    }
    return '';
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

  function normalizeLifecycle(raw) {
    if (!hasText(raw)) {
      return 'unknown';
    }
    var lc = String(raw).trim().toLowerCase();
    return VALID_LIFECYCLES[lc] ? lc : 'unknown';
  }

  function isArchivedItem(item) {
    if (!item || typeof item !== 'object') {
      return false;
    }
    if (item.archived === true) {
      return true;
    }
    var raw = String(item.lifecycle || item.lifecycle_bucket || item.state || item.status || '').trim().toLowerCase();
    return raw === 'gc_candidate' || raw === 'archived';
  }

  function extractSessions(payload) {
    if (Array.isArray(payload)) {
      return payload;
    }
    if (payload && typeof payload === 'object') {
      if (Array.isArray(payload.sessions)) {
        return payload.sessions;
      }
      if (Array.isArray(payload.items)) {
        return payload.items;
      }
    }
    return [];
  }

  function formatCount(item) {
    var count = item.invocation_count;
    if (count === null || count === undefined) {
      count = item.turn_count;
    }
    if (count === null || count === undefined) {
      count = item.turns;
    }
    if (count === null || count === undefined) {
      if (Array.isArray(item.invocations)) {
        count = item.invocations.length;
      }
    }
    if (typeof count === 'number' && isFinite(count) && count >= 0) {
      return String(count) + ' turns';
    }
    return 'unknown';
  }

  function formatTokenUsage(usage) {
    if (usage === null || usage === undefined || usage === '' || String(usage).toLowerCase() === 'unknown') {
      return 'unknown';
    }
    if (typeof usage === 'number' && isFinite(usage)) {
      return String(usage);
    }
    if (typeof usage === 'object') {
      var source = hasText(usage.usage_source) ? String(usage.usage_source) : '';
      if (source.toLowerCase() === 'unknown' || String(usage.status || '').toLowerCase() === 'unknown') {
        return 'unknown';
      }
      var fields = [
        ['in', 'input_tokens'],
        ['cached', 'cached_input_tokens'],
        ['out', 'output_tokens'],
        ['reasoning', 'reasoning_tokens'],
        ['total', 'total_tokens']
      ];
      var parts = [];
      for (var i = 0; i < fields.length; i += 1) {
        var tokenVal = usage[fields[i][1]];
        if (typeof tokenVal === 'number' && isFinite(tokenVal)) {
          parts.push(fields[i][0] + ':' + tokenVal);
        }
      }
      if (parts.length === 0) {
        return 'unknown';
      }
      var text = parts.join(' / ');
      if (source) {
        text += ' (' + source + ')';
      }
      return text;
    }
    return String(usage);
  }

  function parseFiniteNonNeg(val) {
    if (val === null || val === undefined || typeof val === 'boolean' || Array.isArray(val)) {
      return null;
    }
    if (typeof val === 'string' && val.trim() === '') {
      return null;
    }
    var num = typeof val === 'number' ? val : Number(val);
    if (!isFinite(num) || num < 0) {
      return null;
    }
    return num;
  }

  function formatCostEstimate(cost) {
    if (cost === null || cost === undefined || cost === '' || String(cost).toLowerCase() === 'unknown') {
      return 'unknown';
    }
    if (typeof cost === 'number' && isFinite(cost)) {
      return cost >= 0 ? '$' + cost.toFixed(4) : 'unknown';
    }
    if (typeof cost === 'string') {
      return cost;
    }
    if (typeof cost === 'object') {
      if (cost.known === false ||
          String(cost.cost_source || '').toLowerCase() === 'unknown' ||
          String(cost.usage_source || '').toLowerCase() === 'unknown' ||
          String(cost.status || '').toLowerCase() === 'unknown') {
        return 'unknown';
      }
      var raw = cost.cost_usd;
      if (raw === undefined) { raw = cost.amount; }
      if (raw === undefined) { raw = cost.usd; }
      if (raw === undefined) { raw = cost.value; }
      if (raw === null || raw === undefined || raw === '' || String(raw).toLowerCase() === 'unknown') {
        return 'unknown';
      }
      var num = parseFiniteNonNeg(raw);
      if (num === null) {
        return 'unknown';
      }
      var text = '$' + num.toFixed(4);
      if (hasText(cost.cost_source)) {
        text += ' (' + String(cost.cost_source) + ')';
      }
      return text;
    }
    return 'unknown';
  }

  function formatDurationMs(val) {
    if (typeof val === 'number' && isFinite(val) && val >= 0) {
      return String(val) + ' ms';
    }
    return 'unknown';
  }

  function syncBucketUI() {
    var root = getEl('session-manager-panel');
    if (!root) {
      return;
    }
    var pills = root.querySelectorAll('.session-bucket-pill');
    for (var i = 0; i < pills.length; i += 1) {
      var pill = pills[i];
      var b = pill.getAttribute('data-session-bucket') || '';
      var active = b === state.activeBucket;
      pill.classList.toggle('is-active', active);
      pill.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
    var toggle = getEl('session-show-archived');
    if (toggle) {
      toggle.checked = Boolean(state.showArchived);
    }
  }

  function syncSubtabUI() {
    var root = getEl('session-manager-panel');
    if (!root) {
      return;
    }
    var tabs = root.querySelectorAll('.session-subtab');
    for (var i = 0; i < tabs.length; i += 1) {
      var tab = tabs[i];
      var key = tab.getAttribute('data-session-subtab') || '';
      var active = key === state.activeSubtab;
      tab.classList.toggle('is-active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    }
    var map = {
      models: getEl('session-sub-models'),
      stage: getEl('session-sub-stage'),
      messages: getEl('session-sub-messages')
    };
    for (var name in map) {
      if (Object.prototype.hasOwnProperty.call(map, name) && map[name]) {
        var isCurrent = name === state.activeSubtab;
        map[name].hidden = !isCurrent;
        map[name].classList.toggle('is-active', isCurrent);
      }
    }
  }

  function resetRotationOwnerPanel(message) {
    var panel = getEl('session-owner-rotation-actions');
    if (panel) {
      panel.hidden = true;
      [
        'session-continue-expected-head', 'session-continue-idempotency-key',
        'session-rotate-anchor-id', 'session-rotate-checkpoint-id',
        'session-rotate-expected-head', 'session-rotate-rotation-id',
        'session-rotate-permission-set', 'session-recover-rotation-id',
        'session-recover-expected-old'
      ].forEach(function (id) {
        var input = typeof panel.querySelector === 'function' ? panel.querySelector('#' + id) : getEl(id);
        if (input) input.value = '';
      });
    }
    state.rotationKeySession = '';
    var decision = getEl('session-rotation-decision-status');
    if (decision) {
      decision.innerHTML = 'rotation_decision: unknown';
    }
    var status = getEl('session-rotation-action-status');
    if (status) {
      status.textContent = hasText(message) ? String(message) : '等待 owner 选择会话';
    }
  }

  function resetSubtabs(message) {
    var msg = hasText(message) ? String(message) : '请选择左侧会话以查看详情。';
    resetRotationOwnerPanel(msg);
    var modelsEl = getEl('session-sub-models');
    var stageEl = getEl('session-sub-stage');
    var messagesEl = getEl('session-sub-messages');
    if (modelsEl) {
      modelsEl.innerHTML = '<div class="session-empty">' + esc(msg) + '</div>';
    }
    if (stageEl) {
      stageEl.innerHTML =
        '<div class="session-checkpoint-card">' +
        '<div class="session-section-title">SemanticCheckpoint</div>' +
        '<span class="session-badge badge-not-produced">not_produced_yet</span>' +
        '<p class="session-note">语义检查点尚未由 Slice C 生产者生成（not_produced_yet），绝不伪造完成状态。</p>' +
        '</div>';
    }
    if (messagesEl) {
      messagesEl.innerHTML =
        '<div class="session-readonly-banner">只读快照 · 不改写投递状态</div>' +
        '<div class="session-empty">' + esc(msg) + '</div>';
    }
  }

  function renderSessionList() {
    var listEl = getEl('session-list-items');
    var statusEl = getEl('session-list-status');
    if (!listEl) {
      return;
    }
    var visible = [];
    var hiddenArchived = 0;
    for (var i = 0; i < state.sessions.length; i += 1) {
      var s = state.sessions[i];
      if (!s || typeof s !== 'object') {
        continue;
      }
      var lc = normalizeLifecycle(s.lifecycle || s.lifecycle_bucket || s.state || s.status);
      var archived = isArchivedItem(s);
      if (state.activeBucket !== 'all' && lc !== state.activeBucket) {
        continue;
      }
      if (state.activeBucket === 'all' && !state.showArchived && archived) {
        hiddenArchived += 1;
        continue;
      }
      visible.push(s);
    }
    if (statusEl) {
      var parts = ['共 ' + visible.length + ' 个会话'];
      if (hiddenArchived > 0) {
        parts.push('已折叠 ' + hiddenArchived + ' 个归档/gc_candidate');
      }
      statusEl.textContent = parts.join(' · ');
    }
    if (visible.length === 0) {
      listEl.innerHTML = '<div class="session-empty">当前筛选条件下暂无会话。</div>';
      return;
    }
    var html = [];
    for (var j = 0; j < visible.length; j += 1) {
      var item = visible[j];
      var sid = textOrUnknown(item.session_id || item.id);
      var title = textOrUnknown(item.title || item.name || sid);
      var badge = normalizeLifecycle(item.lifecycle || item.lifecycle_bucket || item.state || item.status);
      var ts = textOrUnknown(item.updated_at || item.last_activity_at || item.latest_timestamp || item.registered_at || item.created_at);
      var countText = formatCount(item);
      var selectedClass = sid === state.selectedSessionId ? ' is-selected' : '';
      html.push(
        '<button type="button" class="session-row' + selectedClass + '" data-session-id="' + esc(sid) + '">' +
        '<span class="session-row-title">' + esc(title) + '</span>' +
        '<span class="session-lifecycle-badge badge-' + esc(badge) + '">' + esc(badge) + '</span>' +
        '<span class="session-row-ts">' + esc(ts) + '</span>' +
        '<span class="session-row-count">' + esc(countText) + '</span>' +
        '</button>'
      );
    }
    listEl.innerHTML = html.join('');
  }

  function renderModelsSubtab(detail) {
    var el = getEl('session-sub-models');
    if (!el) {
      return;
    }
    var tracing = detail && detail.tracing && typeof detail.tracing === 'object' ? detail.tracing : {};
    var rows = [];
    if (detail && Array.isArray(detail.invocations)) {
      rows = detail.invocations;
    } else if (detail && Array.isArray(detail.model_invocations)) {
      rows = detail.model_invocations;
    } else if (Array.isArray(tracing.invocations)) {
      rows = tracing.invocations;
    } else if (detail && Array.isArray(detail.tasks)) {
      rows = detail.tasks;
    } else if (detail && Array.isArray(detail.linked_turns)) {
      rows = detail.linked_turns;
    } else if (detail && Array.isArray(detail.turns)) {
      rows = detail.turns;
    }
    if (rows.length === 0) {
      el.innerHTML = '<div class="session-empty">暂无模型调用记录（token_usage / cost_estimate: unknown）。</div>';
      return;
    }
    var html = [
      '<div class="session-table-wrap"><table class="session-table"><thead><tr>' +
      '<th>任务</th><th>configured_model</th><th>selected_model</th>' +
      '<th>observed_model_id</th><th>duration_ms</th><th>status</th>' +
      '<th>token_usage</th><th>cost_estimate</th>' +
      '</tr></thead><tbody>'
    ];
    for (var i = 0; i < rows.length; i += 1) {
      var r = rows[i] && typeof rows[i] === 'object' ? rows[i] : {};
      var taskLabel = textOrUnknown(r.task_id || r.task || r.step_name || ('task-' + (i + 1)));
      html.push(
        '<tr>' +
        '<td>' + esc(taskLabel) + '</td>' +
        '<td><code>' + esc(textOrUnknown(r.configured_model)) + '</code></td>' +
        '<td><code>' + esc(textOrUnknown(r.selected_model)) + '</code></td>' +
        '<td><code>' + esc(textOrUnknown(r.observed_model_id)) + '</code></td>' +
        '<td>' + esc(formatDurationMs(r.duration_ms)) + '</td>' +
        '<td><span class="session-badge">' + esc(textOrUnknown(r.status)) + '</span></td>' +
        '<td>' + esc(formatTokenUsage(r.token_usage)) + '</td>' +
        '<td>' + esc(formatCostEstimate(r.cost_estimate)) + '</td>' +
        '</tr>'
      );
    }
    html.push('</tbody></table></div>');
    el.innerHTML = html.join('');
  }

  function formatCountOrUnknown(val) {
    return typeof val === 'number' && isFinite(val) ? String(val) : 'unknown';
  }

  function renderEscapedList(items) {
    if (!Array.isArray(items) || items.length === 0) {
      return '<span class="session-note">无</span>';
    }
    var rows = [];
    for (var i = 0; i < items.length; i += 1) {
      var item = items[i];
      var text = item !== null && typeof item === 'object' ? JSON.stringify(item) : String(item);
      rows.push('<li>' + esc(text) + '</li>');
    }
    return '<ul class="session-stage-list">' + rows.join('') + '</ul>';
  }

  function renderCheckpointViewer(cp) {
    return (
      '<span class="session-badge badge-active" data-checkpoint-status="ready">ready</span> ' +
      '<span class="session-badge" data-checkpoint-redacted="content_redacted">content_redacted</span>' +
      '<dl class="session-kv">' +
      '<dt>checkpoint_id</dt><dd>' + esc(textOrUnknown(cp.checkpoint_id || cp.id)) + '</dd>' +
      '<dt>satisfied_count</dt><dd>' + esc(formatCountOrUnknown(cp.satisfied_count)) + '</dd>' +
      '<dt>open_gap_count</dt><dd>' + esc(formatCountOrUnknown(cp.open_gap_count)) + '</dd>' +
      '<dt>open_finding_count</dt><dd>' + esc(formatCountOrUnknown(cp.open_finding_count)) + '</dd>' +
      '</dl>'
    );
  }

  function renderCheckpointOwner(cp) {
    var verifiedAt = cp.verified_at || cp.updated_at || cp.created_at;
    var summary = cp.summary_text !== undefined && cp.summary_text !== null ? cp.summary_text : cp.summary;
    return (
      '<span class="session-badge badge-active" data-checkpoint-status="ready">ready</span>' +
      '<dl class="session-kv">' +
      '<dt>checkpoint_id</dt><dd>' + esc(textOrUnknown(cp.checkpoint_id || cp.id)) + '</dd>' +
      '<dt>anchor_id</dt><dd>' + esc(textOrUnknown(cp.anchor_id)) + '</dd>' +
      '<dt>workspace_head</dt><dd>' + esc(textOrUnknown(cp.workspace_head)) + '</dd>' +
      '<dt>verified_at</dt><dd>' + esc(textOrUnknown(verifiedAt)) + '</dd>' +
      '<dt>summary</dt><dd>' + esc(textOrUnknown(summary)) + '</dd>' +
      '<dt>next_recommended_action</dt><dd>' + esc(textOrUnknown(cp.next_recommended_action)) + '</dd>' +
      '</dl>' +
      '<div class="session-section-title">satisfied_criteria</div>' + renderEscapedList(cp.satisfied_criteria) +
      '<div class="session-section-title">open_gaps</div>' + renderEscapedList(cp.open_gaps) +
      '<div class="session-section-title">open_findings</div>' + renderEscapedList(cp.open_findings)
    );
  }

  function renderRotationLineageCard(lineage) {
    var html =
      '<div class="session-rotation-card" data-section="rotation-lineage">' +
      '<div class="session-section-title">Rotation Lineage</div>';
    if (!lineage || typeof lineage !== 'object') {
      return html + '<div class="session-note">无会话轮换记录</div></div>';
    }
    if (lineage.redacted === true) {
      var hasRot = lineage.has_rotation === true ? 'true' : (lineage.has_rotation === false ? 'false' : 'unknown');
      return html +
        '<dl class="session-kv"><dt>has_rotation</dt><dd>' + esc(hasRot) + '</dd></dl>' +
        '<span class="session-badge" data-rotation-redacted="redacted">redacted</span></div>';
    }
    var hasAny = hasText(lineage.supersedes_session_id) || hasText(lineage.superseded_by) ||
      hasText(lineage.rotation_id) || hasText(lineage.compensation_reason);
    if (!hasAny) {
      return html + '<div class="session-note">无会话轮换记录</div></div>';
    }
    return html +
      '<dl class="session-kv">' +
      '<dt>supersedes_session_id</dt><dd>' + esc(textOrUnknown(lineage.supersedes_session_id)) + '</dd>' +
      '<dt>superseded_by</dt><dd>' + esc(textOrUnknown(lineage.superseded_by)) + '</dd>' +
      '<dt>rotation_id</dt><dd>' + esc(textOrUnknown(lineage.rotation_id)) + '</dd>' +
      '<dt>compensation_reason</dt><dd>' + esc(textOrUnknown(lineage.compensation_reason)) + '</dd>' +
      '</dl></div>';
  }

  function renderStageSubtab(detail) {
    var el = getEl('session-sub-stage');
    if (!el) {
      return;
    }
    var stageLabel = textOrUnknown(detail && (detail.stage || detail.current_stage || detail.stage_label));
    var stages = detail && Array.isArray(detail.stages) ? detail.stages : [];
    var stageRows = [];
    if (stages.length > 0) {
      for (var i = 0; i < stages.length; i += 1) {
        var st = stages[i] && typeof stages[i] === 'object' ? stages[i] : { name: stages[i] };
        stageRows.push(
          '<li class="session-stage-item">' +
          '<span class="session-stage-name">' + esc(textOrUnknown(st.name || st.stage || st.id)) + '</span>' +
          '<span class="session-badge">' + esc(textOrUnknown(st.status || 'unknown')) + '</span>' +
          '</li>'
        );
      }
    } else {
      stageRows.push('<li class="session-stage-item">当前阶段：' + esc(stageLabel) + '</li>');
    }
    var cp = detail && (detail.semantic_checkpoint || detail.semanticCheckpoint);
    var cpStatus = cp && typeof cp === 'object' && hasText(cp.status) ? String(cp.status) : 'not_produced_yet';
    var cpHtml =
      '<div class="session-checkpoint-card" data-section="semantic-checkpoint">' +
      '<div class="session-section-title">SemanticCheckpoint</div>';
    if (cpStatus === 'store_corrupt') {
      cpHtml +=
        '<span class="session-badge badge-corrupt" data-checkpoint-status="store_corrupt">store_corrupt</span>' +
        '<p class="session-note">语义检查点存储损坏（store_corrupt），已 fail-closed，绝不伪造完成状态。</p>';
    } else if (cpStatus === 'ready' && cp && typeof cp === 'object') {
      cpHtml += cp.redacted === true ? renderCheckpointViewer(cp) : renderCheckpointOwner(cp);
    } else {
      var safeLabel = cpStatus === 'unknown' || !hasText(cpStatus) ? 'not_produced_yet' : cpStatus;
      cpHtml +=
        '<span class="session-badge badge-not-produced">' + esc(safeLabel) + '</span>' +
        '<p class="session-note">Slice C 语义检查点尚未生成（not_produced_yet），绝不伪造完成状态。</p>';
    }
    cpHtml += '</div>';
    var lineage = detail && (detail.rotation_lineage || detail.rotationLineage);
    el.innerHTML =
      '<div class="session-section-title">阶段进度</div>' +
      '<ul class="session-stage-list">' + stageRows.join('') + '</ul>' + cpHtml +
      renderRotationLineageCard(lineage);
  }

  function renderMessagesSubtab(detail) {
    var el = getEl('session-sub-messages');
    if (!el) {
      return;
    }
    var role = detail && hasText(detail.caller_role) ? String(detail.caller_role).trim().toLowerCase() : '';
    var isRedacted = Boolean(
      detail && (
        detail.content_redacted === true ||
        detail.redacted === true ||
        detail.content_allowed === false ||
        detail.unauthorized_content === true ||
        role === 'viewer'
      )
    );
    var html = ['<div class="session-readonly-banner">只读快照 · 不改写投递状态</div>'];
    if (isRedacted) {
      html.push(
        '<div class="session-redacted-banner" role="status">' +
        '<strong>content_redacted</strong>：当前调用方（' + esc(role || 'unauthorized') + '）无权查看消息正文，已严格脱敏。' +
        '</div>'
      );
    }
    var lc = normalizeLifecycle(detail && (detail.lifecycle || detail.lifecycle_bucket || detail.state || detail.status));
    html.push(
      '<div class="session-section-title">生命周期与授权</div>' +
      '<dl class="session-kv">' +
      '<dt>lifecycle</dt><dd><span class="session-lifecycle-badge badge-' + esc(lc) + '">' + esc(lc) + '</span></dd>' +
      '<dt>updated_at</dt><dd>' + esc(textOrUnknown(detail && (detail.updated_at || detail.last_activity_at))) + '</dd>' +
      '<dt>gc_reason</dt><dd>' + esc(textOrUnknown(detail && detail.gc_reason)) + '</dd>' +
      '</dl>'
    );
    var grants = detail && (Array.isArray(detail.grants) ? detail.grants : (Array.isArray(detail.session_grants) ? detail.session_grants : []));
    html.push('<div class="session-section-title">Session Grants</div>');
    if (grants.length === 0) {
      html.push('<div class="session-empty">暂无授权记录。</div>');
    } else {
      html.push('<ul class="session-grant-list">');
      for (var g = 0; g < grants.length; g += 1) {
        var gr = grants[g] && typeof grants[g] === 'object' ? grants[g] : { scope: grants[g] };
        html.push(
          '<li><code>' + esc(textOrUnknown(gr.scope || gr.capability || gr.permission)) + '</code> · ' +
          esc(textOrUnknown(gr.status || gr.grantee || 'unknown')) + '</li>'
        );
      }
      html.push('</ul>');
    }
    var messages = detail && Array.isArray(detail.messages) ? detail.messages : [];
    html.push('<div class="session-section-title">消息快照</div>');
    if (messages.length === 0) {
      html.push('<div class="session-empty">暂无消息快照。</div>');
    } else {
      for (var m = 0; m < messages.length; m += 1) {
        var msg = messages[m] && typeof messages[m] === 'object' ? messages[m] : {};
        var msgRedacted = isRedacted || msg.content_redacted === true || msg.redacted === true;
        var bodyText = msgRedacted ? 'content_redacted' : textOrUnknown(msg.content || msg.body || msg.text);
        html.push(
          '<div class="session-msg-card' + (msgRedacted ? ' is-redacted' : '') + '">' +
          '<div class="session-msg-meta">' +
          '<span>' + esc(textOrUnknown(msg.sender || msg.from_session_id || msg.role)) + '</span>' +
          '<span>' + esc(textOrUnknown(msg.delivery_status || msg.status || 'unknown')) + '</span>' +
          '<span>' + esc(textOrUnknown(msg.timestamp || msg.created_at)) + '</span>' +
          '</div>' +
          '<div class="session-msg-body">' + esc(bodyText) + '</div>' +
          '</div>'
        );
      }
    }
    el.innerHTML = html.join('');
  }

  function isOwnerDetail(detail) {
    if (!detail || typeof detail !== 'object') {
      return false;
    }
    if (detail.is_owner === true) {
      return true;
    }
    if (hasText(detail.caller_role)) {
      return String(detail.caller_role).trim().toLowerCase() === 'owner';
    }
    return detail.content_redacted !== true && detail.authorized_for_content !== false;
  }

  function readFieldValue(id) {
    var el = getEl(id);
    return el && hasText(el.value) ? String(el.value).trim() : '';
  }

  function setFieldValue(id, value) {
    var el = getEl(id);
    if (el) {
      el.value = value === null || value === undefined ? '' : String(value);
    }
  }

  function randomIdempotencyKey() {
    try {
      if (typeof crypto !== 'undefined' && crypto && typeof crypto.randomUUID === 'function') {
        return 'ui-continue-' + crypto.randomUUID();
      }
    } catch (_err) {
      /* fall through to deterministic fallback */
    }
    return 'ui-continue-' + String(Date.now()) + '-' + String(Math.floor(Math.random() * 100000000));
  }

  function renderRotationDecisionCard(detail) {
    var decision = detail && detail.rotation_decision && typeof detail.rotation_decision === 'object'
      ? detail.rotation_decision : null;
    var lineage = detail && (detail.rotation_lineage || detail.rotationLineage);
    var cp = detail && (detail.semantic_checkpoint || detail.semanticCheckpoint);
    var status = decision && hasText(decision.status)
      ? String(decision.status)
      : textOrUnknown(detail && (detail.lifecycle_bucket || detail.lifecycle || detail.status));
    var checkpointStatus = decision && hasText(decision.checkpoint_status)
      ? String(decision.checkpoint_status) : textOrUnknown(cp && cp.status);
    var rotationPresent = decision && decision.rotation_present !== undefined
      ? String(decision.rotation_present) : textOrUnknown(lineage && (hasText(lineage.rotation_id) || hasText(lineage.superseded_by)));
    var reasons = decision && Array.isArray(decision.reasons) ? decision.reasons : [];
    var reasonText = reasons.length > 0 ? reasons.map(function (item) { return String(item); }).join(', ') : 'none';
    return (
      '<div class="session-section-title">轮换决策状态 Rotation Decision</div>' +
      '<dl class="session-kv" data-section="rotation-decision">' +
      '<dt>status</dt><dd>' + esc(status) + '</dd>' +
      '<dt>rotation_present</dt><dd>' + esc(rotationPresent) + '</dd>' +
      '<dt>checkpoint_status</dt><dd>' + esc(checkpointStatus) + '</dd>' +
      '<dt>reasons</dt><dd>' + esc(reasonText) + '</dd>' +
      '</dl>'
    );
  }

  function populateRotationInputs(detail) {
    var sid = detail && hasText(detail.session_id) ? String(detail.session_id) : state.selectedSessionId;
    var cp = detail && (detail.semantic_checkpoint || detail.semanticCheckpoint);
    cp = cp && typeof cp === 'object' ? cp : {};
    var lineage = detail && (detail.rotation_lineage || detail.rotationLineage);
    lineage = lineage && typeof lineage === 'object' ? lineage : {};
    var session = detail && detail.session && typeof detail.session === 'object' ? detail.session : {};
    setFieldValue('session-continue-expected-head', cp.workspace_head || '');
    if (state.rotationKeySession !== sid || !hasText(readFieldValue('session-continue-idempotency-key'))) {
      state.rotationKeySession = sid;
      setFieldValue('session-continue-idempotency-key', randomIdempotencyKey());
    }
    setFieldValue('session-rotate-anchor-id', cp.anchor_id || '');
    setFieldValue('session-rotate-checkpoint-id', cp.checkpoint_id || '');
    setFieldValue('session-rotate-expected-head', cp.workspace_head || '');
    setFieldValue('session-rotate-rotation-id', '');
    setFieldValue('session-rotate-permission-set', session.permission_set || '');
    setFieldValue('session-recover-rotation-id', lineage.rotation_id || '');
    setFieldValue('session-recover-expected-old', sid || '');
  }

  function renderRotationOwnerPanel(detail) {
    var panel = getEl('session-owner-rotation-actions');
    if (!panel) {
      return;
    }
    if (!isOwnerDetail(detail)) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    var decision = getEl('session-rotation-decision-status');
    if (decision) {
      decision.innerHTML = renderRotationDecisionCard(detail);
    }
    populateRotationInputs(detail);
    var status = getEl('session-rotation-action-status');
    if (status) {
      status.textContent = 'owner 可执行续传、手动轮换与中止恢复';
    }
  }

  function summarizeActionResponse(status, ok, payload) {
    if (!ok) {
      var code = payload && (payload.error || payload.code) ? String(payload.error || payload.code) : 'request_failed';
      return 'HTTP ' + status + ' · ' + code;
    }
    var parts = ['HTTP ' + status, 'deduplicated: ' + (payload && payload.deduplicated === true ? 'true' : 'false')];
    if (payload && hasText(payload.rotation_id)) { parts.push('rotation_id: ' + String(payload.rotation_id)); }
    if (payload && hasText(payload.stage)) { parts.push('stage: ' + String(payload.stage)); }
    if (payload && hasText(payload.intent_id)) { parts.push('intent_id: ' + String(payload.intent_id)); }
    if (payload && hasText(payload.old_session_status)) { parts.push('old_session_status: ' + String(payload.old_session_status)); }
    return parts.join(' · ');
  }

  function setRotationActionStatus(message) {
    var statusEl = getEl('session-rotation-action-status');
    if (statusEl) {
      statusEl.textContent = String(message);
    }
  }

  function postSessionWrite(path, body) {
    var reqAuthEpoch = state.authEpoch;
    var reqDetailSeq = state.detailSeq;
    var reqProject = state.projectId;
    var reqSession = state.selectedSessionId;
    var headers = buildAuthHeaders();
    headers['Content-Type'] = 'application/json';
    var url = path + '?project=' + encodeURIComponent(reqProject || '');
    return fetch(url, {
      method: 'POST', headers: headers, credentials: 'same-origin', body: JSON.stringify(body)
    }).then(function (resp) {
      if (reqAuthEpoch !== state.authEpoch || reqDetailSeq !== state.detailSeq || reqProject !== state.projectId || reqSession !== state.selectedSessionId) return null;
      if (!resp.ok && (resp.status === 401 || resp.status === 403)) {
        clearSessionAuthState();
        setRotationActionStatus('无权操作或登录态已失效，已清空旧会话状态（HTTP ' + resp.status + '）');
        return { ok: false, status: resp.status, payload: {} };
      }
      return resp.text().then(function (text) {
        if (reqAuthEpoch !== state.authEpoch || reqDetailSeq !== state.detailSeq || reqProject !== state.projectId || reqSession !== state.selectedSessionId) return null;
        var payload = {};
        try {
          payload = text ? JSON.parse(text) : {};
        } catch (_err) {
          payload = { raw: text };
        }
        var ok = Boolean(resp.ok && !(payload && payload.ok === false));
        setRotationActionStatus(summarizeActionResponse(resp.status, ok, payload));
        return { ok: ok, status: resp.status, payload: payload };
      });
    }).catch(function (err) {
      if (reqAuthEpoch !== state.authEpoch || reqDetailSeq !== state.detailSeq || reqProject !== state.projectId || reqSession !== state.selectedSessionId) return null;
      setRotationActionStatus('请求失败：' + (err && err.message ? err.message : 'unknown'));
      return { ok: false, status: 0, payload: { error: 'request_failed' } };
    });
  }

  function runContinueAction() {
    var sid = state.selectedSessionId || '';
    if (!sid) {
      setRotationActionStatus('请先选择会话');
      return Promise.resolve(null);
    }
    if (!hasText(readFieldValue('session-continue-idempotency-key'))) {
      setFieldValue('session-continue-idempotency-key', randomIdempotencyKey());
    }
    var body = {
      project_id: state.projectId, session_id: sid,
      idempotency_key: readFieldValue('session-continue-idempotency-key'),
      expected_head: readFieldValue('session-continue-expected-head')
    };
    setRotationActionStatus('提交续传请求中…');
    return postSessionWrite('/api/v1/sessions/continue', body);
  }

  function runRotateAction() {
    var sid = state.selectedSessionId || '';
    if (!sid) {
      setRotationActionStatus('请先选择会话');
      return Promise.resolve(null);
    }
    var body = {
      project_id: state.projectId, session_id: sid,
      anchor_id: readFieldValue('session-rotate-anchor-id'),
      checkpoint_id: readFieldValue('session-rotate-checkpoint-id'),
      expected_head: readFieldValue('session-rotate-expected-head')
    };
    var rotationId = readFieldValue('session-rotate-rotation-id');
    if (rotationId) { body.rotation_id = rotationId; }
    var permission = readFieldValue('session-rotate-permission-set');
    if (permission) { body.new_permission_set = permission; }
    setRotationActionStatus('提交手动轮换请求中…');
    return postSessionWrite('/api/v1/sessions/rotate', body);
  }

  function runRecoverAction() {
    var body = { project_id: state.projectId, rotation_id: readFieldValue('session-recover-rotation-id') };
    if (hasText(state.selectedSessionId)) { body.session_id = state.selectedSessionId; }
    var expectedOld = readFieldValue('session-recover-expected-old');
    if (expectedOld) { body.expected_old_session_id = expectedOld; }
    setRotationActionStatus('提交中止恢复请求中…');
    return postSessionWrite('/api/v1/sessions/recover-rotation', body);
  }

  function renderSessionDetail(detail) {
    var headerEl = getEl('session-detail-header');
    if (headerEl) {
      var sid = textOrUnknown(detail && (detail.session_id || detail.id || state.selectedSessionId));
      var title = textOrUnknown(detail && (detail.title || detail.name || sid));
      var lc = normalizeLifecycle(detail && (detail.lifecycle || detail.lifecycle_bucket || detail.state || detail.status));
      headerEl.innerHTML =
        '<span class="session-detail-title">' + esc(title) + '</span>' +
        '<span class="session-detail-id">' + esc(sid) + '</span>' +
        '<span class="session-lifecycle-badge badge-' + esc(lc) + '">' + esc(lc) + '</span>';
    }
    renderModelsSubtab(detail);
    renderStageSubtab(detail);
    renderMessagesSubtab(detail);
    renderRotationOwnerPanel(detail);
    syncSubtabUI();
  }

  function clearSessionAuthState() {
    state.authEpoch += 1;
    state.listSeq += 1;
    abortController(state.listController);
    state.listController = null;
    state.sessions = [];
    state.lastGlobalViewer = null;
    state.selectedContentRedacted = null;
    clearDetailState('身份状态已变化，请重新加载会话。');
    var status = getEl('session-list-status');
    var list = getEl('session-list-items');
    if (status) status.textContent = '身份状态已变化';
    if (list) list.innerHTML = '<div class="session-empty">身份状态已变化，请重新加载会话。</div>';
  }

  function bindControls() {
    var root = getEl('session-manager-panel');
    if (!root || root.getAttribute('data-coop-session-bound') === '1') {
      return;
    }
    root.setAttribute('data-coop-session-bound', '1');
    function handleAuthStateChange(evt) {
      if (evt && evt.type === 'storage' && evt.key &&
          !/auth|token|session|role|pair|cookie/i.test(String(evt.key))) return;
      var headers = buildAuthHeaders();
      var logout = Boolean(evt && (evt.type === 'coop:logout' ||
        (evt.type === 'coop:devices-changed' && !headers['X-Synodx-Session-Token'] && !headers.Authorization)));
      clearSessionAuthState();
      if (!logout && state.projectId) reload(state.projectId);
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener('coop:logout', handleAuthStateChange);
      window.addEventListener('coop:auth-changed', handleAuthStateChange);
      window.addEventListener('coop:paired', handleAuthStateChange);
      window.addEventListener('coop:devices-changed', handleAuthStateChange);
      window.addEventListener('storage', handleAuthStateChange);
      var cleanupDevicesListener = function () {
        if (typeof window.removeEventListener === 'function') {
          window.removeEventListener('coop:devices-changed', handleAuthStateChange);
        }
      };
      if (window.__coopCore && typeof window.__coopCore.registerCleanup === 'function') {
        window.__coopCore.registerCleanup(cleanupDevicesListener);
      } else window.addEventListener('pagehide', cleanupDevicesListener);
    }
    root.addEventListener('click', function (ev) {
      var target = ev.target && ev.target.closest ? ev.target.closest('button') : null;
      if (!target || !root.contains(target)) {
        return;
      }
      if (target.id === 'session-refresh-btn') {
        reload(state.projectId || resolveDefaultProjectId());
        return;
      }
      var bucket = target.getAttribute('data-session-bucket');
      if (bucket && VALID_BUCKETS[bucket]) {
        state.activeBucket = bucket;
        syncBucketUI();
        renderSessionList();
        return;
      }
      var subtab = target.getAttribute('data-session-subtab');
      if (subtab && VALID_SUBTABS[subtab]) {
        state.activeSubtab = subtab;
        syncSubtabUI();
        return;
      }
      var action = target.getAttribute('data-session-action');
      if (action === 'continue') {
        runContinueAction();
        return;
      }
      if (action === 'rotate') {
        runRotateAction();
        return;
      }
      if (action === 'recover') {
        runRecoverAction();
        return;
      }
      var sid = target.getAttribute('data-session-id');
      if (sid) {
        selectSession(sid);
      }
    });
    var archivedToggle = getEl('session-show-archived');
    if (archivedToggle) {
      archivedToggle.addEventListener('change', function () {
        state.showArchived = Boolean(archivedToggle.checked);
        renderSessionList();
      });
    }
    if (!state.projectId) {
      var defaultPid = resolveDefaultProjectId();
      if (defaultPid && typeof fetch === 'function') {
        reload(defaultPid);
      }
    }
  }

  function clearDetailState(message) {
    state.detailSeq += 1;
    abortController(state.detailController);
    state.detailController = null;
    state.selectedSessionId = '';
    state.selectedContentRedacted = null;
    state.activeSubtab = 'models';
    syncSubtabUI();
    var headerEl = getEl('session-detail-header');
    if (headerEl) {
      headerEl.textContent = '未选择会话';
    }
    resetSubtabs(message);
  }

  function reload(projectId) {
    bindControls();
    var reqAuthEpoch = state.authEpoch;
    var nextProject = projectId === undefined || projectId === null
      ? (state.projectId || resolveDefaultProjectId())
      : String(projectId).trim();
    var projectChanged = nextProject !== state.projectId;
    state.projectId = nextProject;
    state.listSeq += 1;
    var reqSeq = state.listSeq;
    abortController(state.listController);
    state.listController = makeAbortController();

    if (projectChanged) {
      state.sessions = [];
      state.lastGlobalViewer = null;
      state.selectedContentRedacted = null;
      clearDetailState('项目已切换，请重新选择会话。');
    }

    var statusEl = getEl('session-list-status');
    var listEl = getEl('session-list-items');
    if (!nextProject) {
      state.sessions = [];
      if (statusEl) {
        statusEl.textContent = '未指定项目';
      }
      if (listEl) {
        listEl.innerHTML = '<div class="session-empty">请先选择项目。</div>';
      }
      return Promise.resolve(null);
    }

    if (statusEl) {
      statusEl.textContent = '加载会话中…';
    }
    var url = '/api/v1/sessions?project=' + encodeURIComponent(nextProject);
    var opts = { method: 'GET', headers: buildAuthHeaders() };
    if (state.listController) {
      opts.signal = state.listController.signal;
    }

    return fetch(url, opts)
      .then(function (resp) {
        if (reqAuthEpoch !== state.authEpoch || reqSeq !== state.listSeq || state.projectId !== nextProject) {
          return null;
        }
        if (resp.status === 404) {
          state.sessions = [];
          state.lastGlobalViewer = null;
          state.selectedContentRedacted = null;
          clearDetailState('资源不存在或无权访问 (404)。');
          if (statusEl) {
            statusEl.textContent = '项目或会话资源不可用 (404)';
          }
          if (listEl) {
            listEl.innerHTML = '<div class="session-empty">资源不存在或无权访问 (404)。</div>';
          }
          return null;
        }
        if (!resp.ok) {
          state.sessions = [];
          state.lastGlobalViewer = null;
          state.selectedContentRedacted = null;
          if (listEl) listEl.innerHTML = '<div class="session-empty">资源不可用或无权访问 (HTTP ' + resp.status + ')。</div>';
          clearDetailState('资源不可用或无权访问 (HTTP ' + resp.status + ')。');
          throw new Error('HTTP ' + resp.status);
        }
        return resp.json();
      })
      .then(function (payload) {
        if (payload === null || reqAuthEpoch !== state.authEpoch || reqSeq !== state.listSeq || state.projectId !== nextProject) {
          return null;
        }
        var nextGlobalViewer = Boolean(payload && (payload.viewer === true || payload.redacted === true));
        var nextSessions = extractSessions(payload);
        var prevSid = state.selectedSessionId;
        var matched = prevSid ? nextSessions.find(function (item) { return String(item.id || item.session_id || '') === prevSid; }) : null;
        var nextSelectedRedacted = matched ? Boolean(matched.content_redacted === true || matched.redacted === true) : null;
        var clearSelected = Boolean(prevSid && (!matched || nextGlobalViewer ||
          (state.lastGlobalViewer !== null && nextGlobalViewer !== state.lastGlobalViewer) ||
          nextSelectedRedacted === true ||
          (state.selectedContentRedacted !== null && nextSelectedRedacted !== state.selectedContentRedacted)));
        state.sessions = nextSessions;
        if (clearSelected) clearDetailState('权限或列表已更新，已清空旧详情。');
        state.lastGlobalViewer = nextGlobalViewer;
        state.selectedContentRedacted = nextSelectedRedacted;
        syncBucketUI();
        renderSessionList();
        if (clearSelected && matched) selectSession(prevSid);
        return payload;
      })
      .catch(function (err) {
        if (isAbortError(err) || reqAuthEpoch !== state.authEpoch || reqSeq !== state.listSeq || state.projectId !== nextProject) {
          return null;
        }
        state.sessions = [];
        state.lastGlobalViewer = null;
        state.selectedContentRedacted = null;
        clearDetailState('会话列表加载失败。');
        if (statusEl) {
          statusEl.textContent = '加载失败';
        }
        if (listEl) {
          listEl.innerHTML = '<div class="session-empty">会话列表加载失败：' + esc(err && err.message ? err.message : 'unknown') + '</div>';
        }
        return null;
      });
  }

  function selectSession(sessionId) {
    bindControls();
    var reqAuthEpoch = state.authEpoch;
    var sid = sessionId === undefined || sessionId === null ? '' : String(sessionId).trim();
    var reqProject = state.projectId;
    state.detailSeq += 1;
    var reqSeq = state.detailSeq;
    abortController(state.detailController);
    state.detailController = makeAbortController();
    state.selectedSessionId = sid;
    var selectedEntry = state.sessions.find(function (item) {
      return String(item.id || item.session_id || '') === sid;
    });
    state.selectedContentRedacted = selectedEntry
      ? Boolean(selectedEntry.content_redacted === true || selectedEntry.redacted === true) : null;
    renderSessionList();

    if (!sid || !reqProject) {
      resetSubtabs('请选择左侧会话以查看详情。');
      return Promise.resolve(null);
    }

    resetSubtabs('加载会话详情中…');
    var url = '/api/v1/sessions/' + encodeURIComponent(sid) + '?project=' + encodeURIComponent(reqProject);
    var opts = { method: 'GET', headers: buildAuthHeaders() };
    if (state.detailController) {
      opts.signal = state.detailController.signal;
    }

    return fetch(url, opts)
      .then(function (resp) {
        if (reqAuthEpoch !== state.authEpoch || reqSeq !== state.detailSeq || state.projectId !== reqProject || state.selectedSessionId !== sid) {
          return null;
        }
        if (resp.status === 404) {
          state.selectedContentRedacted = null;
          clearDetailState('会话不存在或无权访问 (404)。');
          return null;
        }
        if (!resp.ok) {
          state.selectedContentRedacted = null;
          clearDetailState('会话详情不可用或无权访问 (HTTP ' + resp.status + ')。');
          throw new Error('HTTP ' + resp.status);
        }
        return resp.json();
      })
      .then(function (detail) {
        if (detail === null || reqAuthEpoch !== state.authEpoch || reqSeq !== state.detailSeq || state.projectId !== reqProject || state.selectedSessionId !== sid) {
          return null;
        }
        renderSessionDetail(detail);
        return detail;
      })
      .catch(function (err) {
        if (isAbortError(err) || reqAuthEpoch !== state.authEpoch || reqSeq !== state.detailSeq || state.projectId !== reqProject || state.selectedSessionId !== sid) {
          return null;
        }
        clearDetailState('详情加载失败：' + (err && err.message ? err.message : 'unknown'));
        return null;
      });
  }

  if (typeof window !== 'undefined') {
    window.__coopSessionUI = {
      reload: reload,
      selectSession: selectSession,
      continueSession: runContinueAction,
      rotateSession: runRotateAction,
      recoverRotation: runRecoverAction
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


def render_session_manager_pane_html() -> str:
    """Return the Layer 6 HTML markup for the Master-Detail session manager pane."""
    return _SESSION_MANAGER_HTML


def get_session_manager_client_js() -> str:
    """Return the self-contained client JS for window.__coopSessionUI."""
    return _SESSION_MANAGER_JS
