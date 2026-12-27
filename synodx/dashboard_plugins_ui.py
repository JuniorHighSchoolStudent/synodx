"""Layer 6 pure HTML/JS UI module for Plugins, Remote Import, Cost Placeholder, and GC Reclamation."""

_PLUGINS_STYLE = """
<style>
  .coop-b4a-stack { display: grid; gap: 14px; }
  .coop-b4a-card { border: 1px solid var(--border); border-radius: 10px; padding: 16px; background: var(--surface); color: var(--ink); }
  .coop-b4a-header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; }
  .coop-b4a-header h3 { margin: 0; font-size: 16px; }
  .coop-b4a-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }
  .coop-b4a-panel { border: 1px solid var(--border); border-radius: 8px; padding: 12px; background: var(--surface-subtle); }
  .coop-b4a-panel h4 { margin: 0 0 8px 0; font-size: 14px; }
  .coop-b4a-kv { display: grid; grid-template-columns: auto 1fr; gap: 4px 10px; font-size: 13px; margin: 6px 0; }
  .coop-b4a-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
  .coop-b4a-input { width: 100%; box-sizing: border-box; font-size: 12px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 6px; margin: 3px 0 8px 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; background: var(--surface); color: var(--ink); }
  .coop-b4a-pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid var(--border); background: var(--surface-subtle); color: var(--ink); }
  .coop-b4a-pill-enabled { background: var(--status-ok-bg); color: var(--status-ok); border-color: var(--status-ok); }
  .coop-b4a-pill-draining { background: var(--status-warn-bg); color: var(--status-warn); border-color: var(--status-warn); }
  .coop-b4a-pill-disabled { background: var(--surface-subtle); color: var(--muted); border-color: var(--border); }
  .coop-b4a-note { font-size: 12px; color: var(--muted); margin: 6px 0; line-height: 1.45; }
  .coop-b4a-notice { font-size: 12px; padding: 7px 10px; border-radius: 6px; background: var(--status-warn-bg); border: 1px solid var(--status-warn); color: var(--status-warn); margin: 6px 0; }
  .coop-b4a-list { margin: 6px 0 0 0; padding-left: 18px; font-size: 12px; }
  .coop-b4a-feedback { font-size: 12px; margin-top: 8px; min-height: 18px; padding: 6px 10px; border-radius: 6px; }
  .coop-b4a-feedback-ok { color: var(--status-ok); background: var(--status-ok-bg); }
  .coop-b4a-feedback-err { color: var(--status-err); background: var(--status-err-bg); }
  .coop-b4a-feedback-info { color: var(--ink); background: var(--surface-subtle); }
  .coop-b4a-code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; word-break: break-all; }
  .coop-b4a-pills-strip { display: flex; flex-wrap: wrap; gap: 4px; margin: 4px 0 8px 0; font-size: 11px; }
  .coop-b4a-pills-strip span { padding: 1px 6px; border-radius: 4px; border: 1px solid var(--border); background: var(--surface); }
  .coop-b4a-quota-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 4px 0; font-size: 12px; }
  .coop-b4a-quota-unknown { color: var(--muted); font-style: italic; }
  .coop-b4a-quota-error { background: var(--status-err-bg); color: var(--status-err); border-color: var(--status-err); }
  .coop-b4a-alert-danger { background: var(--status-err-bg); color: var(--status-err); border-color: var(--status-err); font-weight: 600; }
</style>
"""

_PLUGINS_CARD_HTML = """
<section id="plugins-management-card" class="coop-b4a-card" data-settings-group="3" aria-label="插件与业务规范">
  <div class="coop-b4a-header">
    <div>
      <h3>插件与业务规范</h3>
      <p class="coop-b4a-note">只读引用业务规范 · 绝不写入业务仓 hooks · 不替代跨家族审监</p>
    </div>
    <div class="coop-b4a-actions">
      <button type="button" id="btn-refresh-plugins">刷新插件</button>
    </div>
  </div>
  <div id="plugins-viewer-note" class="coop-b4a-notice" hidden></div>
  <div class="coop-b4a-grid">
    <article class="coop-b4a-panel">
      <h4>核心业务规范插件：<code>project_spec.trellis</code></h4>
      <div class="coop-b4a-kv">
        <span>插件 ID</span><code class="coop-b4a-code">project_spec.trellis</code>
        <span>生命周期</span><span><span id="trellis-lifecycle-pill" class="coop-b4a-pill" data-lifecycle="unknown">unknown</span></span>
      </div>
      <div class="coop-b4a-pills-strip" aria-label="插件生命周期枚举">
        <span>registered</span><span>validated</span><span>enabled</span><span>draining</span><span>disabled</span>
      </div>
      <div class="coop-b4a-actions">
        <button type="button" id="btn-toggle-trellis-plugin">切换 Trellis 插件状态 (CAS)</button>
      </div>
      <p class="coop-b4a-note">只读引用业务规范 · 绝不写入业务仓 hooks · 不替代跨家族审监。</p>
    </article>
    <article class="coop-b4a-panel">
      <h4>只读索引预览（<code>.trellis/spec/</code> &amp; <code>.trellis/tasks/</code>）</h4>
      <div id="trellis-index-preview" class="coop-b4a-note">尚未加载索引元数据与 SHA-256 摘要。</div>
    </article>
  </div>
  <div style="margin-top:10px;">
    <strong style="font-size:13px;">已注册插件列表</strong>
    <ul id="plugins-registry-list" class="coop-b4a-list"></ul>
  </div>
  <div id="plugins-feedback" class="coop-b4a-feedback" role="status" aria-live="polite"></div>
</section>
"""

_REMOTE_IMPORT_HTML = """
<section id="remote-import-card" class="coop-b4a-card" data-settings-group="4" aria-label="非侵入式本地检测与远程 Git 导入">
  <div class="coop-b4a-header">
    <div>
      <h3>非侵入式本地检测与远程 Git 导入</h3>
      <div class="coop-b4a-notice">仅支持 https/ssh 白名单主机 · 绝不接收/存储凭据 · 初次导入固定 observe 只读模式</div>
    </div>
  </div>
  <div class="coop-b4a-grid">
    <article class="coop-b4a-panel">
      <h4>本地项目非侵入式检测（Inspect）</h4>
      <label class="coop-b4a-note" for="inspect-project-path">本地仓库路径</label>
      <input type="text" id="inspect-project-path" class="coop-b4a-input" placeholder="例如: D:\\repos\\demo-project" />
      <div class="coop-b4a-actions">
        <button type="button" id="btn-inspect-project">检测本地目录</button>
      </div>
      <div class="coop-b4a-kv" style="margin-top:8px;">
        <span>ownership_conflict</span><code id="inspect-ownership-conflict">unknown</code>
        <span>zero_intrusion_eligible</span><code id="inspect-zero-intrusion">unknown</code>
        <span>non_git_state_boundary</span><code id="inspect-non-git-boundary">unknown</code>
      </div>
      <div id="inspect-result-detail" class="coop-b4a-note"></div>
    </article>
    <article class="coop-b4a-panel">
      <h4>远程 Git 仓库导入（Owner 专属）</h4>
      <label class="coop-b4a-note" for="import-remote-url">远程 URL（仅 https/ssh，不含凭据）</label>
      <input type="text" id="import-remote-url" class="coop-b4a-input" placeholder="https://github.com/org/repo.git" />
      <label class="coop-b4a-note" for="import-dest-parent">目标父目录</label>
      <input type="text" id="import-dest-parent" class="coop-b4a-input" placeholder="例如: D:\\workspaces" />
      <label class="coop-b4a-note" for="import-dest-name">目标目录名</label>
      <input type="text" id="import-dest-name" class="coop-b4a-input" placeholder="例如: demo-project" />
      <div class="coop-b4a-actions">
        <button type="button" id="btn-import-remote">导入远程 Git 仓库 (observe 模式)</button>
      </div>
      <div id="import-remote-result" class="coop-b4a-note"></div>
    </article>
  </div>
</section>
"""

_GC_COST_HTML = """
<section id="gc-and-cost-card" class="coop-b4a-card" data-settings-group="5" aria-label="成本额度预留与状态健康 GC 回收">
  <div class="coop-b4a-header">
    <div>
      <h3>成本/额度预留与状态健康/GC 回收</h3>
      <p class="coop-b4a-note">未知成本诚实标记为 unknown（绝不伪造零金额）；GC 回收强制执行 Owner 两步确认（plan_digest）。</p>
    </div>
  </div>
  <div class="coop-b4a-grid">
    <article id="cost-prior-placeholder" class="coop-b4a-panel">
      <h4>Token / 成本与公开先验对照</h4>
      <div class="coop-b4a-kv">
        <span>usage_source</span><code id="cost-usage-source">unknown</code>
        <span>cost_source</span><code id="cost-source-value">unknown</code>
        <span>cost_coverage</span><code id="cost-coverage-value">unknown</code>
        <span>credit_coverage</span><code id="cost-credit-coverage">unknown</code>
        <span>cost_usd</span><code id="cost-usd-value">unknown</code>
        <span>token_summary</span><code id="cost-token-summary">unknown</code>
        <span>public_prior</span><code id="cost-public-prior">not_configured</code>
      </div>
      <div id="cost-prior-detail" class="coop-b4a-note"></div>
      <div id="pool-quotas-panel" class="coop-b4a-panel" data-section="pool-quotas">
        <h4>配额账本（pool_quotas）</h4>
        <div id="pool-quotas-list" class="coop-b4a-note">quota_ledger: not_configured_or_unknown</div>
      </div>
      <div id="roster-drift-alerts" class="coop-b4a-note" data-section="roster-drift-alerts">无漂移告警</div>
      <p class="coop-b4a-note">未知成本诚实标记为 <code>unknown</code>；公开先验仅供只读对照，绝不替代本地实测。</p>
    </article>
    <article id="gc-reclamation-panel" class="coop-b4a-panel">
      <h4>状态健康与安全 GC 回收</h4>
      <div class="coop-b4a-kv">
        <span>resumable 项</span><strong id="gc-resumable-count">unknown</strong>
        <span>gc_candidate 项</span><strong id="gc-candidate-count">unknown</strong>
        <span>可回收字节</span><strong id="gc-reclaimable-bytes">unknown</strong>
        <span>metrics_status</span><code id="gc-metrics-status">unknown</code>
        <span>plan_digest</span><code id="gc-plan-digest" class="coop-b4a-code">none</code>
      </div>
      <ul id="gc-resumable-list" class="coop-b4a-list"></ul>
      <div class="coop-b4a-actions">
        <button type="button" id="btn-gc-dry-run">Step 1: Dry-Run 生成计划</button>
        <button type="button" id="btn-gc-apply" disabled>Step 2: 确认执行 GC Apply</button>
      </div>
      <ul id="gc-plan-candidates" class="coop-b4a-list"></ul>
      <div id="gc-feedback" class="coop-b4a-feedback" role="status" aria-live="polite"></div>
    </article>
  </div>
</section>
"""

