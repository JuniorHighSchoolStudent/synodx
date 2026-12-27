"""Layer 6 pure HTML/JS UI module for Scheduler App Control."""

_SCHEDULER_APP_STYLE = """
<style>
  #scheduler-app-control-card { border: 1px solid var(--border); border-radius: 10px; padding: 16px; background: var(--surface); color: var(--ink); }
  #scheduler-app-control-card .sched-header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 12px; }
  #scheduler-app-control-card .sched-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 12px; }
  #scheduler-app-control-card .sched-section { border: 1px solid var(--border); border-radius: 8px; padding: 12px; background: var(--surface-subtle); }
  #scheduler-app-control-card .sched-section h4 { margin: 0 0 8px 0; font-size: 14px; }
  #scheduler-app-control-card .sched-kv { display: grid; grid-template-columns: auto 1fr; gap: 4px 10px; font-size: 13px; margin: 6px 0; }
  #scheduler-app-control-card .sched-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
  #scheduler-app-control-card .sched-badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid transparent; }
  #scheduler-app-control-card .sched-badge-warn { background: var(--status-warn-bg); color: var(--status-warn); border-color: var(--status-warn); }
  #scheduler-app-control-card .sched-badge-neutral { background: var(--surface-subtle); color: var(--muted); border-color: var(--border); }
  #scheduler-app-control-card .sched-badge-ok { background: var(--status-ok-bg); color: var(--status-ok); border-color: var(--status-ok); }
  #scheduler-app-control-card .sched-badge-err { background: var(--status-err-bg); color: var(--status-err); border-color: var(--status-err); }
  #scheduler-app-control-card .sched-note { font-size: 12px; color: var(--muted); margin: 6px 0 0 0; line-height: 1.45; }
  #scheduler-app-control-card .sched-input, #scheduler-app-control-card .sched-textarea { width: 100%; box-sizing: border-box; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 6px; margin-top: 4px; background: var(--surface); color: var(--ink); }
  #scheduler-app-control-card .sched-states-strip { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; font-size: 11px; }
  #scheduler-app-control-card .sched-states-strip span { padding: 1px 6px; border-radius: 4px; border: 1px solid var(--border); background: var(--surface); }
  #scheduler-app-control-card .sched-feedback { font-size: 12px; margin-top: 8px; min-height: 18px; padding: 6px 10px; border-radius: 6px; }
  #scheduler-app-control-card .sched-feedback-ok { color: var(--status-ok); background: var(--status-ok-bg); }
  #scheduler-app-control-card .sched-feedback-err { color: var(--status-err); background: var(--status-err-bg); }
  #scheduler-app-control-card .sched-feedback-info { color: var(--ink); background: var(--surface-subtle); }
  #scheduler-app-control-card .sched-feedback-warn { color: var(--status-warn); background: var(--status-warn-bg); }
  #scheduler-app-control-card .sched-viewer-note { margin-bottom: 10px; padding: 6px 10px; border-radius: 6px; background: var(--status-warn-bg); border: 1px solid var(--status-warn); color: var(--status-warn); font-size: 12px; }
  #scheduler-app-control-card .sched-list { margin: 6px 0 0 0; padding-left: 18px; font-size: 12px; }
  #scheduler-app-control-card code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
</style>
"""

_SCHEDULER_APP_HTML_BODY = """
<section id="scheduler-app-control-card" data-component="scheduler-app-control" aria-label="Scheduler App 控制台">
  <div class="sched-header">
    <div>
      <h3 style="margin:0;font-size:16px;">Scheduler App 控制台（四项权威事实分离）</h3>
      <p class="sched-note">严格区分调度枢纽运行态、生效路由配置、7 态执行器租约，以及未接入运行时的 SCHEDULER 绑定声明。</p>
    </div>
    <div class="sched-actions">
      <button type="button" id="sched-app-pause-btn">暂停项目 (Pause)</button>
      <button type="button" id="sched-app-resume-btn">恢复项目 (Resume)</button>
      <button type="button" id="sched-app-refresh-btn">刷新状态</button>
    </div>
  </div>
  <div id="sched-app-viewer-note" class="sched-viewer-note" hidden></div>
  <div class="sched-grid">
    <article id="sched-app-hub-status" class="sched-section">
      <h4>1. 调度枢纽（UnifiedSchedulerHub）</h4>
      <div class="sched-kv">
        <span>枢纽状态</span><strong id="sched-app-hub-running">unknown</strong>
        <span>项目模式</span><strong id="sched-app-project-mode">unknown</strong>
        <span>当前 Turn</span><code id="sched-app-active-turn">none</code>
        <span>排队 Turn</span><strong id="sched-app-queued-turns">unknown</strong>
        <span>执行中 Attempt</span><strong id="sched-app-inflight-attempts">unknown</strong>
        <span>派发控制态</span><code id="sched-app-dispatch-state">unknown</code>
      </div>
      <div class="sched-states-strip" aria-label="项目调度模式枚举">
        <span>active</span><span>paused</span><span>observe</span>
      </div>
      <ul id="sched-app-queued-list" class="sched-list"></ul>
      <p class="sched-note">暂停与恢复通过 <code>POST /api/v1/intents</code> 提交 <code>set_dispatch_control</code>；派发控制态独立来自 inbox / snapshot，绝不与项目模式或执行模式混同。</p>
    </article>
    <article id="sched-app-routing-truth" class="sched-section">
      <h4>2. 当前生效执行选路</h4>
      <div class="sched-kv">
        <span>default_preferred_pool</span><code id="sched-app-default-pool-display">unknown</code>
        <span>pool_preferred_models</span><code id="sched-app-pool-models-display">{}</code>
        <span>CAS 版本</span><code id="sched-app-routing-version">none</code>
      </div>
      <label class="sched-note" for="sched-app-default-pool">scheduler_routing.default_preferred_pool</label>
      <input type="text" id="sched-app-default-pool" class="sched-input" placeholder="例如: pool-primary" />
      <label class="sched-note" for="sched-app-pool-models">pool_preferred_models（只读投影 · 请在「模型源池与能力」主视编辑）</label>
      <textarea id="sched-app-pool-models" class="sched-textarea" rows="4" readonly aria-readonly="true" placeholder="{}"></textarea>
      <div class="sched-actions">
        <button type="button" id="sched-app-save-routing">CAS 保存生效选路</button>
        <button type="button" id="sched-app-jump-pools" data-settings-jump-target="cfg-models">前往「模型源池与能力」编辑</button>
      </div>
      <p class="sched-note">唯一运行时生效选路真源，通过 <code>POST /api/v1/config/apply</code> 以 <code>expected_sha256</code> 执行 CAS 保存 <code>scheduler_routing.default_preferred_pool</code>；<code>pool_preferred_models</code> 请在「模型源池与能力」编辑。</p>
    </article>
    <article id="sched-app-lease-truth" class="sched-section">
      <h4>3. 运行中执行器与租约（7 态）</h4>
      <div class="sched-kv">
        <span>租约状态</span><span><span id="sched-app-lease-badge" class="sched-badge sched-badge-neutral" data-lease-state="disabled">disabled</span></span>
        <span>Ready 执行器</span><strong id="sched-app-executors-ready">unknown</strong>
        <span>Blocked 执行器</span><strong id="sched-app-executors-blocked">unknown</strong>
      </div>
      <p id="sched-app-lease-note" class="sched-note">disabled：Dashboard 默认未启用跨进程租约核验；不会伪装为 active_verified。</p>
      <div class="sched-states-strip" aria-label="7 态租约枚举">
        <span>disabled</span><span>unsupported</span><span>unknown</span><span>active_verified</span><span>expired</span><span>released</span><span>epoch_diverged_stale</span>
      </div>
      <ul id="sched-app-executor-list" class="sched-list"></ul>
    </article>
    <article id="sched-app-binding-truth" class="sched-section">
      <h4>4. <code>role_model_bindings["SCHEDULER"]</code> 诚实声明</h4>
      <div style="margin-bottom:6px;">
        <span id="sched-app-binding-badge" class="sched-badge sched-badge-warn" data-binding-state="policy_only">仅配置保存 · 运行时未接入</span>
      </div>
      <div class="sched-kv">
        <span>当前保存值</span><code id="sched-app-binding-value">未配置</code>
      </div>
      <p id="sched-app-binding-note" class="sched-note">仅配置保存 · 运行时未接入；不会覆盖 <code>scheduler_routing.default_preferred_pool</code> 或 <code>pool_preferred_models</code>。</p>
    </article>
  </div>
  <div id="sched-app-feedback" class="sched-feedback sched-feedback-info" role="status" aria-live="polite"></div>
</section>
"""