_BOOTSTRAP_EVAL_HTML = """
<section id="bootstrap-eval-card" class="coop-b4a-card" data-settings-group="6" aria-label="自举评估与 L2 受控试用闭环">
  <div class="coop-b4a-header">
    <div>
      <h3>自举评估与 L2 受控试用闭环</h3>
      <p class="coop-b4a-note">经验条目 citation_only 仅作引用资料；未知成本诚实显示 unknown；损坏账本 fail-closed 显式告警。</p>
    </div>
  </div>
  <div id="bootstrap-ledger-alert" class="coop-b4a-notice coop-b4a-alert-danger" role="alert" hidden></div>
  <div id="bootstrap-owner-only-note" class="coop-b4a-notice" hidden></div>
  <div class="coop-b4a-grid">
    <article class="coop-b4a-panel">
      <h4>观测、经验与离线 Holdout 对照</h4>
      <div class="coop-b4a-kv">
        <span>观测数</span><strong id="bootstrap-observation-count">unknown</strong>
        <span>各状态 Lesson 数量（citation_only 仅引用）</span><code id="bootstrap-lesson-counts">unknown</code>
        <span>Holdout 对照通过数 / 总数</span><code id="bootstrap-holdout-count">unknown</code>
        <span>Hub 待处理证据</span><code id="bootstrap-pending-evidence">unknown</code>
        <span>活动 L2 试用状态</span><code id="bootstrap-active-trial-status">none</code>
        <span>L2 样本进度</span><code id="bootstrap-trial-samples">unknown</code>
        <span>L2 预算进度 / 成本覆盖</span><code id="bootstrap-trial-budget">unknown</code>
      </div>
      <p class="coop-b4a-note">未知成本诚实显示 <code>unknown</code>（绝不补 0）；账本损坏显示 <code>ledger_corrupt</code> 告警。</p>
    </article>
    <article class="coop-b4a-panel">
      <h4>Owner 专属受控操作</h4>
      <label class="coop-b4a-note" for="bootstrap-rollback-trial-id">trial_id</label>
      <input type="text" id="bootstrap-rollback-trial-id" class="coop-b4a-input" placeholder="例如 trial-1" />
      <label class="coop-b4a-note" for="bootstrap-rollback-reason">reason</label>
      <input type="text" id="bootstrap-rollback-reason" class="coop-b4a-input" placeholder="例如 manual_dashboard_rollback" />
      <div class="coop-b4a-actions">
        <button type="button" id="btn-bootstrap-ingest">立即归集观测 (POST /api/v1/bootstrap/ingest)</button>
        <button type="button" id="btn-bootstrap-l2-rollback">一键回退 L2 试用 (POST /api/v1/bootstrap/l2-rollback)</button>
      </div>
      <div id="bootstrap-feedback" class="coop-b4a-feedback" role="status" aria-live="polite"></div>
    </article>
  </div>
</section>
"""

_PLUGINS_JS_CORE = r"""
(function () {
  "use strict";

  var PLUGIN_STATES = ["registered", "validated", "enabled", "draining", "disabled"];

  var state = {
    projectId: "",
    authEpoch: 0,
    reqSeq: 0,
    controller: null,
    pluginCtrl: null,
    inspectCtrl: null,
    importCtrl: null,
    gcCtrl: null,
    bootstrapCtrl: null,
    bootstrapReqSeq: 0,
    bootstrapActionSeq: 0,
    bootstrapActiveTrial: null,
    projectSha: null,
    trellisState: "unknown",
    trellisVersion: null,
    trellisEtag: "",
    planDigest: "",
    planProjectId: "",
    gcSeq: 0,
    role: "viewer",
    viewer: true,
    lastObservabilityRedacted: false,
    bound: false
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function isAbort(err) {
    return Boolean(err && err.name === "AbortError");
  }

  function setText(id, text) {
    var el = byId(id);
    if (el) { el.textContent = String(text); }
  }

  function setFeedback(id, msg, level) {
    var el = byId(id);
    if (!el) { return; }
    var kind = level === "error" ? "err" : (level === "ok" ? "ok" : "info");
    el.textContent = String(msg || "");
    el.className = "coop-b4a-feedback coop-b4a-feedback-" + kind;
  }

  function extractError(data) {
    if (!data || typeof data !== "object") { return "请求失败"; }
    return String(data.error || data.detail || data.message || data.raw || "请求失败");
  }

  function formatBoolFlag(value) {
    if (typeof value === "boolean") { return value ? "true" : "false"; }
    if (value == null || value === "") { return "unknown"; }
    return String(value);
  }

  function formatBytes(bytes) {
    if (typeof bytes !== "number" || !isFinite(bytes) || bytes < 0) { return "unknown"; }
    if (bytes < 1024) { return bytes + " B"; }
    if (bytes < 1048576) { return (bytes / 1024).toFixed(1) + " KiB (" + bytes + " B)"; }
    return (bytes / 1048576).toFixed(2) + " MiB (" + bytes + " B)";
  }

  function normalizePluginState(raw) {
    var s = raw == null ? "" : String(raw).trim();
    return PLUGIN_STATES.indexOf(s) !== -1 ? s : "unknown";
  }

  function requestJson(url, opts) {
    return fetch(url, opts).then(function (resp) {
      return resp.text().then(function (text) {
        var data = {};
        if (text) {
          try { data = JSON.parse(text); } catch (_e) { data = { raw: text }; }
        }
        return { ok: resp.ok, status: resp.status, headers: resp.headers, data: data || {} };
      });
    });
  }

  function sessionToken() {
    var node = document.querySelector('meta[name="coop-session-token"]');
    if (node && node.content && String(node.content).trim()) {
      return String(node.content).trim();
    }
    if (window.coop_session_token && String(window.coop_session_token).trim()) {
      return String(window.coop_session_token).trim();
    }
    return deviceTokenByName("coop_session_token");
  }

  function deviceTokenByName(key) {
    try {
      if (typeof localStorage !== "undefined" && localStorage) {
        var local = localStorage.getItem(key);
        if (local) { return String(local).trim(); }
      }
    } catch (_e) { /* storage may be blocked */ }
    try {
      if (typeof sessionStorage !== "undefined" && sessionStorage) {
        var session = sessionStorage.getItem(key);
        if (session) { return String(session).trim(); }
      }
    } catch (_ignored) { /* storage may be blocked */ }
    return "";
  }

  function deviceToken() {
    return deviceTokenByName("synodx_device_token");
  }

  function buildHeaders(isJson, etag) {
    var options = { json: Boolean(isJson) };
    if (etag) { options.ifMatch = etag; }
    var core = (typeof window !== "undefined") ? window.__coopCore : null;
    if (core && typeof core.authHeaders === "function") {
      return core.authHeaders(options);
    }
    var headers = { "Accept": "application/json" };
    var session = sessionToken();
    var token = deviceToken();
    if (isJson) { headers["Content-Type"] = "application/json"; }
    if (etag) { headers["If-Match"] = String(etag); }
    if (session) { headers["X-Synodx-Session-Token"] = session; }
    if (token) { headers["Authorization"] = "Bearer " + token; }
    return headers;
  }

  function postJson(url, payload, etag, ctrl) {
    return requestJson(url, {
      method: "POST",
      credentials: "same-origin",
      headers: buildHeaders(true, etag),
      body: JSON.stringify(payload),
      signal: ctrl ? ctrl.signal : undefined
    });
  }

  function newCtrl(slotKey) {
    if (state[slotKey] && typeof state[slotKey].abort === "function") {
      state[slotKey].abort();
    }
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    state[slotKey] = ctrl;
    return ctrl;
  }

  function isOwnerAllowed() {
    return !state.viewer && state.role === "owner";
  }

  function isOperatorAllowed() {
    return !state.viewer && (state.role === "owner" || state.role === "operator");
  }

  function resolveRole(data) {
    var payload = data && typeof data === "object" ? data : {};
    if (payload.viewer_redacted === true || payload.redacted === true ||
        payload.viewer === true || payload.access_level === "viewer") {
      return "viewer";
    }
    var raw = typeof payload.role === "string" ? payload.role.trim().toLowerCase() : "";
    if (raw === "owner" || raw === "operator") { return raw; }
    return "viewer";
  }

  function applyRoleGuards() {
    if (state.viewer === true && state.lastObservabilityRedacted !== true) {
      resetObservabilityState("viewer 只读视图：已清除未脱敏观测明细。");
    }
    var note = byId("plugins-viewer-note");
    if (note) {
      if (!isOwnerAllowed()) {
        note.hidden = false;
        note.textContent = state.role === "operator"
          ? "当前为 operator 角色：仅可生成只读 GC Dry-Run 计划，其余写操作已禁用。"
          : "当前为只读或非 owner 角色：Trellis 启停、远程导入与 GC 回收已禁用。";
      } else {
        note.hidden = true;
        note.textContent = "";
      }
    }
    var toggleBtn = byId("btn-toggle-trellis-plugin");
    var inspectBtn = byId("btn-inspect-project");
    var importBtn = byId("btn-import-remote");
    var dryRunBtn = byId("btn-gc-dry-run");
    if (toggleBtn) { toggleBtn.disabled = !isOwnerAllowed() || state.trellisState === "draining"; }
    if (inspectBtn) { inspectBtn.disabled = !isOwnerAllowed(); }
    if (importBtn) { importBtn.disabled = !isOwnerAllowed(); }
    if (dryRunBtn) { dryRunBtn.disabled = !isOperatorAllowed(); }
    syncApplyButton();
    syncBootstrapOwnerControls();
  }

  function syncApplyButton() {
    var applyBtn = byId("btn-gc-apply");
    if (applyBtn) {
      applyBtn.disabled = !(Boolean(state.planDigest) && state.planProjectId === state.projectId && isOwnerAllowed());
    }
  }
"""

_PLUGINS_JS_PLUGINS = r"""
  function renderAccessState(data) {
    state.role = resolveRole(data);
    state.viewer = state.role === "viewer";
    applyRoleGuards();
  }

  function renderPlugins(data, etagHeader) {
    var plugins = Array.isArray(data.plugins) ? data.plugins : [];
    var trellis = null;
    plugins.forEach(function (p) {
      var pid = p && (p.id || p.plugin_id || p.name);
      if (pid === "project_spec.trellis") { trellis = p; }
    });
    if (!trellis && data.trellis && typeof data.trellis === "object") { trellis = data.trellis; }
    state.trellisState = normalizePluginState(trellis ? (trellis.lifecycle || trellis.state || trellis.status) : "unknown");
    state.projectSha = data && Object.prototype.hasOwnProperty.call(data, "project_sha256")
      ? data.project_sha256
      : null;
    var projectSha = state.projectSha == null
      ? ((trellis && (trellis.version || trellis.etag)) || etagHeader || "")
      : String(state.projectSha);
    state.trellisVersion = projectSha;
    state.trellisEtag = projectSha;
    var pill = byId("trellis-lifecycle-pill");
    if (pill) {
      pill.textContent = state.trellisState;
      pill.setAttribute("data-lifecycle", state.trellisState);
      pill.className = "coop-b4a-pill" + (state.trellisState === "enabled" ? " coop-b4a-pill-enabled" : (state.trellisState === "draining" ? " coop-b4a-pill-draining" : (state.trellisState === "disabled" ? " coop-b4a-pill-disabled" : "")));
    }
    var toggleBtn = byId("btn-toggle-trellis-plugin");
    if (toggleBtn) {
      toggleBtn.textContent = state.trellisState === "enabled" ? "禁用 Trellis 规范插件 (CAS)" : "启用 Trellis 规范插件 (CAS)";
      toggleBtn.disabled = !isOwnerAllowed() || state.trellisState === "draining";
    }
    var listEl = byId("plugins-registry-list");
    if (listEl) {
      if (plugins.length === 0) {
        listEl.innerHTML = "<li>暂无已注册插件记录。</li>";
      } else {
        listEl.innerHTML = plugins.map(function (p) {
          var pid = p && (p.id || p.plugin_id || p.name || "unknown");
          var life = normalizePluginState(p && (p.lifecycle || p.state || p.status));
          var mode = p && p.read_only === true ? " [只读]" : "";
          return "<li><code>" + esc(pid) + "</code> — <span class=\"coop-b4a-pill\">" + esc(life) + "</span>" + esc(mode) + "</li>";
        }).join("");
      }
    }
    renderTrellisPreview(data, trellis);
  }

  function formatCountValue(value) {
    return typeof value === "number" && isFinite(value) ? String(value) : "unknown";
  }

  function isPlainFiniteNumber(value) {
    if (typeof value === "boolean" || Array.isArray(value)) { return false; }
    if (typeof value === "string" && value.trim() === "") { return false; }
    return typeof value === "number" && isFinite(value);
  }

  function isValidNonNegInt(v) {
    return typeof v === "number" && isFinite(v) && Math.floor(v) === v && v >= 0;
  }

  function hasFourStateCounts(obj) {
    return !!(
      obj &&
      typeof obj === "object" &&
      !Array.isArray(obj) &&
      isValidNonNegInt(obj.priced_count) &&
      isValidNonNegInt(obj.free_tier_count) &&
      isValidNonNegInt(obj.total_tokens_unsplit_count) &&
      isValidNonNegInt(obj.unknown_count)
    );
  }

  function readFourStateSource(data, cost) {
    var cb = data && data.cost_breakdown;
    if (hasFourStateCounts(cb)) { return cb; }
    if (hasFourStateCounts(cost)) { return cost; }
    return null;
  }

  function formatCoveragePct(ratio, knownCount, totalCount) {
    if (isValidNonNegInt(knownCount) && isValidNonNegInt(totalCount) && totalCount > 0) {
      var exact = knownCount / totalCount;
      if (knownCount >= totalCount) { return "100%"; }
      if (Math.round(exact * 100) >= 100) {
        return Math.min(99.99, Math.floor(exact * 10000) / 100).toFixed(2) + "%";
      }
      return Math.round(exact * 100) + "%";
    }
    if (isPlainFiniteNumber(ratio) && ratio >= 0) {
      if (ratio < 1 && Math.round(ratio * 100) >= 100) {
        return Math.min(99.99, Math.floor(ratio * 10000) / 100).toFixed(2) + "%";
      }
      return Math.round(ratio * 100) + "%";
    }
    return null;
  }

  function formatFourStatePartialUsd(fs, rawUsd) {
    var priced = fs.priced_count, free = fs.free_tier_count;
    var unsplit = fs.total_tokens_unsplit_count, unknown = fs.unknown_count;
    if (priced > 0) {
      var amt = "零价条目";
      if (isPlainFiniteNumber(rawUsd) && rawUsd >= 0) {
        if (rawUsd >= 0.0001) { amt = rawUsd.toFixed(4) + " USD"; }
        else if (rawUsd > 0) { amt = "< 0.0001 USD"; }
      }
      return "部分覆盖 · 已定价部分 " + amt + "（已定价 " + priced + " · 免费 " + free + " · 未拆分 " + unsplit + " · 未知 " + unknown + "）";
    }
    if (free > 0) {
      return "部分覆盖（免费 " + free + " · 未拆分 " + unsplit + " · 未知 " + unknown + "）";
    }
    if (unsplit > 0) {
      return "总 Token 未拆分（未拆分 " + unsplit + " · 未知 " + unknown + "）";
    }
    return "unknown";
  }

  function isCostRedacted(cost, data) {
    if (typeof state !== "undefined" && state && state.viewer === true) { return true; }
    if (cost && cost.redacted === true) { return true; }
    if (data && (data.redacted === true || data.viewer === true || data.role === "viewer")) { return true; }
    return false;
  }

  function formatCostUsd(cost, usageSource, costSource, data) {
    cost = (cost && typeof cost === "object") ? cost : {};
    if (isCostRedacted(cost, data)) {
      return cost.has_known_cost === true ? "redacted" : "unknown";
    }
    var fs = readFourStateSource(data, cost);
    if (fs) {
      var priced = fs.priced_count, free = fs.free_tier_count;
      var unsplit = fs.total_tokens_unsplit_count, unknown = fs.unknown_count;
      var rawUsd = fs.known_cost_usd !== undefined ? fs.known_cost_usd : (cost.known_cost_usd !== undefined ? cost.known_cost_usd : cost.cost_usd);
      if (unsplit > 0 || unknown > 0) {
        return formatFourStatePartialUsd(fs, rawUsd);
      }
      if (priced === 0 && free > 0) {
        return "免费策略（0 USD · 免费 " + free + "）";
      }
      if (priced > 0) {
        if (usageSource !== "unknown" && isPlainFiniteNumber(rawUsd) && rawUsd >= 0) {
          var prefix = rawUsd >= 0.0001 ? ("$" + rawUsd.toFixed(4)) : (rawUsd > 0 ? "< 0.0001 USD" : "0 USD（已定价零价）");
          return prefix + "（已定价 " + priced + " · 免费 " + free + "）";
        }
        return "unknown";
      }
      return "unknown";
    }
    var legacyUsd = cost.known_cost_usd !== undefined ? cost.known_cost_usd : cost.cost_usd;
    var trusted = isPlainFiniteNumber(legacyUsd) && legacyUsd >= 0 &&
      usageSource !== "unknown" && costSource !== "unknown";
    return trusted ? ("$" + legacyUsd.toFixed(4)) : "unknown";
  }

  function formatCostCoverage(cost, data) {
    cost = (cost && typeof cost === "object") ? cost : {};
    if (isCostRedacted(cost, data)) {
      var redactedPct = formatCoveragePct(cost.cost_coverage_ratio, null, null);
      if (!cost.cost_coverage_bucket && redactedPct === null) {
        return "unknown";
      }
      var bucket = cost.cost_coverage_bucket ? String(cost.cost_coverage_bucket) : "unknown";
      return bucket + " (total: " + formatCountValue(cost.total_count) + ") [redacted]";
    }
    var src = readFourStateSource(data, cost) || cost;
    var knownCount = src.known_count, totalCount = src.total_count, ratio = src.cost_coverage_ratio;
    var pct = formatCoveragePct(ratio, knownCount, totalCount);
    if (pct === null) {
      return "unknown";
    }
    return pct + " (" + formatCountValue(knownCount) + "/" + formatCountValue(totalCount) + ")";
  }

  function formatCreditCoverage(cost, data) {
    cost = (cost && typeof cost === "object") ? cost : {};
    if (isCostRedacted(cost, data)) {
      return "redacted";
    }
    var src = (data && data.cost_breakdown && typeof data.cost_breakdown === "object" && !Array.isArray(data.cost_breakdown)) ? data.cost_breakdown : cost;
    if (isValidNonNegInt(src.credit_known_count) && isValidNonNegInt(src.total_count) && isPlainFiniteNumber(src.known_credit_units) && src.known_credit_units >= 0) {
      var known = formatCountValue(src.credit_known_count);
      var total = formatCountValue(src.total_count);
      if (src.known_credit_units === 0) {
        return "0x（零积分）（" + known + "/" + total + "）";
      }
      if (src.known_credit_units < 0.0001) {
        return "< 0.0001x（" + known + "/" + total + "）";
      }
      return String(Number(src.known_credit_units.toFixed(4))) + "x（" + known + "/" + total + "）";
    }
    return "unknown";
  }

  function resetObservabilityState(noteText) {
    state.lastObservabilityRedacted = false;
    setText("cost-usage-source", "unknown");
    setText("cost-source-value", "unknown");
    setText("cost-usd-value", "unknown");
    setText("cost-coverage-value", "unknown");
    setText("cost-credit-coverage", "unknown");
    setText("cost-token-summary", "unknown");
    setText("cost-public-prior", "not_configured");
    var priorEl = byId("cost-public-prior");
    if (priorEl) { priorEl.className = ""; }
    var detailEl = byId("cost-prior-detail");
    if (detailEl) { detailEl.className = "coop-b4a-note"; detailEl.textContent = ""; }
    var quotasEl = byId("pool-quotas-list");
    if (quotasEl) {
      quotasEl.innerHTML = '<div class="coop-b4a-note">' + esc(noteText || "quota_ledger: unknown") + '</div>';
    }
    var driftEl = byId("roster-drift-alerts");
    if (driftEl) {
      driftEl.innerHTML = '<div class="coop-b4a-note">' + esc(noteText || "unknown") + '</div>';
    }
    resetGcHealthState(noteText);
  }

  function resetGcHealthState(noteText) {
    var note = noteText || "unknown";
    var listEl = byId("gc-resumable-list");
    if (listEl) { listEl.innerHTML = '<div class="coop-b4a-note">' + esc(note) + '</div>'; }
    setText("gc-resumable-count", "unknown");
    setText("gc-candidate-count", "unknown");
    setText("gc-reclaimable-bytes", "unknown");
    setText("gc-metrics-status", note);
    setText("gc-plan-digest", "none");
    var candidatesEl = byId("gc-plan-candidates");
    if (candidatesEl) { candidatesEl.innerHTML = ""; }
    setFeedback("gc-feedback", "", "info");
    state.planDigest = "";
    state.planProjectId = "";
    state.gcSeq += 1;
    syncApplyButton();
  }

  function formatTokenSummaryForCost(ts) {
    if (!ts || typeof ts !== "object") { return "unknown"; }
    if (ts.redacted === true) {
      var bucket = ts.token_coverage_bucket ? String(ts.token_coverage_bucket) : "unknown";
      return "redacted (coverage=" + bucket + ", total=" + formatCountValue(ts.total_count) + ")";
    }
    var tokens = ts.tokens && typeof ts.tokens === "object" ? ts.tokens : {};
    var total = tokens.total_tokens, input = tokens.input_tokens, output = tokens.output_tokens;
    if (!isPlainFiniteNumber(total) && !isPlainFiniteNumber(input) && !isPlainFiniteNumber(output)) { return "unknown"; }
    return formatCountValue(total) + " / " + formatCountValue(input) + " / " + formatCountValue(output);
  }

  function setPublicPriorCells(prior, viewer) {
    var status = prior && prior.status ? String(prior.status) : "not_configured";
    var detail = byId("cost-prior-detail"), priorEl = byId("cost-public-prior");
    if (detail) { detail.className = "coop-b4a-note"; detail.textContent = ""; }
    if (priorEl) { priorEl.className = ""; }
    if (status === "loaded") {
      var version = prior && prior.prior_version != null ? String(prior.prior_version) : "unknown";
      var count = prior && prior.entry_count != null ? String(prior.entry_count) : "unknown";
      setText("cost-public-prior", "loaded");
      if (detail) {
        detail.textContent = viewer
          ? "prior_version=" + version + " · entries=[redacted] (" + count + ")"
          : "prior_version=" + version + " · entries=" + count;
      }
      return;
    }
    if (status === "not_configured") { setText("cost-public-prior", "not_configured"); return; }
    if (status === "load_error") {
      var code = prior && prior.error_code ? String(prior.error_code) : "public_prior_load_error";
      setText("cost-public-prior", "load_error");
      if (detail) { detail.textContent = "load_error code=" + code; detail.className = "coop-b4a-note coop-b4a-quota-error"; }
      if (priorEl) { priorEl.className = "coop-b4a-quota-error"; }
      return;
    }
    setText("cost-public-prior", status);
  }

  function renderCostPlaceholder(data) {
    var cost = data.cost_summary || data.cost_prior || data.billing || {};
    var usageSource = cost.usage_source ? String(cost.usage_source) : "unknown";
    var costSource = cost.cost_source ? String(cost.cost_source) : "unknown";
    setText("cost-usage-source", usageSource);
    setText("cost-source-value", costSource);
    setText("cost-coverage-value", formatCostCoverage(cost, data));
    setText("cost-credit-coverage", formatCreditCoverage(cost, data));
    setText("cost-usd-value", formatCostUsd(cost, usageSource, costSource, data));
    setText("cost-token-summary", formatTokenSummaryForCost(data.token_summary || cost.token_summary));
    var prior = data.public_prior && typeof data.public_prior === "object" ? data.public_prior
      : (cost.public_prior && typeof cost.public_prior === "object" ? cost.public_prior : null);
    setPublicPriorCells(prior, state.viewer === true);
    state.lastObservabilityRedacted = isCostRedacted(cost, data) === true;
  }

  function normalizeQuotaStatus(row) {
    if (!row || typeof row !== "object") { return "unknown"; }
    var raw = String(row.status || "unknown").trim().toLowerCase();
    if (raw === "hard_exhausted" || raw === "exhausted" || row.quota_exhausted === true) { return "exhausted"; }
    if (raw === "low" || row.quota_low === true) { return "low"; }
    if (raw === "ok") { return "ok"; }
    return "unknown";
  }

  function renderPoolQuotaRow(pool, row) {
    var status = normalizeQuotaStatus(row);
    var ratio = row && typeof row === "object" ? row.remaining_ratio : null;
    var hasRatio = status !== "unknown" && isPlainFiniteNumber(ratio);
    var remainingText = hasRatio ? (Math.round(ratio * 100) + "%") : "unknown";
    var remainingClass = hasRatio ? "" : " coop-b4a-quota-unknown";
    return (
      '<div class="coop-b4a-quota-row" data-pool-status="' + esc(status) + '">' +
      '<code>' + esc(pool) + '</code>' +
      '<span class="coop-b4a-pill" data-quota-status="' + esc(status) + '">' + esc(status) + '</span>' +
      '<span class="coop-b4a-note' + remainingClass + '">remaining: ' + esc(remainingText) + '</span>' +
      '</div>'
    );
  }

  function renderViewerQuotas(listEl, quotas) {
    var status = quotas.status ? String(quotas.status) : "unknown";
    listEl.innerHTML =
      '<span class="coop-b4a-pill" data-quota-status="' + esc(status) + '">status: ' + esc(status) + '</span> ' +
      '<span class="coop-b4a-note">pool_count: ' + esc(formatCountValue(quotas.pool_count)) +
      ' · low_count: ' + esc(formatCountValue(quotas.low_count)) +
      ' · exhausted_count: ' + esc(formatCountValue(quotas.exhausted_count)) +
      ' [redacted]</span>';
  }

  function renderPoolQuotas(data) {
    var listEl = byId("pool-quotas-list");
    if (!listEl) { return; }
    var quotas = data.pool_quotas || data.quotas || {};
    if (!quotas || typeof quotas !== "object") {
      listEl.innerHTML = '<span class="coop-b4a-quota-unknown">quota_ledger: not_configured_or_unknown</span>';
      return;
    }
    if (quotas.redacted === true) {
      renderViewerQuotas(listEl, quotas);
      return;
    }
    if (quotas.ledger_corrupt === true) {
      listEl.innerHTML =
        '<span class="coop-b4a-pill coop-b4a-quota-error" data-quota-error="ledger_corrupt">ledger_corrupt</span>' +
        ' <span class="coop-b4a-note">配额账本损坏，配额状态保持 unknown（fail-closed）。</span>';
      return;
    }
    var pools = quotas.pools;
    var poolNames = pools && typeof pools === "object" && !Array.isArray(pools) ? Object.keys(pools) : [];
    if (poolNames.length === 0) {
      listEl.innerHTML = '<span class="coop-b4a-quota-unknown">quota_ledger: not_configured_or_unknown</span>';
      return;
    }
    listEl.innerHTML = poolNames.map(function (pool) {
      return renderPoolQuotaRow(pool, pools[pool]);
    }).join("");
  }

  function renderRosterDriftAlerts(data) {
    var el = byId("roster-drift-alerts");
    if (!el) { return; }
    var alerts = data.roster_drift_alerts;
    var isViewer = state.viewer || data.redacted === true;
    if (alerts && typeof alerts === "object" && alerts.redacted === true) {
      el.innerHTML =
        '<span class="coop-b4a-pill" data-drift-alert-count="' + esc(formatCountValue(alerts.alert_count)) + '">' +
        'alert_count: ' + esc(formatCountValue(alerts.alert_count)) + '</span> ' +
        '<span class="coop-b4a-note">has_drift_alert: ' + esc(formatBoolFlag(alerts.has_drift_alert)) + ' [redacted]</span>';
      return;
    }
    if (Array.isArray(alerts) && alerts.length > 0) {
      el.innerHTML = '<ul class="coop-b4a-list">' + alerts.map(function (item) {
        var alert = item && typeof item === "object" ? item : {};
        var pool = alert.pool != null && alert.pool !== "" ? alert.pool : "unknown";
        var model = alert.model != null && alert.model !== "" ? alert.model : "unknown";
        var code = alert.code != null && alert.code !== "" ? alert.code : "unknown";
        var reasons = alert.reasons;
        var reasonText = "";
        if (Array.isArray(reasons)) {
          reasonText = reasons.map(function (r) { return esc(r); }).join(", ");
        } else if (reasons != null && reasons !== "") {
          reasonText = esc(reasons);
        }
        var reasonHtml = reasonText ? (' · reasons: ' + reasonText) : "";
        return (
          '<li><code>' + esc(pool) + '</code> / <code>' + esc(model) + '</code> — ' +
          '<span class="coop-b4a-pill">' + esc(code) + '</span>' + reasonHtml + '</li>'
        );
      }).join("") + '</ul>';
      return;
    }
    el.textContent = isViewer && alerts == null ? "已脱敏" : "无漂移告警";
  }

  function renderGcHealth(data) {
    var gc = data.gc_health || data.gc || data.state_health || {};
    var resumable = Array.isArray(gc.resumable) ? gc.resumable : (Array.isArray(gc.resumable_items) ? gc.resumable_items : []);
    var rCount = "unknown";
    if (typeof gc.resumable_count === "number") { rCount = String(gc.resumable_count); }
    else if (gc.resumable_count === undefined && (Array.isArray(gc.resumable) || Array.isArray(gc.resumable_items))) { rCount = String(resumable.length); }
    var cCount = "unknown";
    if (typeof gc.gc_candidate_count === "number") { cCount = String(gc.gc_candidate_count); }
    else if (typeof gc.candidate_count === "number") { cCount = String(gc.candidate_count); }
    else if (gc.gc_candidate_count === undefined && Array.isArray(gc.gc_candidates)) { cCount = String(gc.gc_candidates.length); }
    setText("gc-resumable-count", rCount);
    setText("gc-candidate-count", cCount);
    setText("gc-reclaimable-bytes", gc.reclaimable_bytes === null ? "unknown" : formatBytes(gc.reclaimable_bytes));
    setText("gc-metrics-status", gc.metrics_status ? String(gc.metrics_status) : "unknown");
    var rList = byId("gc-resumable-list");
    if (rList) {
      rList.innerHTML = resumable.map(function (item) {
        var label = item && typeof item === "object" ? (item.id || item.path || JSON.stringify(item)) : item;
        return "<li><code>" + esc(label) + "</code></li>";
      }).join("");
    }
    syncApplyButton();
  }
"""