_SCHEDULER_APP_JS_CORE = r"""
(function () {
  "use strict";

  var LEASE_STATES = [
    "disabled", "unsupported", "unknown", "active_verified",
    "expired", "released", "epoch_diverged_stale"
  ];
  var LEASE_NOTES = {
    disabled: "disabled：Dashboard 默认未启用跨进程租约核验；不会伪装为 active_verified。",
    unsupported: "unsupported：当前执行器环境不支持租约核验。",
    unknown: "unknown：后端未返回可确认的租约状态，按未知如实展示。",
    active_verified: "active_verified：执行器租约有效且已通过核验。",
    expired: "expired：执行器租约已过期，需要重新确认所有权。",
    released: "released：执行器租约已正常释放。",
    epoch_diverged_stale: "epoch_diverged_stale：租约纪元分叉且已陈旧，禁止视为活跃所有权。"
  };

  var state = {
    projectId: "",
    reqSeq: 0,
    actionSeq: 0,
    controller: null,
    projectSha: null,
    hasProjectSha: false,
    projectShaProjectId: "",
    loaded: false,
    loadedProjectId: "",
    dirty: false,
    dirtyPool: false,
    dirtyModels: false,
    basePoolModels: {},
    draftBasePoolModels: null,
    conflictPending: {},
    rejectedShaByProject: {},
    pendingSnapshots: {},
    viewer: true,
    bound: false,
    projectMode: "unknown",
    dispatchState: "unknown",
    hubRunning: false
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

  function setFeedback(msg, level) {
    var el = byId("sched-app-feedback");
    if (!el) { return; }
    var kind = level === "error" ? "err" : (level === "ok" ? "ok" : (level === "warn" ? "warn" : "info"));
    el.textContent = String(msg || "");
    el.className = "sched-feedback sched-feedback-" + kind;
  }

  function extractError(data) {
    if (!data || typeof data !== "object") { return "请求失败"; }
    return String(data.error || data.detail || data.message || data.raw || "请求失败");
  }

  function storageGet(key) {
    try {
      if (typeof localStorage !== "undefined" && localStorage) {
        var local = localStorage.getItem(key);
        if (local) { return String(local).trim(); }
      }
    } catch (_err) { /* storage may be blocked */ }
    try {
      if (typeof sessionStorage !== "undefined" && sessionStorage) {
        var session = sessionStorage.getItem(key);
        if (session) { return String(session).trim(); }
      }
    } catch (_ignored) { /* storage may be blocked */ }
    return "";
  }

  function authHeaders(opts) {
    var options = opts || {};
    var core = (typeof window !== "undefined") ? window.__coopCore : null;
    if (core && typeof core.authHeaders === "function") {
      return core.authHeaders(options);
    }
    var headers = { Accept: "application/json" };
    if (options.json) { headers["Content-Type"] = "application/json"; }
    if (options.ifMatch) { headers["If-Match"] = String(options.ifMatch); }
    var session = "";
    var meta = document.querySelector('meta[name="coop-session-token"]');
    if (meta && meta.content) { session = String(meta.content).trim(); }
    if (!session && window.coop_session_token) { session = String(window.coop_session_token).trim(); }
    if (!session) { session = storageGet("coop_session_token"); }
    var device = storageGet("synodx_device_token");
    if (session) { headers["X-Synodx-Session-Token"] = session; }
    if (device) { headers["Authorization"] = "Bearer " + device; }
    return headers;
  }

  function requestJson(url, opts) {
    var options = opts || {};
    var fetchOptions = {
      method: options.method || "GET",
      credentials: "same-origin",
      headers: authHeaders({
        json: options.body !== undefined && options.body !== null,
        ifMatch: options.ifMatch
      })
    };
    if (options.body !== undefined && options.body !== null) {
      fetchOptions.body = JSON.stringify(options.body);
    }
    if (options.signal) { fetchOptions.signal = options.signal; }
    return fetch(url, fetchOptions).then(function (resp) {
      return resp.text().then(function (text) {
        var data = null;
        if (text) {
          try { data = JSON.parse(text); } catch (_err) { data = { raw: text }; }
        }
        return { ok: Boolean(resp.ok), status: resp.status, headers: resp.headers, data: data, aborted: false, stale: false };
      });
    });
  }

  function normalizeLeaseState(rawState, leaseObj) {
    var s = rawState == null ? "" : String(rawState).trim();
    if (LEASE_STATES.indexOf(s) !== -1) { return s; }
    if (leaseObj && leaseObj.enabled === false) { return "disabled"; }
    return "unknown";
  }

  function leaseBadgeClass(leaseState) {
    if (leaseState === "active_verified") { return "sched-badge sched-badge-ok"; }
    if (leaseState === "expired" || leaseState === "epoch_diverged_stale") { return "sched-badge sched-badge-err"; }
    if (leaseState === "unsupported" || leaseState === "unknown") { return "sched-badge sched-badge-warn"; }
    return "sched-badge sched-badge-neutral";
  }

  function isViewerMode(data) {
    return Boolean(data && (data.viewer_redacted === true || data.redacted === true || data.viewer === true || data.role === "viewer" || data.access_level === "viewer" || (data.viewer_redacted !== false && data.role !== "owner" && data.role !== "operator")));
  }
"""