_PLUGINS_JS_IMPORT = r"""
  function handleToggleTrellis() {
    if (!isOwnerAllowed()) {
      setFeedback("plugins-feedback", "仅 owner 可切换插件状态。", "error");
      return;
    }
    var nextEnabled = state.trellisState !== "enabled";
    var payload = {
      project: state.projectId,
      project_id: state.projectId,
      plugin_id: "project_spec.trellis",
      enabled: nextEnabled,
      action: nextEnabled ? "enable" : "disable",
      expected_lifecycle: state.trellisState,
      expected_sha256: state.projectSha
    };
    setFeedback("plugins-feedback", "正在执行 CAS 插件状态切换…", "info");
    postJson("/api/v1/plugins/toggle", payload, state.trellisEtag, newCtrl("pluginCtrl")).then(function (res) {
      if (res.status === 409) {
        setFeedback("plugins-feedback", "CAS 版本冲突：请刷新插件列表后重试。", "error");
        return;
      }
      if (!res.ok) {
        setFeedback("plugins-feedback", "切换失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
        return;
      }
      setFeedback("plugins-feedback", "已更新 project_spec.trellis 状态。", "ok");
      reload(state.projectId);
    }).catch(function (err) {
      if (isAbort(err)) { return; }
      setFeedback("plugins-feedback", "切换异常：" + (err && err.message ? err.message : String(err)), "error");
    });
  }

  function handleInspect() {
    if (!isOwnerAllowed()) {
      setFeedback("import-feedback", "仅 owner 可探测本地项目。", "error");
      return;
    }
    var input = byId("inspect-project-path");
    var pathVal = input ? input.value.trim() : "";
    if (!pathVal) {
      setText("inspect-result-detail", "请输入待检测的本地仓库路径。");
      return;
    }
    setText("inspect-result-detail", "正在执行非侵入式本地检测…");
    postJson("/api/v1/projects/inspect", { target_root: pathVal }, null, newCtrl("inspectCtrl")).then(function (res) {
      if (!res.ok) {
        setText("inspect-result-detail", "检测失败 (HTTP " + res.status + "): " + extractError(res.data));
        return;
      }
      setText("inspect-ownership-conflict", formatBoolFlag(res.data.ownership_conflict));
      setText("inspect-zero-intrusion", formatBoolFlag(res.data.zero_intrusion_eligible));
      setText("inspect-non-git-boundary", formatBoolFlag(res.data.non_git_state_boundary));
      var detailEl = byId("inspect-result-detail");
      if (detailEl) {
        var notes = Array.isArray(res.data.warnings) ? res.data.warnings : [];
        var reason = res.data.reason ? "<div>原因：" + esc(res.data.reason) + "</div>" : "";
        var warns = notes.length ? "<ul class=\"coop-b4a-list\">" + notes.map(function (w) { return "<li>" + esc(w) + "</li>"; }).join("") + "</ul>" : "";
        detailEl.innerHTML = reason + warns || "检测完成。";
      }
    }).catch(function (err) {
      if (isAbort(err)) { return; }
      setText("inspect-result-detail", "检测异常：" + (err && err.message ? err.message : String(err)));
    });
  }

  function validateRemoteUrl(url) {
    if (!url || /\s/.test(url)) { return { ok: false, reason: "远程 URL 不能为空或包含空白字符。" }; }
    if (!/^(https|ssh):\/\//i.test(url)) { return { ok: false, reason: "仅支持 https:// 或 ssh:// 协议白名单主机。" }; }
    if (/^https:\/\/[^/?#@]+@/i.test(url)) { return { ok: false, reason: "绝不接收或存储 URL 内嵌凭据。" }; }
    if (/^ssh:\/\/[^/?#@]+:[^/?#@]+@/i.test(url)) { return { ok: false, reason: "绝不接收或存储密码凭据。" }; }
    return { ok: true };
  }

  function handleImportRemote() {
    if (!isOwnerAllowed()) {
      setText("import-remote-result", "仅 owner 可执行远程 Git 导入。");
      return;
    }
    var url = byId("import-remote-url") ? byId("import-remote-url").value.trim() : "";
    var destParent = byId("import-dest-parent") ? byId("import-dest-parent").value.trim() : "";
    var destName = byId("import-dest-name") ? byId("import-dest-name").value.trim() : "";
    var check = validateRemoteUrl(url);
    if (!check.ok) { setText("import-remote-result", check.reason); return; }
    if (!destParent || !destName) { setText("import-remote-result", "请填写目标父目录与目标目录名。"); return; }
    if (destName.indexOf("/") !== -1 || destName.indexOf(String.fromCharCode(92)) !== -1 || destName === "." || destName === "..") {
      setText("import-remote-result", "目标目录名不能包含路径分隔符或相对跳转。");
      return;
    }
    var payload = { repo_url: url, dest_parent: destParent, dest_name: destName };
    setText("import-remote-result", "正在导入远程 Git 仓库（初次挂载固定 observe 模式）…");
    postJson("/api/v1/projects/import-remote", payload, null, newCtrl("importCtrl")).then(function (res) {
      if (!res.ok) {
        setText("import-remote-result", "导入失败 (HTTP " + res.status + "): " + extractError(res.data));
        return;
      }
      var mode = res.data.mode ? String(res.data.mode) : "unknown";
      var pid = res.data.project_id ? String(res.data.project_id) : destName;
      var el = byId("import-remote-result");
      if (el) {
        el.innerHTML = "导入成功：项目 <code>" + esc(pid) + "</code>，挂载模式 <code>" + esc(mode) + "</code>。";
      }
    }).catch(function (err) {
      if (isAbort(err)) { return; }
      setText("import-remote-result", "导入异常：" + (err && err.message ? err.message : String(err)));
    });
  }
"""

_PLUGINS_JS_BOOTSTRAP = r"""
  function syncBootstrapOwnerControls() {
    var allowed = isOwnerAllowed();
    var ingestBtn = byId("btn-bootstrap-ingest");
    var rollbackBtn = byId("btn-bootstrap-l2-rollback");
    var note = byId("bootstrap-owner-only-note");
    if (ingestBtn) { ingestBtn.disabled = !allowed; }
    if (rollbackBtn) { rollbackBtn.disabled = !allowed; }
    if (note) {
      if (!allowed) {
        note.hidden = false;
        note.textContent = "当前为只读或非 owner 角色：观测归集与 L2 试用回退写操作已禁用。";
      } else {
        note.hidden = true;
        note.textContent = "";
      }
    }
  }

  function renderTrellisPreview(data, trellis) {
    var el = byId("trellis-index-preview");
    if (!el) { return; }
    var isRedacted = state.viewer || data.redacted === true || data.viewer === true;
    var idx = data.trellis_index && typeof data.trellis_index === "object" && !Array.isArray(data.trellis_index) ? data.trellis_index : null;
    if (isRedacted) {
      var sc = trellis && typeof trellis.spec_count === "number" ? trellis.spec_count : (idx && Array.isArray(idx.specs) ? idx.specs.length : "unknown");
      var tc = trellis && typeof trellis.task_count === "number" ? trellis.task_count : (idx && Array.isArray(idx.tasks) ? idx.tasks.length : "unknown");
      el.textContent = "Trellis 只读索引 [redacted] · spec_count: " + sc + " · task_count: " + tc;
      return;
    }
    var specs = idx && Array.isArray(idx.specs) ? idx.specs : [];
    var tasks = idx && Array.isArray(idx.tasks) ? idx.tasks : [];
    var taskFiles = idx && Array.isArray(idx.task_files) ? idx.task_files : [];
    var fallbackItems = trellis && Array.isArray(trellis.indexed_files) ? trellis.indexed_files : (Array.isArray(data.trellis_index) ? data.trellis_index : []);
    if (specs.length === 0 && tasks.length === 0 && fallbackItems.length === 0) {
      el.textContent = "暂无 .trellis/spec/ 或 .trellis/tasks/ 只读索引条目。";
      return;
    }
    var lines = [];
    if (specs.length > 0) {
      lines.push("spec/ (" + specs.length + "):");
      specs.forEach(function (item) {
        var path = item && item.path ? String(item.path) : "unknown";
        var sha = item && item.sha256 ? String(item.sha256) : "unknown";
        lines.push("  - " + path + " · sha256: " + sha);
      });
    }
    if (tasks.length > 0) {
      lines.push("tasks/ (" + tasks.length + "):");
      tasks.forEach(function (task) {
        var name = task && task.task_name ? String(task.task_name) : (task && task.task_id ? String(task.task_id) : "unknown");
        var prdPath = ".trellis/tasks/" + name + "/prd.md";
        var implPath = ".trellis/tasks/" + name + "/implement.jsonl";
        var prdSha = "unknown";
        var implSha = "unknown";
        taskFiles.forEach(function (ref) {
          if (ref && ref.path === prdPath && ref.sha256) { prdSha = String(ref.sha256); }
          if (ref && ref.path === implPath && ref.sha256) { implSha = String(ref.sha256); }
        });
        var prdLabel = task && task.has_prd !== true ? "missing" : prdSha;
        var implLabel = task && task.has_implement_jsonl !== true ? "missing" : implSha;
        lines.push("  - tasks/" + name + " · prd.md sha256: " + prdLabel + " · implement.jsonl sha256: " + implLabel);
      });
    }
    if (specs.length === 0 && tasks.length === 0) {
      fallbackItems.forEach(function (item) {
        var path = item && item.path ? String(item.path) : String(item || "");
        var sha = item && item.sha256 ? String(item.sha256) : "unknown";
        lines.push("  - " + path + " · sha256: " + sha);
      });
    }
    el.textContent = lines.join("\n");
  }

  function formatLessonCounts(counts) {
    if (!counts || typeof counts !== "object" || Array.isArray(counts)) { return "unknown"; }
    var states = ["observation", "draft", "verified", "active", "retired", "superseded"];
    var parts = [];
    states.forEach(function (name) {
      if (typeof counts[name] === "number" && isFinite(counts[name])) {
        parts.push(name + ": " + counts[name]);
      }
    });
    return parts.length > 0 ? parts.join(" · ") : "unknown";
  }

  function formatBudgetAmount(value) {
    if (!isPlainFiniteNumber(value) || value < 0) { return "unknown"; }
    var text = String(value);
    if (text.indexOf(".") === -1 && text.indexOf("e") === -1 && text.indexOf("E") === -1) {
      text += ".0";
    }
    return text;
  }

  function isBootstrapCorruptPayload(data) {
    if (!data || typeof data !== "object") { return false; }
    return data.ledger_corrupt === true || data.status === "ledger_corrupt" ||
      data.code === "bootstrap_ledger_corrupt";
  }

  function resetBootstrapProjectState() {
    state.bootstrapActiveTrial = null;
    state.bootstrapReqSeq += 1;
    state.bootstrapActionSeq += 1;
    var trialInput = byId("bootstrap-rollback-trial-id");
    var reasonInput = byId("bootstrap-rollback-reason");
    if (trialInput) { trialInput.value = ""; }
    if (reasonInput) { reasonInput.value = ""; }
    setText("bootstrap-observation-count", "unknown");
    setText("bootstrap-lesson-counts", "unknown");
    setText("bootstrap-holdout-count", "unknown / unknown");
    setText("bootstrap-pending-evidence", "unknown");
    setText("bootstrap-active-trial-status", "none");
    setText("bootstrap-trial-samples", "unknown / unknown");
    setText("bootstrap-trial-budget", "unknown (cost_coverage=unknown)");
    var alertEl = byId("bootstrap-ledger-alert");
    if (alertEl) {
      alertEl.hidden = true;
      alertEl.textContent = "";
    }
    setFeedback("bootstrap-feedback", "", "info");
  }

  function renderBootstrapStatus(payload) {
    var data = payload && typeof payload === "object" ? payload : {};
    if (data.viewer === true || data.redacted === true) {
      state.role = "viewer";
      state.viewer = true;
      applyRoleGuards();
    }
    var ev = data.bootstrap_eval && typeof data.bootstrap_eval === "object" ? data.bootstrap_eval : null;
    if (ev && (ev.viewer === true || ev.redacted === true)) {
      state.role = "viewer";
      state.viewer = true;
      applyRoleGuards();
    }
    var alertEl = byId("bootstrap-ledger-alert");
    var corrupt = Boolean(
      data.ledger_corrupt === true ||
      data.status === "ledger_corrupt" ||
      data.code === "bootstrap_ledger_corrupt" ||
      (ev && (ev.ledger_corrupt === true || ev.status === "ledger_corrupt"))
    );
    if (alertEl) {
      if (corrupt) {
        alertEl.hidden = false;
        alertEl.textContent = "ledger_corrupt：自举评估账本损坏，相关状态保持 unknown（fail-closed）。";
      } else {
        alertEl.hidden = true;
        alertEl.textContent = "";
      }
    }
    if (!ev) {
      state.bootstrapActiveTrial = null;
      setText("bootstrap-observation-count", "unknown");
      setText("bootstrap-lesson-counts", "unknown");
      setText("bootstrap-holdout-count", "unknown / unknown");
      setText("bootstrap-pending-evidence", "unknown");
      setText("bootstrap-active-trial-status", "none");
      setText("bootstrap-trial-samples", "unknown / unknown");
      setText("bootstrap-trial-budget", "unknown (cost_coverage=unknown)");
      syncBootstrapOwnerControls();
      return;
    }
    var summary = ev.summary && typeof ev.summary === "object" ? ev.summary : ev;
    var activeTrial = summary.active_trial && typeof summary.active_trial === "object" ? summary.active_trial : null;
    if (!activeTrial && ev.active_trial && typeof ev.active_trial === "object") { activeTrial = ev.active_trial; }
    state.bootstrapActiveTrial = activeTrial;
    var obs = summary.observation_count !== undefined ? summary.observation_count : ev.observation_count;
    var lessonCounts = summary.lesson_counts !== undefined ? summary.lesson_counts : ev.lesson_counts;
    var promoted = summary.holdout_promoted_count !== undefined ? summary.holdout_promoted_count : ev.promoted_eval_count;
    var totalEvals = summary.holdout_eval_count !== undefined ? summary.holdout_eval_count : ev.holdout_eval_count;
    var pending = summary.has_pending_evidence !== undefined ? summary.has_pending_evidence : ev.has_pending_evidence;
    var trialStatus = activeTrial && activeTrial.status ? String(activeTrial.status) : (ev.active_trial_status ? String(ev.active_trial_status) : "none");
    var samplesUsed = activeTrial && isPlainFiniteNumber(activeTrial.samples_used) ? String(activeTrial.samples_used) : (isPlainFiniteNumber(ev.active_trial_samples_used) ? String(ev.active_trial_samples_used) : "unknown");
    var samplesMax = activeTrial && isPlainFiniteNumber(activeTrial.max_samples) ? String(activeTrial.max_samples) : (isPlainFiniteNumber(ev.active_trial_max_samples) ? String(ev.active_trial_max_samples) : "unknown");
    var isViewerView = state.viewer || data.viewer === true || data.redacted === true || ev.redacted === true || ev.viewer === true;
    var coverage = (ev.cost_coverage_status === "known" || summary.cost_coverage_status === "known") ? "known" : "unknown";
    var budgetText = "unknown";
    if (!isViewerView && activeTrial &&
        isPlainFiniteNumber(activeTrial.budget_used) &&
        isPlainFiniteNumber(activeTrial.budget_cap) &&
        activeTrial.budget_used >= 0 && activeTrial.budget_cap > 0) {
      budgetText = formatBudgetAmount(activeTrial.budget_used) + " / " + formatBudgetAmount(activeTrial.budget_cap) + " USD";
    }
    setText("bootstrap-observation-count", formatCountValue(obs));
    setText("bootstrap-lesson-counts", formatLessonCounts(lessonCounts));
    setText("bootstrap-holdout-count", formatCountValue(promoted) + " / " + formatCountValue(totalEvals));
    setText("bootstrap-pending-evidence", formatBoolFlag(pending));
    setText("bootstrap-active-trial-status", trialStatus);
    setText("bootstrap-trial-samples", samplesUsed + " / " + samplesMax);
    setText("bootstrap-trial-budget", budgetText + " (cost_coverage=" + coverage + ")");
    syncBootstrapOwnerControls();
  }

  function loadBootstrapStatus(projectId) {
    var myAuthEpoch = state.authEpoch;
    var requestedProjectId = String(projectId == null ? state.projectId : projectId);
    var seq = ++state.bootstrapReqSeq;
    var url = "/api/v1/bootstrap/status?project_id=" + encodeURIComponent(requestedProjectId);
    return requestJson(url, {
      method: "GET",
      credentials: "same-origin",
      headers: buildHeaders(false, null)
    }).then(function (res) {
      if (myAuthEpoch !== state.authEpoch || seq !== state.bootstrapReqSeq || requestedProjectId !== String(state.projectId || "")) {
        return;
      }
      if (!res.ok) {
        if (isBootstrapCorruptPayload(res.data)) {
          renderBootstrapStatus(res.data);
          setFeedback("bootstrap-feedback", "自举状态加载失败 (HTTP " + res.status + "): " + String(res.data.code || res.data.status || "ledger_corrupt"), "error");
          return;
        }
        renderBootstrapStatus({ status: "error", bootstrap_eval: null });
        setFeedback("bootstrap-feedback", "自举状态加载失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
        return;
      }
      renderBootstrapStatus(res.data);
    }).catch(function (err) {
      if (myAuthEpoch !== state.authEpoch || seq !== state.bootstrapReqSeq || requestedProjectId !== String(state.projectId || "") || isAbort(err)) { return; }
      renderBootstrapStatus({});
      setFeedback("bootstrap-feedback", "自举状态加载异常：" + (err && err.message ? err.message : String(err)), "error");
    });
  }

  function isStaleBootstrapAction(actionSeq, requestedProjectId) {
    return actionSeq !== state.bootstrapActionSeq ||
      requestedProjectId !== String(state.projectId || "");
  }

  function handleBootstrapIngest() {
    if (!isOwnerAllowed()) {
      setFeedback("bootstrap-feedback", "仅 owner 可执行观测归集。", "error");
      return;
    }
    var actionSeq = ++state.bootstrapActionSeq;
    var requestedProjectId = String(state.projectId || "");
    setFeedback("bootstrap-feedback", "正在归集运行时观测…", "info");
    postJson("/api/v1/bootstrap/ingest", { project_id: requestedProjectId }, null, newCtrl("bootstrapCtrl")).then(function (res) {
      if (isStaleBootstrapAction(actionSeq, requestedProjectId)) { return; }
      if (!res.ok) {
        setFeedback("bootstrap-feedback", "归集失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
        return;
      }
      setFeedback("bootstrap-feedback", "观测归集完成：added=" + formatCountValue(res.data.added) + " · skipped=" + formatCountValue(res.data.skipped_duplicates), "ok");
      return loadBootstrapStatus(requestedProjectId);
    }).catch(function (err) {
      if (isAbort(err)) { return; }
      if (isStaleBootstrapAction(actionSeq, requestedProjectId)) { return; }
      setFeedback("bootstrap-feedback", "归集异常：" + (err && err.message ? err.message : String(err)), "error");
    });
  }

  function handleBootstrapL2Rollback() {
    if (!isOwnerAllowed()) {
      setFeedback("bootstrap-feedback", "仅 owner 可执行 L2 试用回退。", "error");
      return;
    }
    var trialInput = byId("bootstrap-rollback-trial-id");
    var reasonInput = byId("bootstrap-rollback-reason");
    var trialId = trialInput ? trialInput.value.trim() : "";
    var reason = reasonInput ? reasonInput.value.trim() : "";
    if (!trialId) {
      setFeedback("bootstrap-feedback", "请填写待回退的 trial_id。", "error");
      return;
    }
    if (!reason) { reason = "manual_dashboard_rollback"; }
    var actionSeq = ++state.bootstrapActionSeq;
    var requestedProjectId = String(state.projectId || "");
    postJson("/api/v1/bootstrap/l2-rollback", { project_id: requestedProjectId, trial_id: trialId, reason: reason }, null, newCtrl("bootstrapCtrl")).then(function (res) {
      if (isStaleBootstrapAction(actionSeq, requestedProjectId)) { return; }
      if (!res.ok) {
        setFeedback("bootstrap-feedback", "回退失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
        return;
      }
      setFeedback("bootstrap-feedback", "已回退 L2 试用 " + trialId + "，未来派发已恢复基线快照。", "ok");
      return loadBootstrapStatus(requestedProjectId);
    }).catch(function (err) {
      if (isAbort(err)) { return; }
      if (isStaleBootstrapAction(actionSeq, requestedProjectId)) { return; }
      setFeedback("bootstrap-feedback", "回退异常：" + (err && err.message ? err.message : String(err)), "error");
    });
  }
"""