_SCHEDULER_APP_JS_RENDER = r"""
  function setWriteControlsDisabled(disabled) {
    var ids = ["sched-app-pause-btn", "sched-app-resume-btn", "sched-app-save-routing"];
    ids.forEach(function (id) {
      var el = byId(id);
      if (el) { el.disabled = Boolean(disabled); }
    });
  }

  function setMutatingDisabled(disabled) {
    setWriteControlsDisabled(disabled);
    var poolEl = byId("sched-app-default-pool");
    if (poolEl) { poolEl.disabled = Boolean(disabled); }
  }

  function setRoutingEditDisabled(disabled) {
    ["sched-app-default-pool", "sched-app-save-routing"].forEach(function (id) {
      var el = byId(id);
      if (el) { el.disabled = Boolean(disabled); }
    });
  }

  function resetLoadedState(preserveDrafts) {
    state.loaded = false;
    state.loadedProjectId = "";
    if (!preserveDrafts) {
      state.dirtyPool = false;
      state.dirtyModels = false;
      state.dirty = false;
      state.draftBasePoolModels = null;
      clearRoutingForm();
    }
    state.viewer = true;
    state.basePoolModels = {};
    state.projectSha = null;
    state.hasProjectSha = false;
    state.projectShaProjectId = "";
    setText("sched-app-routing-version", "none");
    setMutatingDisabled(true);
  }

  function renderViewerBanner(data) {
    state.viewer = isViewerMode(data);
    var note = byId("sched-app-viewer-note");
    if (note) {
      note.hidden = !state.viewer;
      note.textContent = state.viewer
        ? "当前为 viewer 只读脱敏视图或权限未知：写操作已禁用，未知或脱敏字段不会伪造为生效状态。"
        : "";
    }
    setMutatingDisabled(state.viewer);
  }

  function renderHub(data, inboxData, snapData) {
    var hub = (data && (data.scheduler_hub || data.hub)) || {};
    if (!hub || typeof hub !== "object") { hub = {}; }
    var running = typeof hub.running === "boolean"
      ? (hub.running ? "running" : "stopped")
      : "unknown";
    var mode = typeof hub.project_mode === "string" ? hub.project_mode : "unknown";
    state.projectMode = mode;
    state.hubRunning = hub.running === true;
    var activeTurn = hub.active_turn_id != null && hub.active_turn_id !== ""
      ? String(hub.active_turn_id)
      : "none";
    var queuedRaw = hub.queued_turns;
    var queuedList = Array.isArray(queuedRaw) ? queuedRaw : [];
    var queuedCount = Array.isArray(queuedRaw)
      ? queuedList.length
      : (typeof queuedRaw === "number" && isFinite(queuedRaw) ? queuedRaw : "unknown");
    var inflight = hub.in_flight_attempts;
    var inflightText = typeof inflight === "number" && isFinite(inflight) ? String(inflight) : "unknown";
    setText("sched-app-hub-running", running);
    setText("sched-app-project-mode", mode);
    setText("sched-app-active-turn", activeTurn);
    setText("sched-app-queued-turns", queuedCount);
    setText("sched-app-inflight-attempts", inflightText);
    var dispatch = (inboxData && inboxData.dispatch_state) ||
      (snapData && snapData.mobile_sync && snapData.mobile_sync.dispatch_state) || "unknown";
    if (dispatch && typeof dispatch === "object") { dispatch = JSON.stringify(dispatch); }
    state.dispatchState = String(dispatch);
    setText("sched-app-dispatch-state", String(dispatch));
    var listEl = byId("sched-app-queued-list");
    if (!listEl) { return; }
    if (queuedList.length === 0) {
      listEl.innerHTML = "";
      return;
    }
    listEl.innerHTML = queuedList.map(function (item) {
      var tid = item && typeof item === "object"
        ? (item.turn_id || item.id || JSON.stringify(item))
        : item;
      return "<li><code>" + esc(tid) + "</code></li>";
    }).join("");
  }

  function extractSnapshotSha(snapData, pid) {
    if (!snapData || typeof snapData !== "object") { return null; }
    if (snapData.project_id && snapData.project_id !== pid) { return null; }
    var cv = snapData.config_view;
    if (!cv || typeof cv !== "object") { return null; }
    if (!Object.prototype.hasOwnProperty.call(cv, "project_sha256")) { return null; }
    return cv.project_sha256;
  }

  function isRejectedSnapshotSha(pid, sha) {
    if (!pid || typeof sha !== "string" || !sha) { return false; }
    return state.rejectedShaByProject[pid] === sha;
  }

  function isSnapshotRejected(snapData, pid) {
    return isRejectedSnapshotSha(pid, extractSnapshotSha(snapData, pid));
  }

  function clonePoolModels(models) {
    var source = models && typeof models === "object" && !Array.isArray(models) ? models : {};
    return JSON.parse(JSON.stringify(source));
  }

  function canonicalPoolModels(models) {
    var source = models && typeof models === "object" && !Array.isArray(models) ? models : {};
    return JSON.stringify(Object.keys(source).sort().map(function (key) {
      return [key, source[key]];
    }));
  }

  function poolModelsDiffer(left, right) {
    return canonicalPoolModels(left) !== canonicalPoolModels(right);
  }

  function renderRoutingFields(defaultPool, poolModels, preserveDrafts) {
    var freshModels = poolModels && typeof poolModels === "object" && !Array.isArray(poolModels)
      ? poolModels
      : {};
    state.dirtyModels = false;
    state.draftBasePoolModels = null;
    state.basePoolModels = clonePoolModels(freshModels);
    setText("sched-app-default-pool-display", defaultPool || (state.viewer ? "redacted" : "unset"));
    setText("sched-app-pool-models-display", JSON.stringify(freshModels));
    var poolInput = byId("sched-app-default-pool");
    var modelsInput = byId("sched-app-pool-models");
    if (modelsInput) { modelsInput.value = JSON.stringify(freshModels, null, 2); }
    var driftMessages = [];
    var poolDrifted = false;
    if (!preserveDrafts) {
      if (poolInput) { poolInput.value = defaultPool; }
    } else {
      if (!state.dirtyPool) {
        if (poolInput) { poolInput.value = defaultPool; }
      } else if (poolInput && String(poolInput.value) !== defaultPool) {
        poolDrifted = true;
        driftMessages.push(
          "检测到外部已更新默认偏好源池（当前服务端：" + (defaultPool || "未设置") +
            "），已保留你的草稿，请确认后再保存或刷新。"
        );
      }
      if (driftMessages.length > 0) {
        setFeedback(driftMessages.join(" "), poolDrifted ? "error" : "warn");
      }
    }
    state.dirty = Boolean(state.dirtyPool);
    return driftMessages.length > 0;
  }

  function applyEffectiveRouting(effective, preserveDrafts) {
    var er = effective && typeof effective === "object" ? effective : {};
    var routing = er.scheduler_routing && typeof er.scheduler_routing === "object"
      ? er.scheduler_routing
      : {};
    var defaultPool = routing.default_preferred_pool != null
      ? String(routing.default_preferred_pool)
      : "";
    var poolModels = er.pool_preferred_models && typeof er.pool_preferred_models === "object" &&
      !Array.isArray(er.pool_preferred_models)
      ? er.pool_preferred_models
      : {};
    return renderRoutingFields(defaultPool, poolModels, preserveDrafts);
  }

  function bindProjectShaFromSnapshot(snapData, pid) {
    if (!snapData || typeof snapData !== "object") { return false; }
    if (snapData.project_id && snapData.project_id !== pid) { return false; }
    var cv = snapData.config_view;
    if (!cv || typeof cv !== "object") { return false; }
    if (!Object.prototype.hasOwnProperty.call(cv, "project_sha256")) { return false; }
    if (isRejectedSnapshotSha(pid, cv.project_sha256)) { return false; }
    state.projectSha = cv.project_sha256;
    state.hasProjectSha = true;
    state.projectShaProjectId = pid;
    setText("sched-app-routing-version", state.projectSha == null ? "none" : String(state.projectSha));
    if (cv.effective && typeof cv.effective === "object") {
      applyEffectiveRouting(cv.effective);
    }
    return true;
  }

  function syncProjectShaFromSnapshot(snapData, pid) {
    if (!pid || pid !== state.projectId || state.dirty) { return false; }
    if (isSnapshotRejected(snapData, pid)) { return false; }
    if (state.hasProjectSha && state.projectShaProjectId === pid) { return false; }
    return bindProjectShaFromSnapshot(snapData, pid);
  }

  function renderRouting(data, snapData, pid, minSha, opts) {
    var forceSnapshot = Boolean(opts && opts.forceSnapshot);
    var preserveDrafts = Boolean(opts && opts.preserveDrafts);
    var hasShellSnapshot = typeof window !== "undefined" && typeof window.__coopDashboardRender === "function";
    var dataHasSha = Boolean(data && typeof data === "object" &&
      Object.prototype.hasOwnProperty.call(data, "project_sha256"));
    var cv = (snapData && snapData.config_view && typeof snapData.config_view === "object")
      ? snapData.config_view
      : null;
    var snapHasSha = Boolean(!dataHasSha && cv &&
      Object.prototype.hasOwnProperty.call(cv, "project_sha256") &&
      !isSnapshotRejected(snapData, pid));
    var snapEffective = snapHasSha && cv.effective && typeof cv.effective === "object"
      ? cv.effective
      : null;
    var routing = (data && (data.effective_routing || data.scheduler_routing)) || {};
    if (!routing || typeof routing !== "object") { routing = {}; }
    var defaultPool = routing.default_preferred_pool != null
      ? String(routing.default_preferred_pool)
      : "";
    var poolModels = routing.pool_preferred_models && typeof routing.pool_preferred_models === "object" && !Array.isArray(routing.pool_preferred_models)
      ? routing.pool_preferred_models
      : {};
    if (dataHasSha) {
      state.projectSha = data.project_sha256;
      state.hasProjectSha = true;
      state.projectShaProjectId = pid || "";
    } else if (snapHasSha) {
      state.projectSha = cv.project_sha256;
      state.hasProjectSha = true;
      state.projectShaProjectId = pid || "";
    } else if (typeof minSha === "string" && minSha.length > 0) {
      state.projectSha = minSha;
      state.hasProjectSha = true;
      state.projectShaProjectId = pid || "";
    } else if (forceSnapshot || !hasShellSnapshot || !state.hasProjectSha) {
      state.projectSha = null;
      state.hasProjectSha = false;
      state.projectShaProjectId = "";
    }
    var routingDrift = false;
    if (snapEffective) {
      routingDrift = applyEffectiveRouting(snapEffective, preserveDrafts);
    } else {
      routingDrift = renderRoutingFields(defaultPool, poolModels, preserveDrafts);
    }
    setText("sched-app-routing-version", state.projectSha == null ? "none" : String(state.projectSha));
    return routingDrift;
  }

  function formatFlag(value) {
    if (typeof value === "boolean") { return value ? "true" : "false"; }
    return value == null || value === "" ? "unknown" : String(value);
  }

  function renderLeaseAndExecutors(data) {
    var lease = (data && (data.lease || data.executor_lease)) || {};
    if (!lease || typeof lease !== "object") { lease = {}; }
    var leaseState = normalizeLeaseState(
      lease.state != null ? lease.state : (data && data.lease_state), lease
    );
    var badge = byId("sched-app-lease-badge");
    if (badge) {
      badge.className = leaseBadgeClass(leaseState);
      badge.setAttribute("data-lease-state", leaseState);
      badge.textContent = leaseState;
    }
    setText("sched-app-lease-note", lease.note ? String(lease.note) : LEASE_NOTES[leaseState]);
    var ex = (data && (data.executor_inspection || data.executors || data.executor_summary)) || {};
    if (!ex || typeof ex !== "object") { ex = {}; }
    var items = Array.isArray(ex.executors) ? ex.executors : [];
    var ready = typeof ex.ready_count === "number" && isFinite(ex.ready_count)
      ? ex.ready_count
      : (items.length ? items.filter(function (i) { return i && i.command_ready === true; }).length : "unknown");
    var blocked = Array.isArray(ex.blocked_pools)
      ? ex.blocked_pools.length
      : (typeof ex.blocked_count === "number" ? ex.blocked_count : "unknown");
    setText("sched-app-executors-ready", ready);
    setText("sched-app-executors-blocked", blocked);
    var listEl = byId("sched-app-executor-list");
    if (!listEl) { return; }
    if (items.length === 0) {
      listEl.innerHTML = "";
      return;
    }
    listEl.innerHTML = items.map(function (item) {
      var row = item && typeof item === "object" ? item : {};
      return "<li><code>" + esc(row.pool) + "</code> · resolved_model=<code>" + esc(row.resolved_model) +
        "</code> · pool_gate_allowed=" + esc(formatFlag(row.pool_gate_allowed)) +
        " · command_ready=" + esc(formatFlag(row.command_ready)) + "</li>";
    }).join("");
  }

  function renderBindingTruth(data) {
    var binding = data && data.scheduler_role_binding && typeof data.scheduler_role_binding === "object"
      ? data.scheduler_role_binding
      : null;
    var configured;
    var label = "仅配置保存 · 运行时未接入";
    var value;
    if (binding) {
      configured = Boolean(binding.configured);
      if (binding.status_label != null) { label = String(binding.status_label); }
      value = binding.bound_value;
    } else {
      var bindings = data && data.role_model_bindings && typeof data.role_model_bindings === "object"
        ? data.role_model_bindings
        : {};
      var hasKey = Object.prototype.hasOwnProperty.call(bindings, "SCHEDULER");
      var val = hasKey ? bindings.SCHEDULER : null;
      configured = Boolean(val && (typeof val === "string" ? val.trim().length > 0 : Object.keys(val).length > 0));
      value = val;
    }
    var badge = byId("sched-app-binding-badge");
    if (badge) {
      badge.className = configured ? "sched-badge sched-badge-warn" : "sched-badge sched-badge-neutral";
      badge.setAttribute("data-binding-state", configured ? "configured_not_wired" : "unconfigured");
      badge.textContent = label;
    }
    setText("sched-app-binding-value", value == null ? (state.viewer ? "redacted" : "未配置") : (typeof value === "string" ? value : JSON.stringify(value)));
    setText("sched-app-binding-note", label + "；不会覆盖 scheduler_routing.default_preferred_pool 或 pool_preferred_models。");
  }
"""