_PLUGINS_JS_GC_AND_INIT = r"""
  function handleGcDryRun() {
    var myAuthEpoch = state.authEpoch;
    if (!isOperatorAllowed()) {
      setFeedback("gc-feedback", "viewer 只读视图不可生成 GC Dry-Run 计划。", "error");
      return;
    }
    var gcSeq = ++state.gcSeq;
    var reqPid = state.projectId;
    state.planDigest = "";
    state.planProjectId = "";
    syncApplyButton();
    setText("gc-plan-digest", "planning…");
    setFeedback("gc-feedback", "正在生成只读 GC Dry-Run 计划…", "info");
    var payload = { project: reqPid, project_id: reqPid };
    postJson("/api/v1/gc/plan", payload, null, newCtrl("gcCtrl")).then(function (res) {
      if (myAuthEpoch !== state.authEpoch || gcSeq !== state.gcSeq || reqPid !== state.projectId) { return; }
      if (!res.ok) {
        if (res.status === 401 || res.status === 403) {
          state.role = "viewer"; state.viewer = true; state.projectSha = null;
          applyRoleGuards(); state.reqSeq += 1;
          resetObservabilityState("权限失效或已降级 (HTTP " + res.status + ")，已清空敏感观测明细。");
          setFeedback("gc-feedback", "权限失效，已切换为 viewer 并清空敏感观测明细。", "error");
          return;
        }
        setText("gc-plan-digest", "none");
        syncApplyButton();
        setFeedback("gc-feedback", "Dry-Run 失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
        return;
      }
      var digest = typeof res.data.plan_digest === "string" ? res.data.plan_digest.trim() : "";
      var candidates = Array.isArray(res.data.candidates) ? res.data.candidates : (Array.isArray(res.data.gc_candidates) ? res.data.gc_candidates : []);
      setText("gc-plan-digest", digest || "missing");
      var listEl = byId("gc-plan-candidates");
      if (listEl) {
        listEl.innerHTML = candidates.map(function (item) {
          var path = item && item.path ? item.path : (item && item.id ? item.id : String(item || ""));
          var size = item && typeof item.bytes === "number" ? " (" + esc(formatBytes(item.bytes)) + ")" : "";
          return "<li><code>" + esc(path) + "</code>" + size + "</li>";
        }).join("");
      }
      if (digest) {
        state.planDigest = digest;
        state.planProjectId = reqPid;
        syncApplyButton();
        setFeedback("gc-feedback", "Dry-Run 已封存 plan_digest；确认候选列表无误后可点击 Step 2 执行 GC Apply。", "ok");
      } else {
        syncApplyButton();
        setFeedback("gc-feedback", "后端未返回有效 plan_digest，Step 2 保持禁用。", "error");
      }
    }).catch(function (err) {
      if (myAuthEpoch !== state.authEpoch || gcSeq !== state.gcSeq || reqPid !== state.projectId || isAbort(err)) { return; }
      setText("gc-plan-digest", "none");
      syncApplyButton();
      setFeedback("gc-feedback", "Dry-Run 异常：" + (err && err.message ? err.message : String(err)), "error");
    });
  }

  function handleGcApply() {
    var myAuthEpoch = state.authEpoch;
    if (!isOwnerAllowed() || !Boolean(state.planDigest) || state.planProjectId !== state.projectId) {
      syncApplyButton();
      setFeedback("gc-feedback", "缺少有效 plan_digest 或无 owner 权限，已阻止 GC Apply。", "error");
      return;
    }
    var digestToApply = state.planDigest;
    var gcSeq = ++state.gcSeq;
    var reqPid = state.projectId;
    var applyBtn = byId("btn-gc-apply");
    if (applyBtn) { applyBtn.disabled = true; }
    setFeedback("gc-feedback", "正在执行 GC Apply…", "info");
    var payload = { plan_digest: digestToApply, project: reqPid, project_id: reqPid };
    postJson("/api/v1/gc/apply", payload, null, newCtrl("gcCtrl")).then(function (res) {
      if (myAuthEpoch !== state.authEpoch || gcSeq !== state.gcSeq || reqPid !== state.projectId) { return; }
      state.planDigest = "";
      state.planProjectId = "";
      syncApplyButton();
      if (!res.ok) {
        if (res.status === 401 || res.status === 403) {
          state.role = "viewer"; state.viewer = true; state.projectSha = null;
          applyRoleGuards(); state.reqSeq += 1;
          resetObservabilityState("权限失效或已降级 (HTTP " + res.status + ")，已清空敏感观测明细。");
          setFeedback("gc-feedback", "权限失效，已切换为 viewer 并清空敏感观测明细。", "error");
          return;
        }
        setText("gc-plan-digest", "none");
        setFeedback("gc-feedback", "GC Apply 失败 (HTTP " + res.status + "): " + extractError(res.data) + "；请重新执行 Dry-Run。", "error");
        return;
      }
      setText("gc-plan-digest", "applied");
      var reclaimed = formatBytes(res.data.freed_bytes != null ? res.data.freed_bytes : res.data.reclaimed_bytes);
      setFeedback("gc-feedback", "GC Apply 完成，已回收：" + reclaimed + "。", "ok");
      reload(state.projectId);
    }).catch(function (err) {
      if (myAuthEpoch !== state.authEpoch || gcSeq !== state.gcSeq || reqPid !== state.projectId) { return; }
      if (isAbort(err)) { return; }
      state.planDigest = "";
      state.planProjectId = "";
      syncApplyButton();
      setFeedback("gc-feedback", "GC Apply 异常：" + (err && err.message ? err.message : String(err)), "error");
    });
  }

  function reload(projectId) {
    var myAuthEpoch = state.authEpoch;
    state.gcSeq += 1;
    state.planDigest = "";
    state.planProjectId = "";
    setText("gc-plan-digest", "none");
    var gcPlanList = byId("gc-plan-candidates");
    if (gcPlanList) { gcPlanList.innerHTML = ""; }
    setFeedback("gc-feedback", "", "info");
    syncApplyButton();
    state.role = "viewer";
    state.viewer = true;
    state.projectSha = null;
    applyRoleGuards();
    if (state.viewer === true && state.lastObservabilityRedacted !== true) {
      resetObservabilityState("正在刷新只读视图…");
    }
    if (typeof projectId === "string" && projectId !== state.projectId) {
      state.projectId = projectId;
      state.planDigest = "";
      setText("gc-plan-digest", "none");
      syncApplyButton();
      resetObservabilityState("加载中…");
      resetBootstrapProjectState();
    }
    var card = byId("plugins-management-card");
    if (!state.projectId && card && card.getAttribute("data-project-id")) {
      state.projectId = card.getAttribute("data-project-id") || "";
    }
    var seq = ++state.reqSeq;
    var ctrl = newCtrl("controller");
    var url = "/api/v1/plugins?project=" + encodeURIComponent(state.projectId);
    setFeedback("plugins-feedback", "正在加载插件与状态健康信息…", "info");
    return requestJson(url, {
      method: "GET",
      credentials: "same-origin",
      headers: buildHeaders(false, null),
      signal: ctrl ? ctrl.signal : undefined
    }).then(function (res) {
      if (myAuthEpoch !== state.authEpoch || seq !== state.reqSeq) { return; }
      if (!res.ok) {
        state.role = "viewer";
        state.viewer = true;
        applyRoleGuards();
        resetObservabilityState("不可用 / unknown");
        setFeedback("plugins-feedback", "加载失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
        return;
      }
      var etag = res.headers && typeof res.headers.get === "function" ? res.headers.get("ETag") : "";
      renderAccessState(res.data);
      renderPlugins(res.data, etag);
      renderCostPlaceholder(res.data);
      renderPoolQuotas(res.data);
      renderRosterDriftAlerts(res.data);
      renderGcHealth(res.data);
      setFeedback("plugins-feedback", "已同步插件、预留成本槽位与状态健康信息。", "ok");
      return loadBootstrapStatus(state.projectId);
    }).catch(function (err) {
      if (myAuthEpoch !== state.authEpoch || seq !== state.reqSeq || isAbort(err)) { return; }
      state.role = "viewer";
      state.viewer = true;
      applyRoleGuards();
      resetObservabilityState("不可用 / unknown");
      setFeedback("plugins-feedback", "加载异常：" + (err && err.message ? err.message : String(err)), "error");
    });
  }

  function bindEvents() {
    if (state.bound) { return; }
    if (!byId("plugins-management-card") && !byId("remote-import-card") && !byId("gc-and-cost-card") && !byId("bootstrap-eval-card")) { return; }
    state.bound = true;
    function handleAuthStateChange(evt) {
      if (evt && evt.type === "storage" && evt.key &&
          !/auth|token|session|role|pair|cookie/i.test(String(evt.key))) return;
      var headers = buildHeaders(false);
      var isLogout = Boolean(evt && (evt.type === "coop:logout" ||
        (evt.type === "coop:devices-changed" && !headers["X-Synodx-Session-Token"] && !headers.Authorization)));
      state.authEpoch += 1;
      state.reqSeq += 1;
      state.gcSeq += 1;
      state.bootstrapReqSeq += 1;
      ["controller", "pluginCtrl", "inspectCtrl", "importCtrl", "gcCtrl", "bootstrapCtrl"].forEach(function (key) {
        var ctrl = state[key];
        if (ctrl && typeof ctrl.abort === "function") { try { ctrl.abort(); } catch (_err) {} }
        state[key] = null;
      });
      state.role = "viewer"; state.viewer = true; state.projectSha = null;
      applyRoleGuards();
      resetObservabilityState("身份状态已变化，已清空敏感观测明细。");
      resetBootstrapProjectState();
      if (!isLogout && state.projectId) reload(state.projectId);
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("coop:logout", handleAuthStateChange);
      window.addEventListener("coop:auth-changed", handleAuthStateChange);
      window.addEventListener("coop:paired", handleAuthStateChange);
      window.addEventListener("coop:devices-changed", handleAuthStateChange);
      window.addEventListener("storage", handleAuthStateChange);
      var cleanupDevicesListener = function () {
        if (typeof window.removeEventListener === "function") {
          window.removeEventListener("coop:devices-changed", handleAuthStateChange);
        }
      };
      if (window.__coopCore && typeof window.__coopCore.registerCleanup === "function") {
        window.__coopCore.registerCleanup(cleanupDevicesListener);
      } else window.addEventListener("pagehide", cleanupDevicesListener);
    }
    var refreshBtn = byId("btn-refresh-plugins");
    var toggleBtn = byId("btn-toggle-trellis-plugin");
    var inspectBtn = byId("btn-inspect-project");
    var importBtn = byId("btn-import-remote");
    var dryRunBtn = byId("btn-gc-dry-run");
    var applyBtn = byId("btn-gc-apply");
    var bootstrapIngestBtn = byId("btn-bootstrap-ingest");
    var bootstrapRollbackBtn = byId("btn-bootstrap-l2-rollback");
    if (refreshBtn) { refreshBtn.addEventListener("click", function () { reload(state.projectId); }); }
    if (toggleBtn) { toggleBtn.addEventListener("click", handleToggleTrellis); }
    if (inspectBtn) { inspectBtn.addEventListener("click", handleInspect); }
    if (importBtn) { importBtn.addEventListener("click", handleImportRemote); }
    if (dryRunBtn) { dryRunBtn.addEventListener("click", handleGcDryRun); }
    if (applyBtn) { applyBtn.addEventListener("click", handleGcApply); }
    if (bootstrapIngestBtn) { bootstrapIngestBtn.addEventListener("click", handleBootstrapIngest); }
    if (bootstrapRollbackBtn) { bootstrapRollbackBtn.addEventListener("click", handleBootstrapL2Rollback); }
  }

  window.__coopPluginsImportUI = { reload: reload };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();
"""