_SCHEDULER_APP_JS_ACTIONS = r"""
  function resolveTargetProjectId(explicit) {
    if (typeof explicit === "string" && explicit.trim()) { return explicit.trim(); }
    var switcher = (typeof document !== "undefined" && typeof document.getElementById === "function")
      ? document.getElementById("project-switcher")
      : null;
    if (switcher && typeof switcher.value === "string" && switcher.value.trim()) {
      return switcher.value.trim();
    }
    if (state.projectId && state.projectId.trim()) { return state.projectId.trim(); }
    var card = byId("scheduler-app-control-card");
    if (card && typeof card.getAttribute === "function") {
      var attr = card.getAttribute("data-project-id");
      if (attr && String(attr).trim()) { return String(attr).trim(); }
    }
    return "";
  }

  function isCurrentAction(pid, actSeq, reqSeqAtStart) {
    return actSeq === state.actionSeq &&
      reqSeqAtStart === state.reqSeq &&
      state.loaded &&
      state.loadedProjectId === pid &&
      resolveTargetProjectId() === pid;
  }

  function makeIdemKey() {
    var seed = String(Date.now()) + "-" + Math.random().toString(36).slice(2);
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    return "sched-" + seed;
  }

  function dispatchConfigApplied(pid, appliedSha) {
    try {
      if (typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
        window.dispatchEvent(new CustomEvent("coop:config-applied", {
          detail: { project_id: pid, source: "scheduler-app-control-card", applied_sha256: appliedSha || null }
        }));
      }
    } catch (_err) { /* event dispatch is best effort */ }
  }

  function emitSchedulerStatus(projectId) {
    try {
      if (typeof window.dispatchEvent !== "function" || typeof CustomEvent !== "function") { return; }
      window.dispatchEvent(new CustomEvent("coop:scheduler-status-updated", {
        detail: {
          project_id: projectId || "",
          project_mode: state.projectMode || "unknown",
          dispatch_state: state.dispatchState || "unknown",
          hub_running: Boolean(state.hubRunning)
        }
      }));
    } catch (_err) { /* event dispatch is best effort */ }
  }

  function clearRoutingForm() {
    var poolInput = byId("sched-app-default-pool");
    var modelsInput = byId("sched-app-pool-models");
    if (poolInput) { poolInput.value = ""; }
    if (modelsInput) { modelsInput.value = ""; }
    setText("sched-app-routing-version", "none");
  }

  function pickCachedSnapshot(pid) {
    if (!pid) { return null; }
    var pending = state.pendingSnapshots[pid];
    if (pending && typeof pending === "object" && pending.project_id === pid &&
        !isSnapshotRejected(pending, pid)) {
      return pending;
    }
    var last = (typeof window !== "undefined" && window.__coopLastSnapshot)
      ? window.__coopLastSnapshot
      : null;
    if (last && typeof last === "object" && last.project_id === pid &&
        !isSnapshotRejected(last, pid)) {
      return last;
    }
    return null;
  }

  function buildReloadSnapPromise(pid, snapUrl, reqOpts, hasShellSnapshot, forceSnapshot) {
    if (hasShellSnapshot && !forceSnapshot) {
      var cachedSnap = pickCachedSnapshot(pid);
      return Promise.resolve({ ok: Boolean(cachedSnap), status: cachedSnap ? 200 : 0, data: cachedSnap || {} });
    }
    return requestJson(snapUrl, reqOpts);
  }

  function validateReloadAppResponse(appRes, pid, keepDraftsOnFail) {
    if (!appRes.ok) {
      resetLoadedState(keepDraftsOnFail);
      setFeedback("加载失败 (HTTP " + appRes.status + "): " + extractError(appRes.data), "error");
      return null;
    }
    var appData = appRes.data || {};
    if (appData.project_id && String(appData.project_id).trim() !== pid) {
      resetLoadedState();
      setFeedback("调度响应 project_id 与当前选中项目不一致，已拒绝解锁。", "error");
      return null;
    }
    return appData;
  }

  function resolveSnapshotForReload(snapRes, pid, hasShellSnapshot, forceSnapshot, appHasOwnSha) {
    var matchedSnap = (snapRes.ok && snapRes.data &&
      (!snapRes.data.project_id || String(snapRes.data.project_id).trim() === pid))
      ? snapRes.data : null;
    if (hasShellSnapshot && !forceSnapshot && !appHasOwnSha) {
      var resolutionCachedSnap = pickCachedSnapshot(pid);
      if (resolutionCachedSnap) { matchedSnap = resolutionCachedSnap; }
    }
    var snapData = matchedSnap || {};
    if (isSnapshotRejected(snapData, pid)) { snapData = {}; }
    var snapCv = snapData.config_view && typeof snapData.config_view === "object"
      ? snapData.config_view
      : null;
    var freshSnapSha = Boolean(forceSnapshot && snapRes.ok && snapCv &&
      Object.prototype.hasOwnProperty.call(snapCv, "project_sha256"));
    if (appHasOwnSha || freshSnapSha) {
      delete state.conflictPending[pid];
      delete state.rejectedShaByProject[pid];
    }
    return snapData;
  }

  function applyReloadFeedback(forceSnapshot, snapRes, preserveDrafts, hadErrorFeedback, routingDrift, keepFeedback, feedbackEl) {
    if (forceSnapshot && !snapRes.ok && !state.hasProjectSha) {
      var snapFailMsg = "快照同步失败 (HTTP " + snapRes.status + ")，已锁定写操作，请点击刷新恢复 CAS 版本。";
      if (hadErrorFeedback && feedbackEl) {
        var priorFeedback = String(feedbackEl.textContent || "");
        if (priorFeedback && priorFeedback.indexOf("快照同步失败") === -1) {
          snapFailMsg = priorFeedback + " " + snapFailMsg;
        }
      }
      setFeedback(snapFailMsg, "error");
    } else if (preserveDrafts && hadErrorFeedback && !routingDrift) {
      setFeedback("已重新同步最新调度真源状态（草稿已保留）。", "ok");
    } else if (!keepFeedback) {
      setFeedback("已同步最新调度真源状态。", "ok");
    }
  }

  function reload(projectId, opts) {
    state.actionSeq++;
    var preserveDrafts = Boolean(opts && opts.preserveDrafts);
    var keepFeedback = Boolean(opts && opts.keepFeedback);
    var forceSnapshot = Boolean(opts && opts.forceSnapshot);
    var feedbackEl = byId("sched-app-feedback");
    var hadErrorFeedback = Boolean(feedbackEl &&
      String(feedbackEl.className || "").indexOf("sched-feedback-err") !== -1);
    var minSha = (opts && typeof opts.minSha === "string" && opts.minSha.length > 0) ? opts.minSha : "";
    var pid = resolveTargetProjectId(projectId);
    var switchingProject = Boolean(state.projectId && state.projectId !== pid);
    var keepDraftsOnFail = Boolean(preserveDrafts && !switchingProject);
    resetLoadedState(preserveDrafts);
    state.projectId = pid;
    if (pid && state.conflictPending[pid]) {
      forceSnapshot = true;
    }
    var hasShellSnapshot = typeof window !== "undefined" && typeof window.__coopDashboardRender === "function";
    var seq = ++state.reqSeq;
    if (state.controller && typeof state.controller.abort === "function") {
      state.controller.abort();
    }
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    state.controller = ctrl;
    if (!pid) {
      setFeedback("未锁定稳定 project_id，拒绝以 inbox 返回身份代替。", "error");
      return Promise.resolve(null);
    }
    var q = encodeURIComponent(pid);
    var appUrl = "/api/v1/scheduler/app?project=" + q + "&project_id=" + q;
    var snapUrl = "/api/v1/snapshot?project=" + q + "&project_id=" + q;
    var inboxUrl = "/api/v1/inbox?project=" + q + "&project_id=" + q;
    if (!keepFeedback) {
      setFeedback("正在加载调度控制状态…", "info");
    }
    var reqOpts = ctrl ? { method: "GET", signal: ctrl.signal } : { method: "GET" };
    var snapPromise = buildReloadSnapPromise(pid, snapUrl, reqOpts, hasShellSnapshot, forceSnapshot);
    return Promise.all([
      requestJson(appUrl, reqOpts),
      snapPromise,
      requestJson(inboxUrl, reqOpts)
    ]).then(function (results) {
      if (seq !== state.reqSeq) { return null; }
      var appRes = results[0];
      var snapRes = results[1];
      var inboxRes = results[2];
      var appData = validateReloadAppResponse(appRes, pid, keepDraftsOnFail);
      if (!appData) { return null; }
      var appHasOwnSha = Object.prototype.hasOwnProperty.call(appData, "project_sha256");
      var snapData = resolveSnapshotForReload(snapRes, pid, hasShellSnapshot, forceSnapshot, appHasOwnSha);
      var inboxData = (inboxRes.ok && inboxRes.data &&
        (!inboxRes.data.project_id || String(inboxRes.data.project_id).trim() === pid))
        ? inboxRes.data : {};
      state.loaded = true;
      state.loadedProjectId = pid;
      if (!preserveDrafts) {
        state.dirtyPool = false;
        state.dirtyModels = false;
        state.dirty = false;
      }
      renderViewerBanner(appData);
      renderHub(appData, inboxData, snapData);
      emitSchedulerStatus(pid);
      var routingDrift = renderRouting(appData, snapData, pid, minSha, opts);
      renderLeaseAndExecutors(appData);
      renderBindingTruth(appData);
      setRoutingEditDisabled(state.viewer || !state.hasProjectSha || state.projectShaProjectId !== pid);
      applyReloadFeedback(forceSnapshot, snapRes, preserveDrafts, hadErrorFeedback, routingDrift, keepFeedback, feedbackEl);
      return appData;
    }).catch(function (err) {
      if (seq !== state.reqSeq || isAbort(err)) { return null; }
      resetLoadedState(keepDraftsOnFail);
      setFeedback("加载异常：" + (err && err.message ? err.message : String(err)), "error");
      return null;
    });
  }

  function sendProjectMode(mode) {
    var pid = resolveTargetProjectId();
    if (!pid) {
      setFeedback("未锁定稳定 project_id，拒绝提交模式变更。", "error");
      return Promise.resolve(null);
    }
    if (state.viewer) {
      setFeedback("viewer 只读视图不可切换项目调度模式。", "error");
      return Promise.resolve(null);
    }
    if (!state.loaded || state.loadedProjectId !== pid) {
      setFeedback("目标项目尚未完成加载或与已加载项目不一致，已拒绝提交模式变更。", "error");
      return Promise.resolve(null);
    }
    var actSeq = ++state.actionSeq;
    var reqSeqAtStart = state.reqSeq;
    var q = encodeURIComponent(pid);
    setFeedback("正在获取最新 inbox 版本…", "info");
    return requestJson("/api/v1/inbox?project=" + q + "&project_id=" + q, { method: "GET" })
      .then(function (inboxRes) {
        if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
        if (!inboxRes.ok) {
          setFeedback("读取 inbox_revision 失败 (HTTP " + inboxRes.status + ")。", "error");
          return null;
        }
        var revision = inboxRes.data ? inboxRes.data.inbox_revision : undefined;
        var payload = {
          project_id: pid,
          project: pid,
          intent_type: "set_dispatch_control",
          expected_revision: revision,
          idempotency_key: makeIdemKey(),
          actor_id: "dashboard-owner",
          payload: {
            action: mode === "paused" ? "pause" : "resume",
            reason: "scheduler-app-control"
          }
        };
        if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
        setFeedback("正在提交项目模式变更…", "info");
        return requestJson("/api/v1/intents?project=" + q + "&project_id=" + q, {
          method: "POST",
          body: payload
        });
      })
      .then(function (res) {
        if (!res) { return null; }
        if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
        if (res.status === 409) {
          setFeedback("版本冲突：已在后台刷新最新派发控制态，请复核后重试。", "error");
          if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
          return reload(pid, { keepFeedback: true });
        }
        if (!res.ok) {
          setFeedback("模式切换失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
          return null;
        }
        setFeedback("已切换项目调度模式为 " + mode + "。", "ok");
        if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
        state.projectMode = mode;
        emitSchedulerStatus(pid);
        return reload(pid, { keepFeedback: true });
      })
      .catch(function (err) {
        if (isAbort(err)) { return null; }
        if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
        setFeedback("模式切换异常：" + (err && err.message ? err.message : String(err)), "error");
        return null;
      });
  }

  function ensureProjectSha(pid, q, actSeq, reqSeqAtStart) {
    if (state.hasProjectSha && state.projectShaProjectId === pid) {
      return Promise.resolve(true);
    }
    setFeedback("正在获取最新配置快照以确认 CAS 版本…", "info");
    return requestJson("/api/v1/snapshot?project=" + q + "&project_id=" + q, { method: "GET" })
      .then(function (snapRes) {
        if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return false; }
        if (!snapRes || !snapRes.ok) {
          var status = snapRes ? snapRes.status : 0;
          setFeedback("获取最新配置版本失败 (HTTP " + status + ")，已拒绝提交。", "error");
          return false;
        }
        if (!bindProjectShaFromSnapshot(snapRes.data, pid)) {
          setFeedback("获取最新配置版本失败 (HTTP " + snapRes.status + ")，已拒绝提交。", "error");
          return false;
        }
        return isCurrentAction(pid, actSeq, reqSeqAtStart);
      });
  }

  function validateRoutingSaveTarget(pid) {
    if (!pid) {
      setFeedback("未锁定稳定 project_id，拒绝提交选路变更。", "error");
      return false;
    }
    if (state.viewer) {
      setFeedback("viewer 只读视图不可修改生效选路。", "error");
      return false;
    }
    if (!state.loaded || state.loadedProjectId !== pid) {
      setFeedback("目标项目尚未完成加载或与已加载项目不一致，已拒绝提交选路变更。", "error");
      return false;
    }
    return true;
  }

  function buildRoutingApplyPayload(pid, defaultPool) {
    return {
      project_id: pid,
      project: pid,
      target_scope: "project",
      expected_sha256: state.projectSha,
      patch: {
        scheduler_routing: { default_preferred_pool: defaultPool || null }
      }
    };
  }

  function saveRouting() {
    var pid = resolveTargetProjectId();
    if (!validateRoutingSaveTarget(pid)) {
      return Promise.resolve(null);
    }
    var actSeq = ++state.actionSeq;
    var reqSeqAtStart = state.reqSeq;
    var poolInput = byId("sched-app-default-pool");
    var defaultPool = poolInput ? poolInput.value.trim() : "";
    var q = encodeURIComponent(pid);
    return ensureProjectSha(pid, q, actSeq, reqSeqAtStart).then(function (shaOk) {
      if (!shaOk) { return null; }
      if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
      if (!state.hasProjectSha || state.projectShaProjectId !== pid) { return null; }
      var payload = buildRoutingApplyPayload(pid, defaultPool);
      setFeedback("正在通过 CAS 保存生效选路…", "info");
      return requestJson("/api/v1/config/apply?project=" + q + "&project_id=" + q, {
        method: "POST",
        body: payload
      });
    }).then(function (res) {
      if (!res) { return null; }
      if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
      if (res.status === 409) {
        var usedSha = state.projectSha;
        state.conflictPending[pid] = true;
        if (typeof usedSha === "string" && usedSha.length > 0) {
          state.rejectedShaByProject[pid] = usedSha;
        }
        delete state.pendingSnapshots[pid];
        state.projectSha = null;
        state.hasProjectSha = false;
        state.projectShaProjectId = "";
        setRoutingEditDisabled(true);
        setFeedback("CAS 版本冲突：已在后台刷新最新配置，请复核后重试。", "error");
        if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
        return reload(pid, { keepFeedback: true, forceSnapshot: true });
      }
      if (!res.ok) {
        setFeedback("保存选路失败 (HTTP " + res.status + "): " + extractError(res.data), "error");
        return null;
      }
      var appliedSha = null;
      if (res.data && typeof res.data === "object") {
        if (Object.prototype.hasOwnProperty.call(res.data, "applied_sha256")) {
          appliedSha = res.data.applied_sha256;
        } else if (Object.prototype.hasOwnProperty.call(res.data, "project_sha256")) {
          appliedSha = res.data.project_sha256;
        }
      }
      state.projectSha = appliedSha;
      state.hasProjectSha = true;
      state.projectShaProjectId = pid;
      state.draftBasePoolModels = null;
      state.dirtyPool = false;
      state.dirtyModels = false;
      state.dirty = false;
      dispatchConfigApplied(pid, appliedSha);
      setFeedback("生效选路已通过 CAS 保存。", "ok");
      if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
      return reload(pid, { keepFeedback: true, forceSnapshot: true, minSha: appliedSha });
    }).catch(function (err) {
      if (isAbort(err)) { return null; }
      if (!isCurrentAction(pid, actSeq, reqSeqAtStart)) { return null; }
      setFeedback("保存选路异常：" + (err && err.message ? err.message : String(err)), "error");
      return null;
    });
  }

  function bindEvents() {
    if (state.bound) { return; }
    var card = byId("scheduler-app-control-card");
    if (!card) { return; }
    state.bound = true;
    var pauseBtn = byId("sched-app-pause-btn");
    var resumeBtn = byId("sched-app-resume-btn");
    var refreshBtn = byId("sched-app-refresh-btn");
    var saveBtn = byId("sched-app-save-routing");
    var poolInput = byId("sched-app-default-pool");
    if (pauseBtn) { pauseBtn.addEventListener("click", function () { sendProjectMode("paused"); }); }
    if (resumeBtn) { resumeBtn.addEventListener("click", function () { sendProjectMode("active"); }); }
    if (refreshBtn) {
      refreshBtn.addEventListener("click", function () {
        var missingSha = !state.hasProjectSha || state.projectShaProjectId !== state.projectId;
        var recoverOpts = (state.dirty && state.projectId && (!state.loaded || missingSha))
          ? { keepFeedback: true, preserveDrafts: true, forceSnapshot: true }
          : { forceSnapshot: true };
        reload(state.projectId, recoverOpts);
      });
    }
    if (saveBtn) { saveBtn.addEventListener("click", saveRouting); }
    if (poolInput) {
      poolInput.addEventListener("input", function () {
        state.dirtyPool = true;
        state.dirty = true;
      });
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("coop:snapshot-updated", function (ev) {
        var d = ev && ev.detail ? ev.detail : null;
        if (!d || !d.project_id) { return; }
        if (isSnapshotRejected(d, d.project_id)) { return; }
        state.pendingSnapshots[d.project_id] = d;
        if (d.project_id !== state.projectId) { return; }
        if (state.loaded && state.loadedProjectId === state.projectId && !state.dirty &&
            (!state.hasProjectSha || state.projectShaProjectId !== state.projectId)) {
          var applied = syncProjectShaFromSnapshot(d, state.projectId);
          if (applied && !state.viewer && state.hasProjectSha) {
            setRoutingEditDisabled(false);
          }
        }
      });
      window.addEventListener("coop:config-applied", function (ev) {
        var d = (ev && ev.detail && typeof ev.detail === "object") ? ev.detail : {};
        if (d.source === "scheduler-app-control-card") { return; }
        if (d.project_id && d.project_id !== state.projectId) { return; }
        if (!state.loaded && !(state.dirty && state.projectId)) { return; }
        reload(state.projectId, {
          keepFeedback: true,
          forceSnapshot: true,
          minSha: d.applied_sha256 || "",
          preserveDrafts: true
        });
      });
    }
  }

  window.__coopSchedulerAppUI = { reload: reload, sendProjectMode: sendProjectMode, saveRouting: saveRouting };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();
"""


def render_scheduler_app_card_html() -> str:
    """Return HTML markup for the Scheduler App Control Card."""
    return _SCHEDULER_APP_STYLE + _SCHEDULER_APP_HTML_BODY


def get_scheduler_app_client_js() -> str:
    """Return self-contained client JS for window.__coopSchedulerAppUI."""
    return _SCHEDULER_APP_JS_CORE + _SCHEDULER_APP_JS_RENDER + _SCHEDULER_APP_JS_ACTIONS