def get_plugins_ui_css() -> str:
    """Return the shared style block for all four settings cards."""
    return _PLUGINS_STYLE


def render_plugins_card_html() -> str:
    """Return the standalone plugins management card markup."""
    return _PLUGINS_CARD_HTML


def render_remote_import_card_html() -> str:
    """Return the standalone remote import / local inspect card markup."""
    return _REMOTE_IMPORT_HTML


def render_gc_and_cost_card_html() -> str:
    """Return the standalone cost placeholder and GC reclamation card markup."""
    return _GC_COST_HTML


def render_bootstrap_eval_card_html() -> str:
    """Return the standalone bootstrap evaluation card markup."""
    return _BOOTSTRAP_EVAL_HTML


def render_plugins_and_import_html() -> str:
    """Compatibility aggregator for Settings groups 3, 4, 5, and 6 cards."""
    return (
        get_plugins_ui_css()
        + "<div class=\"coop-b4a-stack\">"
        + render_plugins_card_html()
        + render_remote_import_card_html()
        + render_gc_and_cost_card_html()
        + render_bootstrap_eval_card_html()
        + "</div>"
    )


def get_plugins_and_import_client_js() -> str:
    """Return self-contained client JS for window.__coopPluginsImportUI."""
    return (
        _PLUGINS_JS_CORE
        + _PLUGINS_JS_PLUGINS
        + _PLUGINS_JS_IMPORT
        + _PLUGINS_JS_BOOTSTRAP
        + _PLUGINS_JS_GC_AND_INIT
    )
