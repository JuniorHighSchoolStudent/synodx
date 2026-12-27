"""Chrome Tracing multi-track timeline HTML pane and client JS module.

Pure Layer 6 UI asset module (standard library only, zero internal imports).
"""

import html

TRACE_SOURCES = (
    "cli_dispatch",
    "watched_exec",
    "mobile_turn",
    "session_ledger",
    "plan_review",
    "project_stage",
    "trellis_spec",
)

S5_EVIDENCE_KEYS = (
    "acceptance_receipt",
    "local_merge_commit",
    "published_ref",
    "archive_receipt",
)

_TRACE_PANEL_HEAD_HTML = """<section id="trace-timeline-panel" class="trace-shell" aria-label="Trace Timeline">
  <div id="trace-task-bar" class="trace-task-bar" aria-label="Task Controls">
    <div class="trace-task-bar-row">
      <div class="trace-mode-tabs" role="tablist" aria-label="Trace View Mode">
        <button type="button" id="trace-mode-follow" class="trace-mode-btn is-active" aria-selected="true">跟随最新完成</button>
        <button type="button" id="trace-history-toggle" class="trace-mode-btn" aria-expanded="false">历史任务 ▾</button>
        <button type="button" id="trace-open-legacy-btn" class="trace-mode-btn">旧版原始事件</button>
      </div>
      <div class="trace-actions">
        <button type="button" id="trace-copy-link-btn" class="trace-btn" hidden>复制任务链接</button>
      </div>
    </div>
    <div id="trace-task-header-meta" class="trace-task-header-meta"></div>
    <div id="trace-pinned-update-banner" class="trace-banner" role="status" hidden>
      <span id="trace-pinned-update-text">有新任务完成，当前视图保持固定。</span>
      <span class="trace-banner-actions">
        <button type="button" id="trace-return-latest-btn" class="trace-btn trace-btn-primary">返回最新</button>
        <button type="button" id="trace-dismiss-update-btn" class="trace-btn">留在当前历史</button>
      </span>
    </div>
    <div id="trace-contract-banner" class="trace-banner is-warn" role="alert" hidden>
      <span id="trace-contract-banner-text"></span>
      <span class="trace-banner-actions">
        <button type="button" id="trace-banner-retry-btn" class="trace-btn">重试</button>
        <button type="button" id="trace-banner-latest-btn" class="trace-btn">返回最新</button>
        <button type="button" id="trace-banner-legacy-btn" class="trace-btn">旧版原始事件</button>
      </span>
    </div>
    <div id="trace-history-drawer" class="trace-history-drawer" aria-label="History Task Selector" hidden>
      <div class="trace-history-filters">
        <input type="search" id="trace-history-q" class="trace-input" maxlength="128" placeholder="搜索可见标题或任务编号" aria-label="Search history tasks">
        <select id="trace-history-status" class="trace-select" aria-label="History Task Status">
          <option value="all" selected>全部状态</option>
          <option value="succeeded">已成功</option>
          <option value="failed">已失败</option>
          <option value="cancelled">已取消</option>
          <option value="running">运行中</option>
          <option value="queued">排队中</option>
          <option value="paused">已暂停</option>
          <option value="blocked">已阻断</option>
          <option value="unknown">待核对 / 未知</option>
        </select>
        <input type="text" id="trace-history-from" class="trace-input" placeholder="起始 UTC ms / ISO" aria-label="From UTC">
        <input type="text" id="trace-history-to" class="trace-input" placeholder="结束 UTC ms / ISO" aria-label="To UTC">
        <button type="button" id="trace-history-apply" class="trace-btn trace-btn-primary">筛选</button>
        <button type="button" id="trace-history-reset" class="trace-btn">重置</button>
      </div>
      <div id="trace-history-list" class="trace-history-list" role="list"></div>
      <div class="trace-actions">
        <button type="button" id="trace-history-load-more" class="trace-btn" disabled>加载更多历史任务</button>
      </div>
    </div>
  </div>
  <div id="trace-sensitive-mask" class="trace-sensitive-mask" role="alert" hidden>
    <span id="trace-sensitive-mask-text">正在复核访问权限，敏感视图已临时遮蔽。</span>
    <button type="button" id="trace-mask-recheck-btn" class="trace-btn">重新复核</button>
  </div>
  <div id="trace-task-summary" class="trace-task-summary" aria-label="Current Task Summary" hidden></div>
  <div class="trace-toolbar" role="toolbar" aria-label="Trace Timeline Controls">
    <div class="trace-filter-group" role="group" aria-label="Trace Sources">"""

_TRACE_PANEL_CONTROLS_HTML = """    </div>
    <div class="trace-actions">
      <select id="trace-group-mode" class="trace-select" aria-label="Trace Grouping Mode"><option value="wp" selected>按工作包</option><option value="track">按角色轨道</option></select>
      <select id="trace-layout-mode" class="trace-select" aria-label="Trace Layout Mode"><option value="timeline" selected>真实时间轴</option><option value="compact">紧凑序列</option></select>
      <select id="trace-order-select" class="trace-select" aria-label="Trace Order"><option value="latest" selected>最新完成优先</option><option value="asc">按时间升序</option></select>
      <button type="button" id="trace-zoom-out" class="trace-btn" aria-label="Zoom out">-</button>
      <button type="button" id="trace-zoom-reset" class="trace-btn" aria-label="Reset zoom">100%</button>
      <button type="button" id="trace-zoom-in" class="trace-btn" aria-label="Zoom in">+</button>
      <button type="button" id="trace-refresh" class="trace-btn">Refresh</button>
      <button type="button" id="trace-load-more" class="trace-btn" disabled>Load more</button>
      <button type="button" id="trace-export-btn" class="trace-btn trace-btn-primary">Export Chrome Trace JSON</button>
    </div>
  </div>
  <div id="trace-diagnostics" class="trace-diagnostics" role="status" aria-live="polite">
    <span class="trace-diag-pill" data-diag="corrupt">corrupt: <strong class="trace-diag-count" id="trace-diag-corrupt">—</strong></span>
    <span class="trace-diag-pill" data-diag="unreadable">unreadable: <strong class="trace-diag-count" id="trace-diag-unreadable">—</strong></span>
    <span class="trace-diag-pill" data-diag="unlinked">unlinked: <strong class="trace-diag-count" id="trace-diag-unlinked">—</strong></span>
    <span id="trace-diag-scope-task" class="trace-diag-pill" hidden></span>
    <span id="trace-diag-scope-page" class="trace-diag-pill" hidden></span>
    <span id="trace-status-text" class="trace-status-text">Idle</span>
    <details id="trace-diag-by-source" class="trace-diag-sources" hidden>
      <summary>分来源扫描诊断</summary>
      <div id="trace-diag-by-source-list" class="trace-diag-source-list"></div>
    </details>
    <div id="trace-drift-banner" class="trace-drift-banner" role="alert" hidden>
      <span>Timeline cursor drifted because new events arrived. Reload to view a consistent snapshot.</span>
      <button type="button" id="trace-drift-reload-btn" class="trace-btn">Reload snapshot</button>
    </div>
  </div>
  <details id="trace-project-7d-stats" class="trace-project-7d-stats">
    <summary class="trace-project-7d-summary">项目近 7 天统计（单位：派发/回合组，独立于当前任务）</summary>
    <div id="trace-completion-stats" class="trace-completion-stats" role="status" aria-live="polite" aria-label="Task Completion Stats">
      <span class="trace-stats-chip is-unknown" data-stat="completed_tasks"><span class="trace-stats-label">完成任务</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="task_success_rate"><span class="trace-stats-label">成功/失败</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="p50_task_duration_ms"><span class="trace-stats-label">P50 耗时</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="in_progress_tasks"><span class="trace-stats-label">进行中</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="cancelled_tasks"><span class="trace-stats-label">已取消</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="known_free_call_share"><span class="trace-stats-label">免费占比</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="audit_calls"><span class="trace-stats-label">审计调用</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="watched_exec_runs_total"><span class="trace-stats-label">Watched Exec</span> <strong class="trace-stats-value">—</strong></span>
      <span class="trace-stats-chip is-unknown" data-stat="cost_token_coverage"><span class="trace-stats-label">成本/Token 覆盖</span> <strong class="trace-stats-value">—</strong></span>
    </div>
  </details>
  <section id="trace-dag-section" class="trace-dag-section" aria-label="Task Dependency DAG" hidden>
    <div class="trace-dag-header">
      <h3 class="trace-dag-title">任务依赖与执行流向（DAG）</h3>
      <div class="trace-dag-legend" aria-label="DAG Legend">
        <span>── 已满足依赖</span>
        <span>- - 未满足 / 阻塞</span>
        <span>··· 未知</span>
        <span>⤴ 返工新尝试</span>
      </div>
      <div class="trace-dag-controls">
        <button type="button" id="trace-dag-mode-graph" class="trace-btn is-active" data-dag-mode="graph">流程图</button>
        <button type="button" id="trace-dag-mode-list" class="trace-btn" data-dag-mode="list">前驱后继列表</button>
        <button type="button" id="trace-dag-toggle" class="trace-btn" aria-expanded="true">收起</button>
      </div>
    </div>
    <div id="trace-dag-body" class="trace-dag-body">
      <div id="trace-dag-graph-wrap" class="trace-dag-graph-wrap" role="region" aria-label="Dependency Graph Canvas"></div>
      <div id="trace-dag-mobile-list" class="trace-dag-mobile-list" role="region" aria-label="Dependency Predecessor and Successor List" hidden></div>
    </div>
  </section>
  <div class="trace-workspace">
    <div class="trace-canvas-column">
      <div id="trace-tracks-canvas" class="trace-tracks" role="region" aria-label="Timeline Tracks">
        <div class="trace-empty-state">Select a project and refresh to load trace spans.</div>
      </div>
      <div id="trace-untimed-strip" class="trace-untimed-strip" aria-label="Untimed Spans" hidden></div>
      <div id="trace-span-table-wrap" class="trace-span-table-wrap" aria-label="Task Execution Detail Table" hidden></div>
    </div>
    <aside id="trace-span-inspector" class="trace-inspector" aria-live="polite" aria-label="Span Inspector">
      <div class="trace-inspector-header">
        <h3 class="trace-inspector-title">Span Inspector</h3>
        <div class="trace-inspector-subtitle trace-unknown-val">选择 Span 以查看任务详情</div>
      </div>
      <div id="trace-task-context" class="trace-inspector-section trace-task-context" data-section="task-context" hidden></div>
      <div class="trace-inspector-section">
        <h4 class="trace-section-heading">Model Attribution</h4>
        <div class="trace-kv-list">
          <div class="trace-kv-row" data-field="configured_model"><span class="trace-kv-key">configured_model</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
          <div class="trace-kv-row" data-field="selected_model"><span class="trace-kv-key">selected_model</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
          <div class="trace-kv-row" data-field="observed_model_id"><span class="trace-kv-key">observed_model_id</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
        </div>
      </div>
      <div class="trace-inspector-section">
        <h4 class="trace-section-heading">s5_evidence</h4>
        <div class="trace-evidence-grid">"""

_TRACE_PANEL_TAIL_HTML = """        </div>
      </div>
      <div class="trace-inspector-section">
        <h4 class="trace-section-heading">Usage &amp; Cost</h4>
        <div class="trace-kv-list">
          <div class="trace-kv-row" data-field="token_usage"><span class="trace-kv-key">token_usage</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
          <div class="trace-kv-row" data-field="cost_estimate"><span class="trace-kv-key">cost_estimate</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
        </div>
      </div>
      <div class="trace-inspector-section">
        <h4 class="trace-section-heading">scheduling_decision</h4>
        <div class="trace-kv-list">
          <div class="trace-kv-row" data-field="why"><span class="trace-kv-key">why</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
          <div class="trace-kv-row" data-field="skipped_preferred"><span class="trace-kv-key">skipped_preferred</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
          <div class="trace-kv-row" data-field="roster_drift_alerts"><span class="trace-kv-key">roster_drift_alerts</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
          <div class="trace-kv-row" data-field="cost_quota_policy_source"><span class="trace-kv-key">cost_quota_policy_source</span><span class="trace-kv-val trace-unknown-val">unknown</span></div>
        </div>
      </div>
      <div class="trace-inspector-section">
        <h4 class="trace-section-heading">Causal Flows</h4>
        <ul class="trace-flow-list">
          <li class="trace-flow-item trace-unknown-val">Select a span to inspect relation_type, from_endpoint_id -&gt; to_endpoint_id, and evidence_version.</li>
        </ul>
      </div>
    </aside>
  </div>
</section>"""

_TRACE_CLIENT_JS = r"""(function () {
  "use strict";

  var SOURCES = [
    "cli_dispatch",
    "watched_exec",
    "mobile_turn",
    "session_ledger",
    "plan_review",
    "project_stage",
    "trellis_spec"
  ];
  var EVIDENCE_KEYS = [
    "acceptance_receipt",
    "local_merge_commit",
    "published_ref",
    "archive_receipt"
  ];
  var EXEC_STATUS_TEXT = {
    ok: "执行完成", success: "执行完成", succeeded: "已成功", completed: "执行完成", done: "执行完成", merged: "执行完成",
    failed: "执行失败", failure: "执行失败", error: "执行失败",
    timed_out: "超时", timeout: "超时",
    running: "运行中", active: "运行中", in_progress: "运行中",
    queued: "排队中",
    cancelled: "已取消", canceled: "已取消",
    paused: "已暂停", resumable: "已暂停", suspended: "已暂停",
    blocked: "已阻断", awaiting_approval: "待审批", not_started: "未开始",
    stale: "已过期", skipped_by_policy: "策略跳过", not_applicable: "不适用"
  };
  var TASK_STATUS_TEXT = {
    succeeded: "已成功",
    failed: "已失败",
    cancelled: "已取消",
    running: "运行中",
    queued: "排队中",
    paused: "已暂停",
    blocked: "已阻断",
    unknown: "待核对 / 未知"
  };
  var EDGE_STATE_TEXT = {
    satisfied: "已满足",
    pending: "待满足",
    unknown: "未知"
  };
  var REL_TEXT = {
    depends_on: "前置依赖",
    triggers: "触发 / 返工",
    produces: "产出",
    reviews: "评审 / 监督",
    handoff: "交接",
    supersedes: "替代",
    blocks: "阻塞"
  };
  var RECHECK_INTERVAL_MS = 15000;
  var RECHECK_TIMEOUT_MS = 5000;
  var STATUS_BADGE_CLASS = {
    ok: "is-ok", running: "is-info", warn: "is-warn", error: "is-err", unknown: "is-unknown"
  };
  var VERDICT_TEXT = {
    PASS: "通过", SUPPORT: "支持", CHANGES_REQUESTED: "需修改",
    BLOCK: "阻断", HOLD: "暂挂",
    CLEAR: "无异议（0 票权）", CONCERNS: "提示关注（0 票权）"
  };
  var VERDICT_CLASS = {
    PASS: "is-ok", SUPPORT: "is-info", CHANGES_REQUESTED: "is-warn",
    BLOCK: "is-err", HOLD: "is-warn",
    CLEAR: "is-ok", CONCERNS: "is-warn"
  };
  var COMPACT_MIN_BAR_PX = 156;
  var COMPACT_GAP_PX = 88;
  var COMPACT_GAP_THRESHOLD_MS = 30 * 60 * 1000;
  var EXT_LABEL_GAP_PX = 6;
  var EXT_LABEL_PREFERRED_PX = 200;
  var EXT_LABEL_MIN_PX = 72;
  var FULL_BAR_MIN_PX = 148;
  var MIN_BAR_PX = 12;

  var state = {
    projectId: "",
    authEpoch: 0,
    legacyNeedsRecheck: false,
    limit: 50,
    zoom: 1,
    order: "latest",
    cursor: null,
    hasMore: false,
    drifted: false,
    reqSeq: 0,
    statsSeq: 0,
    abortCtrl: null,
    appendAbortCtrl: null,
    statsCtrl: null,
    tracks: [],
    spans: [],
    spansById: {},
    endpointToSpan: {},
    flows: [],
    selectedSpanId: "",
    layoutMode: "timeline",
    jumpSeq: 0,
    ignoreFlowClick: false,
    diagnostics: { corrupt: 0, unreadable: 0, unlinked: 0 },
    enabledSources: {
      cli_dispatch: true,
      watched_exec: true,
      mobile_turn: true,
      session_ledger: true,
      plan_review: true,
      project_stage: true,
      trellis_spec: true
    },
    timeRange: { minMs: 0, maxMs: 1 },
    lastLaneWidthPx: 0,
    lastGutterPx: -1,
    viewMode: "task",
    taskApiConfirmed: false,
    pinned: false,
    selectedTaskKey: "",
    selectedRunVersion: "",
    currentTask: null,
    detailRevision: "",
    tasksRevision: "",
    visibilityEpoch: "",
    isViewerMode: false,
    sensitiveMasked: false,
    latestSuccessBaseline: null,
    taskList: [],
    tasksCursor: null,
    tasksHasMore: false,
    historyFilters: { status: "all", q: "", fromMs: "", toMs: "" },
    dag: { nodes: [], edges: [], tentative_links: [] },
    dagNodesById: {},
    dagEdgesById: {},
    spanToNodeId: {},
    selectedNodeId: "",
    selectedEdgeId: "",
    groupMode: "wp",
    collapsedGroups: {},
    dagCollapsed: false,
    dagDisplayMode: "auto",
    tasksSeq: 0,
    tasksCtrl: null,
    probeSeq: 0,
    probeGuardSeq: 0,
    probeGuardTimer: null,
    probeCtrl: null,
    exportSeq: 0,
    exportCtrl: null,
    recheckTimer: null,
    recheckInFlight: null,
    taskOrder: "latest",
    initialDeepLinkDone: false
  };

  function esc(val) {
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function readToken(key) {
    try {
      if (window.sessionStorage) {
        var sVal = window.sessionStorage.getItem(key);
        if (sVal) return sVal;
      }
    } catch (_err1) {}
    try {
      if (window.localStorage) {
        var lVal = window.localStorage.getItem(key);
        if (lVal) return lVal;
      }
    } catch (_err2) {}
    return "";
  }

  function readCookie(name) {
    try {
      var parts = String(document.cookie || "").split(";");
      var prefix = name + "=";
      for (var i = 0; i < parts.length; i++) {
        var part = parts[i].trim();
        if (part.indexOf(prefix) === 0) {
          return decodeURIComponent(part.slice(prefix.length));
        }
      }
    } catch (_err) {}
    return "";
  }

  function readMetaSessionToken() {
    try {
      if (typeof document !== "undefined" && document.querySelector) {
        var node = document.querySelector('meta[name="coop-session-token"]');
        if (node && node.content && String(node.content).trim()) {
          return String(node.content).trim();
        }
      }
    } catch (_err) {
      /* meta read is best effort */
    }
    return "";
  }

  function buildAuthHeaders() {
    var core = (typeof window !== "undefined") ? window.__coopCore : null;
    if (core && typeof core.authHeaders === "function") {
      return core.authHeaders();
    }
    var headers = { Accept: "application/json" };
    var sessionToken = readMetaSessionToken() ||
      readToken("coop_session_token") ||
      (typeof window.coopSessionToken === "string" ? window.coopSessionToken : "") ||
      (typeof window.coop_session_token === "string" ? window.coop_session_token : "");
    var deviceToken = readToken("synodx_device_token") || readCookie("synodx_device_token");
    if (sessionToken) {
      headers["X-Synodx-Session-Token"] = sessionToken;
    }
    if (deviceToken) {
      headers["Authorization"] = "Bearer " + deviceToken;
    }
    return headers;
  }

  function byId(id) {
    return document.getElementById(id);
  }

  var latestShellProjectId = "";

  function activeShellProjectId() {
    var switcher = byId("project-switcher");
    var fromSwitcher = switcher && switcher.value !== undefined && switcher.value !== null
      ? String(switcher.value).trim() : "";
    if (fromSwitcher) return fromSwitcher;
    if (latestShellProjectId) return String(latestShellProjectId).trim();
    return String(state.projectId || "").trim();
  }

  function setStatus(text) {
    var el = byId("trace-status-text");
    if (el) el.textContent = String(text || "");
  }

  function sanitizeFilenamePart(raw) {
    var cleaned = String(raw || "default").replace(/[^a-zA-Z0-9._-]+/g, "-").replace(/^-+|-+$/g, "");
    return cleaned || "default";
  }

  function normalizeStatus(raw) {
    var s = String(raw || "unknown").toLowerCase();
    if (s === "ok" || s === "success" || s === "succeeded" || s === "completed" || s === "done" || s === "merged") return "ok";
    if (s === "failed" || s === "failure" || s === "error" || s === "timed_out" ||
        s === "timeout" || s === "corrupt") return "error";
    if (s === "running" || s === "active" || s === "in_progress") return "running";
    if (s === "paused" || s === "suspended" || s === "resumable" || s === "blocked" ||
        s === "awaiting_approval" || s === "warn" || s === "warning" || s === "drifted") return "warn";
    if (s === "cancelled" || s === "canceled" || s === "queued" || s === "not_started" || s === "stale" ||
        s === "skipped_by_policy" || s === "not_applicable" || s === "unknown") return "unknown";
    return "unknown";
  }

  function toFiniteMs(val) {
    if (typeof val === "number" && isFinite(val)) return val;
    if (typeof val === "string" && val.trim() !== "") {
      var n = Number(val);
      if (isFinite(n)) return n;
      var parsed = Date.parse(val);
      if (isFinite(parsed)) return parsed;
    }
    return null;
  }

  function extractTiming(span) {
    var rawStart = toFiniteMs(span.start_ms);
    if (rawStart === null) rawStart = toFiniteMs(span.ts_ms);
    if (rawStart === null) rawStart = toFiniteMs(span.start_ts);
    if (rawStart === null) rawStart = toFiniteMs(span.started_at);
    var rawEnd = toFiniteMs(span.end_ms);
    if (rawEnd === null) rawEnd = toFiniteMs(span.end_ts);
    if (rawEnd === null) rawEnd = toFiniteMs(span.ended_at);
    var rawDur = toFiniteMs(span.duration_ms);
    var hasDuration = rawDur !== null || (rawStart !== null && rawEnd !== null);
    var start = rawStart;
    var end = rawEnd;
    if (start === null && end !== null && rawDur !== null) start = end - rawDur;
    if (end === null && start !== null && rawDur !== null) end = start + rawDur;
    if (start === null) start = 0;
    if (end === null || end < start) end = start + (rawDur !== null && rawDur >= 0 ? rawDur : 1);
    var dur = rawDur !== null ? rawDur : Math.max(0, end - start);
    return { startMs: start, endMs: end, durationMs: dur, hasDuration: hasDuration };
  }

  function formatDuration(timing) {
    if (!timing || !timing.hasDuration || !isFinite(timing.durationMs)) return "unknown";
    var dur = timing.durationMs;
    if (dur >= 3600000) {
      var h = Math.floor(dur / 3600000);
      var m = Math.floor((dur % 3600000) / 60000);
      var s = Math.floor((dur % 60000) / 1000);
      return h + "h " + m + "m " + s + "s";
    }
    if (dur >= 60000) {
      var mins = Math.floor(dur / 60000);
      var secs = Math.floor((dur % 60000) / 1000);
      return mins + "m " + secs + "s";
    }
    if (dur >= 1000) return (dur / 1000).toFixed(2) + "s";
    return Math.round(dur) + "ms";
  }

  function formatCompactTokens(val) {
    if (typeof val !== "number" || !isFinite(val) || val < 0) return "unknown";
    if (val >= 1000000) return (val / 1000000).toFixed(2) + "M";
    if (val >= 1000) return (val / 1000).toFixed(1) + "K";
    return String(Math.round(val));
  }

  function formatCreditMultiplier(val) {
    if (typeof val !== "number" || !isFinite(val) || val < 0) return "unknown";
    if (val === 0) return "0x（零积分）";
    return String(Number(val.toFixed(4))) + "x";
  }

  function formatRelativeSpan(ms) {
    var val = Number(ms);
    if (!isFinite(val) || val < 0) val = 0;
    if (val < 1000) return Math.round(val) + "ms";
    if (val < 60000) return (val / 1000).toFixed(val < 10000 ? 2 : 1) + "s";
    if (val < 3600000) return (val / 60000).toFixed(1) + "m";
    return (val / 3600000).toFixed(1) + "h";
  }

  function pad2(n) {
    return (n < 10 ? "0" : "") + String(n);
  }

  function formatLocalClock(ms) {
    var val = Number(ms);
    if (!isFinite(val)) return "unknown";
    var d = new Date(val);
    if (!isFinite(d.getTime())) return "unknown";
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) +
      " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  function formatModelValue(val) {
    if (val === null || val === undefined || String(val).trim() === "" || String(val).toLowerCase() === "unknown") {
      return { text: "unknown", unknown: true };
    }
    return { text: String(val), unknown: false };
  }

  function formatTokenUsage(usage) {
    if (usage === null || usage === undefined || usage === "") {
      return { text: "unknown", unknown: true };
    }
    if (typeof usage === "string") {
      return usage.trim().toLowerCase() === "unknown"
        ? { text: "unknown", unknown: true }
        : { text: usage, unknown: false };
    }
    if (typeof usage === "number") {
      return isFinite(usage) ? { text: String(usage) + " tokens", unknown: false } : { text: "unknown", unknown: true };
    }
    if (typeof usage === "object") {
      if (String(usage.usage_source || "").toLowerCase() === "unknown" ||
          String(usage.status || "").toLowerCase() === "unknown") {
        return { text: "unknown", unknown: true };
      }
      var fields = [
        ["in", "input_tokens"],
        ["cached", "cached_input_tokens"],
        ["out", "output_tokens"],
        ["reasoning", "reasoning_tokens"],
        ["total", "total_tokens"]
      ];
      var parts = [];
      for (var i = 0; i < fields.length; i++) {
        var val = usage[fields[i][1]];
        if (typeof val === "number" && isFinite(val)) {
          parts.push(fields[i][0] + " " + String(val));
        }
      }
      if (parts.length === 0) return { text: "unknown", unknown: true };
      var sourceText = String(usage.usage_source || "").trim();
      var suffix = sourceText && sourceText.toLowerCase() !== "unknown" ? " (" + sourceText + ")" : "";
      return { text: parts.join(" / ") + suffix, unknown: false };
    }
    return { text: "unknown", unknown: true };
  }

  function formatCostEstimate(cost) {
    var unknownResult = { text: "unknown", unknown: true, state: "unknown" };
    if (cost === null || cost === undefined || cost === "" ||
        typeof cost !== "object" || Array.isArray(cost)) {
      return unknownResult;
    }
    if (cost.known === false || String(cost.status || "").toLowerCase() === "unknown" ||
        (cost.schema !== undefined && cost.schema !== "cost-estimate/1")) {
      return unknownResult;
    }
    var rawAmt = cost.cost_usd;
    var costSource = cost.cost_source;
    var usageSource = cost.usage_source;
    if (costSource === "free_tier_policy" &&
        typeof rawAmt === "number" && isFinite(rawAmt) && rawAmt === 0 &&
        (usageSource === "runtime_reported" || usageSource === "unknown")) {
      return { text: "$" + rawAmt.toFixed(2) + " (免费策略)", unknown: false, state: "free_tier" };
    }
    if (costSource === "total_tokens_unsplit" && usageSource === "runtime_reported" &&
        (rawAmt === null || rawAmt === undefined)) {
      return { text: "总 Token 未拆分 (无单价估算)", unknown: true, state: "unsplit" };
    }
    if ((costSource === "pricing_table" || costSource === "public_prior_pricing") &&
        usageSource === "runtime_reported" &&
        typeof rawAmt === "number" && isFinite(rawAmt) && rawAmt >= 0) {
      var currency = cost.currency ? String(cost.currency) + " " : "$";
      return {
        text: currency + rawAmt.toFixed(4) + " (" + costSource + ")",
        unknown: false,
        state: "priced"
      };
    }
    if (costSource === "partial" &&
        typeof rawAmt === "number" && isFinite(rawAmt) && rawAmt >= 0) {
      var partialCurrency = cost.currency ? String(cost.currency) + " " : "$";
      return {
        text: partialCurrency + rawAmt.toFixed(4) + " (partial)",
        unknown: false,
        state: "partial"
      };
    }
    if (costSource === undefined && usageSource === undefined &&
        typeof rawAmt === "number" && isFinite(rawAmt) && rawAmt >= 0) {
      var legacyCurrency = cost.currency ? String(cost.currency) + " " : "$";
      return { text: legacyCurrency + rawAmt.toFixed(4), unknown: false, state: "priced" };
    }
    return unknownResult;
  }

  function normalizeFourStateCostCounts(raw, kind) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
    var keys;
    if (kind === "task_usage") {
      keys = ["priced_call_count", "free_tier_call_count", "total_tokens_unsplit_count", "unknown_cost_count"];
    } else if (kind === "cost_breakdown") {
      keys = ["priced_count", "free_tier_count", "total_tokens_unsplit_count", "unknown_count"];
    } else {
      return null;
    }
    var counts = [];
    for (var i = 0; i < keys.length; i++) {
      if (!Object.prototype.hasOwnProperty.call(raw, keys[i])) return null;
      var v = raw[keys[i]];
      if (typeof v !== "number" || !isFinite(v) || !Number.isInteger(v) || v < 0) return null;
      counts.push(v);
    }
    if (!Object.prototype.hasOwnProperty.call(raw, "known_cost_usd")) return null;
    return {
      priced: counts[0], free: counts[1], unsplit: counts[2], unknown: counts[3],
      knownUsd: raw.known_cost_usd
    };
  }

  function formatFourStateCostSummary(raw, kind) {
    var n = normalizeFourStateCostCounts(raw, kind);
    if (!n) return { text: "unknown", unknown: true };
    var priced = n.priced, free = n.free, unsplit = n.unsplit, unknown = n.unknown;
    var known = n.knownUsd;
    if (priced === 0 && free > 0 && unsplit === 0 && unknown === 0) {
      return { text: "$" + (0).toFixed(2) + " (免费策略)", unknown: false };
    }
    if (priced > 0 && unsplit === 0 && unknown === 0) {
      if (typeof known !== "number" || !isFinite(known) || known < 0) {
        return { text: "unknown", unknown: true };
      }
      var fullAmount = known >= 0.0001 ? "$" + known.toFixed(4)
        : (known > 0 ? "< $" + (0.0001).toFixed(4) : "$" + known.toFixed(4) + "（已定价零价）");
      return {
        text: fullAmount + "（已定价 " + priced + " · 免费 " + free + "）",
        unknown: false
      };
    }
    if (unsplit > 0 || unknown > 0) {
      if (priced > 0) {
        var partAmount = "零价条目";
        if (typeof known === "number" && isFinite(known) && known >= 0) {
          if (known >= 0.0001) partAmount = known.toFixed(4) + " USD";
          else if (known > 0) partAmount = "< 0.0001 USD";
        }
        return {
          text: "部分覆盖 · 已定价部分 " + partAmount +
            "（已定价 " + priced + " · 免费 " + free + " · 未拆分 " + unsplit + " · 未知 " + unknown + "）",
          unknown: false
        };
      }
      if (free > 0) {
        return {
          text: "部分覆盖（免费 " + free + " · 未拆分 " + unsplit + " · 未知 " + unknown + "）",
          unknown: false
        };
      }
      if (unsplit > 0) {
        return {
          text: "总 Token 未拆分（未拆分 " + unsplit + " · 未知 " + unknown + "）",
          unknown: false
        };
      }
    }
    return { text: "unknown", unknown: true };
  }

  function formatSkippedPreferred(sd) {
    if (!sd || typeof sd !== "object") return { text: "unknown", unknown: true };
    var raw = sd.skipped_preferred_models;
    if (raw === null || raw === undefined || raw === "") return { text: "unknown", unknown: true };
    if (Array.isArray(raw)) {
      var labels = [];
      for (var i = 0; i < raw.length; i++) {
        var item = raw[i];
        if (item && typeof item === "object") {
          labels.push(String(item.model || item.model_id || item.pool || JSON.stringify(item)));
        } else {
          labels.push(String(item));
        }
      }
      var summary = labels.length > 0 ? " (" + labels.join(", ") + ")" : "";
      return { text: String(raw.length) + summary, unknown: false };
    }
    if (typeof raw === "number" && isFinite(raw)) {
      return { text: String(raw) + " [redacted]", unknown: false };
    }
    if (typeof raw === "object" && raw.redacted === true) {
      var countVal = raw.count !== undefined ? raw.count : (raw.skipped_count !== undefined ? raw.skipped_count : null);
      return typeof countVal === "number" && isFinite(countVal)
        ? { text: String(countVal) + " [redacted]", unknown: false }
        : { text: "unknown", unknown: true };
    }
    return { text: "unknown", unknown: true };
  }

  function formatRosterDriftAlerts(sd) {
    if (!sd || typeof sd !== "object") return { text: "unknown", unknown: true };
    var raw = sd.roster_drift_alerts;
    if (raw === null || raw === undefined || raw === "") return { text: "unknown", unknown: true };
    if (raw && typeof raw === "object" && raw.redacted === true) {
      var countVal = raw.alert_count !== undefined ? raw.alert_count : raw.count;
      if (typeof countVal === "number" && isFinite(countVal)) {
        return { text: String(countVal) + " [redacted]", unknown: false };
      }
      return { text: "unknown", unknown: true };
    }
    if (Array.isArray(raw)) {
      var codes = [];
      for (var i = 0; i < raw.length; i++) {
        var item = raw[i];
        if (item && typeof item === "object") {
          codes.push(String(item.code || item.reason || item.kind || "unknown"));
        } else {
          codes.push(String(item));
        }
      }
      var summary = codes.length > 0 ? ": " + codes.join(", ") : "";
      return { text: String(raw.length) + summary, unknown: false };
    }
    if (typeof raw === "number" && isFinite(raw)) {
      return { text: String(raw), unknown: false };
    }
    return { text: "unknown", unknown: true };
  }

  function formatCostQuotaPolicySource(sd) {
    if (!sd || typeof sd !== "object") return { text: "unknown", unknown: true };
    var raw = sd.cost_quota_policy_source;
    if (raw === null || raw === undefined || String(raw).trim() === "" || String(raw).toLowerCase() === "unknown") {
      return { text: "unknown", unknown: true };
    }
    return { text: String(raw), unknown: false };
  }

  function formatSchedulingWhy(sd) {
    if (sd === null || sd === undefined || sd === "") return { text: "unknown", unknown: true };
    if (typeof sd === "string") {
      return sd.trim().toLowerCase() === "unknown"
        ? { text: "unknown", unknown: true }
        : { text: sd, unknown: false };
    }
    if (typeof sd === "object") {
      var why = sd.why !== undefined ? sd.why : sd.reason_code;
      if (why === null || why === undefined || String(why).trim() === "" || String(why).toLowerCase() === "unknown") {
        return { text: "unknown", unknown: true };
      }
      return { text: String(why), unknown: false };
    }
    return { text: "unknown", unknown: true };
  }

  function getSpanId(span) {
    return String(span.span_id || span.id || "");
  }

  function getSpanSource(span) {
    return String(span.source || span.source_kind || span.track || span.track_id || "unknown");
  }

  function barTitle(span) {
    if (!span) return "Span";
    if (Object.prototype.hasOwnProperty.call(span, "display_title")) {
      var dt = span.display_title;
      if (dt === "" || dt === null) return getSpanId(span) || "span";
      if (typeof dt === "string") return dt || getSpanId(span) || "span";
    }
    return String(span.wp_title || span.task_title ||
      span.label || span.name || getSpanId(span) || "span");
  }

  function roleText(span) {
    if (!span) return "未标注职责";
    var rd = span.raw_detail && typeof span.raw_detail === "object" ? span.raw_detail : {};
    return String(span.role_label || span.role || rd.role || "未标注职责");
  }

  function rawRoleId(span) {
    if (!span) return "";
    var rd = span.raw_detail && typeof span.raw_detail === "object" ? span.raw_detail : {};
    return String(rd.role || span.role || "");
  }

  function isAdvisorySpan(span) {
    if (!span) return false;
    if (span.advisory_only === true) return true;
    var role = String(rawRoleId(span) || span.role || span.role_label || "").trim();
    return /^ADVISORY(?:[-_\d]|$)/i.test(role);
  }

  function advisoryBadgeHtml(span, extraClass) {
    if (!isAdvisorySpan(span)) return "";
    var cls = "trace-advisory-badge" + (extraClass ? " " + extraClass : "");
    return '<span class="' + esc(cls) +
      '" style="display:inline-flex;align-items:center;padding:1px 6px;border:1px dashed var(--status-warn);border-radius:999px;background:var(--status-warn-bg);color:var(--status-warn);font-size:10px;font-weight:600;white-space:nowrap;"' +
      ' title="0 票权顾问（不计入法定人数/无否决权）">0 票权顾问</span>';
  }

  function modelText(span) {
    if (!span) return "unknown";
    var val = span.selected_model || span.configured_model || span.model || span.observed_model_id;
    return formatModelValue(val).text;
  }

  function poolAndModelText(span) {
    if (!span) return "unknown";
    var pool = String(span.pool || "");
    var model = modelText(span);
    if (pool && model !== "unknown") return pool + " · " + model;
    if (pool) return pool;
    return model;
  }

  function formatExecutionAndVerdict(span) {
    var raw = span || {};
    var source = getSpanSource(raw);
    var verdict = String(raw.audit_verdict || "").toUpperCase();
    var verdictText = VERDICT_TEXT[verdict] || "";
    var status = String(raw.status || "").toLowerCase();
    var rd = raw.raw_detail && typeof raw.raw_detail === "object" ? raw.raw_detail : {};
    var execution = EXEC_STATUS_TEXT[status] || "未知";
    if (source === "plan_review") {
      execution = verdictText ? "已提交" : "评审中 / 未知";
    }
    var ok = raw.ok === true || rd.ok === true || status === "ok" ||
      status === "success" || status === "completed" || status === "done" || status === "merged";
    var executionClass = STATUS_BADGE_CLASS[normalizeStatus(status)] || "is-unknown";
    return {
      execution: execution,
      executionClass: executionClass,
      verdict: verdictText,
      verdictClass: VERDICT_CLASS[verdict] || "is-unknown",
      verdictRaw: verdict,
      isPlan: source === "plan_review",
      status: status,
      ok: ok
    };
  }

  function computeBarDensity(barPx) {
    var px = Number(barPx);
    if (!isFinite(px) || px < 64) return "compact";
    if (px < 148) return "label";
    return "full";
  }

  function isUntimed(timing) {
    return Boolean(timing) && !timing.hasDuration && timing.startMs === 0;
  }

  function formatSpanTimeRange(timing) {
    if (isUntimed(timing)) return "无时序";
    return formatLocalClock(timing.startMs) + " → " + formatLocalClock(timing.endMs) +
      " · " + formatDuration(timing);
  }

  function buildSpanTooltip(span, timing) {
    var ev = formatExecutionAndVerdict(span);
    var tm = timing || extractTiming(span);
    var untimed = isUntimed(tm);
    var title = barTitle(span);
    var label = String(span.label || getSpanId(span) || "");
    var hasExplicitEmptyDisplayTitle =
      Object.prototype.hasOwnProperty.call(span, "display_title") &&
      !(typeof span.display_title === "string" && span.display_title);
    var lines = [
      "任务包：" + title,
      "职责：" + roleText(span),
      "执行状态：" + ev.execution,
      "治理结论：" + (ev.verdict || "未知")
    ];
    if (isAdvisorySpan(span)) {
      lines.push("投票权：0（0 票权顾问，不计入法定人数/无否决权）");
    }
    if (!hasExplicitEmptyDisplayTitle && label && label !== title) {
      lines.push("语义名：" + label);
    }
    lines.push("模型：" + modelText(span));
    if (span.pool) lines.push("源池：" + String(span.pool));
    lines.push("开始：" + (untimed ? "无时序" : formatLocalClock(tm.startMs)));
    lines.push("结束：" + (untimed ? "无时序" : formatLocalClock(tm.endMs)));
    lines.push("耗时：" + formatDuration(tm));
    return lines.join("\n");
  }

  function sliceDisplay(span) {
    var name = String(span.slice_title || span.slice_name || "");
    var id = String(span.slice_id || "");
    if (name && id) return name + " (" + id + ")";
    return name || id || "未标注切片";
  }

  function renderKvRow(key, formatted) {
    var cls = formatted.unknown ? "trace-kv-val trace-unknown-val" : "trace-kv-val";
    return (
      '<div class="trace-kv-row" data-field="' + esc(key) + '">' +
      '<span class="trace-kv-key">' + esc(key) + '</span>' +
      '<span class="' + cls + '">' + esc(formatted.text) + '</span>' +
      '</div>'
    );
  }

  function renderEvidenceHtml(evidence) {
    var ev = (evidence && typeof evidence === "object") ? evidence : {};
    var items = [];
    for (var i = 0; i < EVIDENCE_KEYS.length; i++) {
      var key = EVIDENCE_KEYS[i];
      var raw = Object.prototype.hasOwnProperty.call(ev, key) ? ev[key] : undefined;
      var cls = "is-unknown";
      var text = "unknown";
      if (raw === false || raw === "missing" || (raw && typeof raw === "object" && raw.present === false)) {
        cls = "is-missing";
        text = "missing";
      } else if (raw === true) {
        cls = "is-present";
        text = "present";
      } else if (typeof raw === "string" && raw.trim() !== "" && raw.trim().toLowerCase() !== "unknown") {
        cls = "is-present";
        text = raw.trim().slice(0, 18);
      } else if (raw && typeof raw === "object") {
        var refVal = raw.ref || raw.commit || raw.id || raw.status || "";
        if (refVal && String(refVal).toLowerCase() !== "unknown") {
          cls = "is-present";
          text = String(refVal).slice(0, 18);
        } else if (raw.present === true) {
          cls = "is-present";
          text = "present";
        }
      }
      items.push(
        '<div class="trace-evidence-badge ' + cls + '" data-evidence="' + esc(key) + '">' +
        '<span class="trace-evidence-key">' + esc(key) + '</span>' +
        '<span class="trace-evidence-val">' + esc(text) + '</span>' +
        '</div>'
      );
    }
    return items.join("");
  }

  function findConnectedFlows(span) {
    if (!span) return { flows: [], linkedSpanIds: {} };
    var sid = getSpanId(span);
    var ep = span.endpoint_id ? String(span.endpoint_id) : "";
    var matched = [];
    var linked = {};
    if (sid) linked[sid] = true;
    for (var i = 0; i < state.flows.length; i++) {
      var flow = state.flows[i];
      var fromId = String(flow.from_endpoint_id || "");
      var toId = String(flow.to_endpoint_id || "");
      var touchesFrom = (fromId && (fromId === sid || (ep && fromId === ep)));
      var touchesTo = (toId && (toId === sid || (ep && toId === ep)));
      if (touchesFrom || touchesTo) {
        matched.push(flow);
        if (fromId) linked[state.endpointToSpan[fromId] || fromId] = true;
        if (toId) linked[state.endpointToSpan[toId] || toId] = true;
      }
    }
    return { flows: matched, linkedSpanIds: linked };
  }

  function isAuditSpan(span) {
    if (!span) return false;
    if (getSpanSource(span) === "plan_review") return true;
    if (String(span.audit_verdict || "").trim() !== "") return true;
    if (isAdvisorySpan(span)) return true;
    var role = String(rawRoleId(span) || span.role || roleText(span) || "").toUpperCase();
    return /(REVIEW|SUPERVISOR|SUP|AUDIT|PLAN)/.test(role) || /(评审|监督|审计)/.test(role);
  }

  function spanTableSubtitle(span, isAudit) {
    if (!isAudit) return sliceDisplay(span);
    var wp = String(span && span.wp_id || "").trim();
    var slice = sliceDisplay(span);
    if (wp && slice) return wp + " · " + slice;
    return wp || slice;
  }

  function spanUsageCostCellText(span) {
    if (state.isViewerMode) return "[redacted]";
    var tu = span && span.token_usage && typeof span.token_usage === "object" ? span.token_usage : null;
    var tokenVal = typeof (span && span.token_usage) === "number" ? span.token_usage : (tu ? tu.total_tokens : null);
    var tokenText = formatCompactTokens(tokenVal);
    var costText = formatCostEstimate(span ? span.cost_estimate : null).text;
    var multText = formatCreditMultiplier(span ? span.credit_multiplier : null);
    return tokenText + " · " + costText + " · " + multText;
  }

  function renderSpanTable(spans) {
    var wrap = byId("trace-span-table-wrap");
    if (!wrap) return;
    var list = Array.isArray(spans) ? spans : [];
    if (list.length === 0) {
      wrap.hidden = true;
      wrap.innerHTML = "";
      return;
    }
    var rows = [];
    for (var i = 0; i < list.length; i++) {
      var span = list[i];
      var sid = getSpanId(span);
      var ev = formatExecutionAndVerdict(span);
      var tm = extractTiming(span);
      var selected = Boolean(state.selectedSpanId) && sid === state.selectedSpanId;
      var execCls = ev.executionClass;
      var timeText = formatSpanTimeRange(tm);
      var auditRow = isAuditSpan(span);
      var verdictCell = auditRow
        ? '<span class="trace-badge ' + ev.verdictClass + '">' + esc(ev.verdict || "未知") + '</span>'
        : '<span class="trace-unknown-val">—</span>';
      rows.push(
        '<tr class="trace-span-row' + (selected ? ' is-selected' : '') +
        '" data-span-id="' + esc(sid) + '" title="' + esc(buildSpanTooltip(span, tm)) + '">' +
        '<td><span class="trace-span-title">' + esc(barTitle(span)) + '</span>' +
        '<span class="trace-span-subtitle">' + esc(spanTableSubtitle(span, auditRow)) + '</span></td>' +
        '<td><span class="trace-role-cell">' + esc(roleText(span)) +
        advisoryBadgeHtml(span, "trace-badge") + '</span></td>' +
        '<td><span class="trace-badge ' + execCls + '">' + esc(ev.execution) + '</span></td>' +
        '<td>' + verdictCell + '</td>' +
        '<td><span class="trace-span-pool trace-span-model">' + esc(poolAndModelText(span)) + '</span></td>' +
        '<td class="trace-span-time">' + esc(timeText) + '</td>' +
        '<td class="trace-span-usage">' + esc(spanUsageCostCellText(span)) + '</td></tr>'
      );
    }
    wrap.hidden = false;
    wrap.innerHTML =
      '<table id="trace-span-table" class="trace-span-table"><thead><tr>' +
      '<th>任务包 / 执行内容</th><th>职责</th><th>执行状态</th>' +
      '<th>治理结论</th><th>源池 / 模型</th><th>时间与耗时</th>' +
      '<th>Token / 成本 / 倍率</th></tr></thead><tbody>' +
      rows.join("") + '</tbody></table>';
  }

  function renderInspectorTaskContext(span) {
    if (!span) return "";
    var ev = formatExecutionAndVerdict(span);
    var tm = extractTiming(span);
    var planId = String(span.plan_id || "");
    var rd = span.raw_detail && typeof span.raw_detail === "object" ? span.raw_detail : {};
    var execCls = ev.executionClass;
    var parts = [];
    parts.push('<div id="trace-task-context" class="trace-inspector-section trace-task-context" data-section="task-context">');
    parts.push('<h4 class="trace-section-heading">任务详情（Task Context）</h4>');
    parts.push('<div class="trace-task-context-title">' + esc(barTitle(span)) + '</div>');
    var pm = poolAndModelText(span);
    var pmText = pm && pm !== "unknown" ? ' · ' + esc(pm) : '';
    parts.push('<div class="trace-task-context-subtitle">' + esc(roleText(span)) + pmText +
      ' · <span class="trace-badge ' + execCls + '">' + esc(ev.execution) + '</span>' +
      ' · <span class="trace-badge ' + ev.verdictClass + '">' + esc(ev.verdict || "未知") + '</span>' +
      (advisoryBadgeHtml(span, "trace-badge") ? ' · ' + advisoryBadgeHtml(span, "trace-badge") : '') +
      ' · ' + esc(formatDuration(tm)) + '</div>');
    parts.push(renderKvRow("任务包 / 摘要", {
      text: String(span.task_summary || span.wp_title || barTitle(span)),
      unknown: !span.task_summary && !span.wp_title
    }));
    parts.push(renderKvRow("所属切片", {
      text: sliceDisplay(span), unknown: !span.slice_id && !span.slice_title
    }));
    parts.push(renderKvRow("绑定方案", { text: planId || "未绑定", unknown: !planId }));
    if (planId && !state.isViewerMode) {
      parts.push('<button type="button" id="trace-jump-plan-review" class="trace-jump-btn">' +
        '查看计划交叉评审 ↗</button>');
    }
    parts.push('<div id="trace-jump-notice" class="trace-jump-notice" role="status" hidden></div>');
    parts.push(renderKvRow("执行时间", {
      text: isUntimed(tm)
        ? "无时序"
        : formatLocalClock(tm.startMs) + " → " + formatLocalClock(tm.endMs),
      unknown: isUntimed(tm)
    }));
    parts.push(renderKvRow("审监结论", { text: ev.verdict || "未知", unknown: !ev.verdict }));
    if (!ev.ok) {
      var reason = String(span.error || span.error_code || rd.error_code || "");
      if (reason || !ev.isPlan) {
        parts.push(renderKvRow("错误原因", {
          text: reason || "unknown",
          unknown: !reason
        }));
      }
    }
    var tech = [span.source || span.source_kind, span.wp_id, rawRoleId(span) || roleText(span), span.pool, span.source_record_id]
      .filter(function (v, i, arr) { return v !== undefined && v !== null && String(v) !== "" && arr.indexOf(v) === i; })
      .join(" · ");
    parts.push(renderKvRow("技术标识", { text: tech || "unknown", unknown: !tech }));
    parts.push('</div>');
    return parts.join("");
  }

  function jumpToPlanReview(span) {
    if (!span) return Promise.resolve(false);
    var planId = String(span.plan_id || "");
    if (!planId) return Promise.resolve(false);
    var capturedProjectId = activeShellProjectId();
    var capturedSpanId = String(state.selectedSpanId || "");
    var jumpSeq = ++state.jumpSeq;
    function isCurrent() {
      return jumpSeq === state.jumpSeq &&
        activeShellProjectId() === capturedProjectId &&
        String(state.selectedSpanId || "") === capturedSpanId;
    }
    function showNotice(text) {
      if (!isCurrent()) return false;
      var notice = byId("trace-jump-notice");
      if (!notice) return false;
      notice.textContent = String(text || "");
      notice.hidden = !text;
      return true;
    }
    function finish(sha) {
      if (!isCurrent()) return false;
      var tab = document.querySelector ? document.querySelector('[data-flow-view="plan-review"]') : null;
      if (!isCurrent()) return false;
      var previousIgnore = state.ignoreFlowClick;
      state.ignoreFlowClick = true;
      try {
        if (tab && typeof tab.click === "function") tab.click();
      } finally {
        state.ignoreFlowClick = previousIgnore;
      }
      if (!isCurrent()) return false;
      var ui = window.__coopPlanReviewUI;
      if (ui && typeof ui.loadPlan === "function") ui.loadPlan(planId, sha);
      return true;
    }
    function failure(text) {
      showNotice(text);
      return false;
    }
    function verifyPayload(payload) {
      if (!isCurrent()) return false;
      if (!payload || typeof payload !== "object") return failure("计划详情响应为空，已中止跳转");
      if (payload.complete_scan !== true || payload.unverified_plan_id_uniqueness) {
        return failure("计划扫描不完整，已中止跳转");
      }
      if (payload.ambiguous_plan_id) return failure("计划存在版本冲突或歧义，已中止跳转");
      if (payload.plan === null) return failure("计划详情缺失，已中止跳转");
      if (String(payload.plan_id || "") !== planId) return failure("计划标识不匹配，已中止跳转");
      var anchor = payload.semantic_anchor && typeof payload.semantic_anchor === "object"
        ? payload.semantic_anchor : {};
      var verifiedSha = String(payload.plan_sha256 || anchor.plan_sha256 || "");
      if (!verifiedSha) return failure("未找到可核验的版本摘要，已中止跳转");
      return finish(verifiedSha);
    }
    var sha = String(span.plan_anchor_digest || "");
    if (sha) {
      showNotice("");
      if (!isCurrent()) return Promise.resolve(false);
      return Promise.resolve(finish(sha));
    }
    showNotice("");
    if (!isCurrent()) return Promise.resolve(false);
    var url = "/api/v1/plan-reviews/" + encodeURIComponent(planId) +
      "?project=" + encodeURIComponent(capturedProjectId);
    return fetch(url, { method: "GET", headers: buildAuthHeaders() })
      .then(function (resp) {
        if (!isCurrent()) return false;
        if (!resp || !resp.ok) {
          return failure("计划详情请求失败 (HTTP " + (resp ? resp.status : "unknown") + ")");
        }
        return resp.json().then(function (payload) {
          return verifyPayload(payload);
        });
      })
      .catch(function () {
        if (!isCurrent()) return false;
        return failure("计划详情请求异常，已中止跳转");
      });
  }

  function computeCompactLayout(groups, baseLanePx, zoom, rangeMs, gutterPx) {
    var out = [];
    var maxGroupX = 0;
    var z = Math.max(1, zoom);
    for (var g = 0; g < groups.length; g++) {
      var grp = groups[g];
      var items = [];
      out.push({
        key: grp.key, label: grp.label, trackLabel: grp.trackLabel,
        items: items, rowCount: 1
      });
      var entries = [];
      for (var i = 0; i < grp.spans.length; i++) {
        var sp = grp.spans[i];
        entries.push({ span: sp, sid: getSpanId(sp), timing: extractTiming(sp) });
      }
      entries.sort(function (a, b) {
        if (a.timing.startMs !== b.timing.startMs) return a.timing.startMs - b.timing.startMs;
        if (a.timing.endMs !== b.timing.endMs) return a.timing.endMs - b.timing.endMs;
        return a.sid < b.sid ? -1 : (a.sid > b.sid ? 1 : 0);
      });
      var x = 0;
      var prevEnd = null;
      for (var j = 0; j < entries.length; j++) {
        var entry = entries[j];
        var tm = entry.timing;
        var gapText = "";
        if (prevEnd !== null && tm.startMs - prevEnd > COMPACT_GAP_THRESHOLD_MS) {
          gapText = "空闲 " + formatRelativeSpan(tm.startMs - prevEnd);
          x += COMPACT_GAP_PX;
        }
        var realPx = (tm.durationMs / Math.max(1, rangeMs)) * baseLanePx * z;
        var widthPx = Math.max(COMPACT_MIN_BAR_PX, Math.min(360, realPx));
        items.push({
          span: entry.span, sid: entry.sid, timing: tm,
          leftPx: x, widthPx: widthPx, gapText: gapText, subRow: 0
        });
        x += widthPx;
        prevEnd = prevEnd === null ? tm.endMs : Math.max(prevEnd, tm.endMs);
      }
      maxGroupX = Math.max(maxGroupX, x);
    }
    var totalWidthPx = Math.max(baseLanePx, maxGroupX);
    return {
      groups: out,
      totalWidthPx: totalWidthPx,
      innerWidthPx: totalWidthPx + gutterPx
    };
  }

  function renderBarHtml(item, conn, density, leftCss, widthCss, topPx, hasExt) {
    var span = item.span;
    var sid = item.sid;
    var status = normalizeStatus(span.status);
    var cls = "trace-bar";
    if (state.selectedSpanId) {
      if (sid === state.selectedSpanId) cls += " is-selected";
      else if (conn.linkedSpanIds[sid]) cls += " is-flow-linked";
      else cls += " is-dimmed";
    }
    var labelCls = density === "compact" ? "trace-bar-label sr-only" : "trace-bar-label";
    var durCls = density === "full" ? "trace-bar-dur" : "trace-bar-dur sr-only";
    if (hasExt) {
      labelCls = "trace-bar-label sr-only";
      durCls = "trace-bar-dur sr-only";
    }
    var extraAttr = hasExt ? ' data-has-ext-label="1"' : "";
    return '<button type="button" class="' + cls + '" data-span-id="' + esc(sid) +
      '" data-sub-row="' + esc(String(item.subRow)) + '" data-status="' + esc(status) +
      '" data-density="' + density + '"' + extraAttr +
      ' style="left:' + leftCss + ';width:' + widthCss +
      ';top:' + topPx + 'px;" title="' + esc(buildSpanTooltip(span, item.timing)) + '">' +
      '<span class="' + labelCls + '">' + esc(barTitle(span)) + '</span>' +
      advisoryBadgeHtml(span) +
      '<span class="' + durCls + '">' + esc(formatDuration(item.timing)) + '</span></button>';
  }

  function renderExtLabelHtml(item, conn, topPx) {
    var span = item.span;
    var sid = item.sid;
    var cls = "trace-ext-label";
    if (item.extSide === "left") cls += " is-left";
    if (state.selectedSpanId) {
      if (sid === state.selectedSpanId) cls += " is-selected";
      else if (conn.linkedSpanIds[sid]) cls += " is-flow-linked";
      else cls += " is-dimmed";
    }
    return '<span class="' + cls + '" aria-hidden="true" data-span-id="' + esc(sid) +
      '" data-ext-for="' + esc(sid) + '" style="left:' + item.extLeftPct.toFixed(4) +
      '%;width:' + item.extWidthPct.toFixed(4) + '%;top:' + topPx +
      'px;" title="' + esc(buildSpanTooltip(span, item.timing)) + '">' +
      '<span class="trace-ext-text">' + esc(barTitle(span)) + '</span>' +
      '<span class="trace-ext-dur">' + esc(formatDuration(item.timing)) + '</span></span>';
  }

  function renderInspectorFlowsHtml(span) {
    var conn = findConnectedFlows(span);
    if (conn.flows.length === 0) {
      return '<li class="trace-flow-item trace-unknown-val">No linked causal flows.</li>';
    }
    var fItems = [];
    for (var i = 0; i < conn.flows.length; i++) {
      var fl = conn.flows[i];
      var rel = String(fl.relation_type || "unknown");
      var fromEp = String(fl.from_endpoint_id || "unknown");
      var toEp = String(fl.to_endpoint_id || "unknown");
      var evVer = (fl.evidence_version !== undefined && fl.evidence_version !== null && fl.evidence_version !== "")
        ? String(fl.evidence_version)
        : "unknown";
      fItems.push(
        '<li class="trace-flow-item">' +
        '<div class="trace-flow-rel">' + esc(rel) + '</div>' +
        '<div>' + esc(fromEp) + ' -&gt; ' + esc(toEp) + '</div>' +
        '<div class="trace-kv-key">evidence_version: ' + esc(evVer) + '</div>' +
        '</li>'
      );
    }
    return fItems.join("");
  }

  function renderInspector(span, dagNodeOpt) {
    var panel = byId("trace-span-inspector");
    if (!panel) return;
    var dagNode = dagNodeOpt ||
      (state.selectedNodeId ? state.dagNodesById[state.selectedNodeId] : null) ||
      (span && state.spanToNodeId[getSpanId(span)] ? state.dagNodesById[state.spanToNodeId[getSpanId(span)]] : null);
    if (!span && dagNode && state.viewMode === "task") {
      var nNorm = normalizeStatus(dagNode.status);
      var nCls = STATUS_BADGE_CLASS[nNorm] || "is-unknown";
      var nText = EXEC_STATUS_TEXT[String(dagNode.status || "").toLowerCase()] || String(dagNode.status || "unknown");
      panel.innerHTML =
        '<div class="trace-inspector-header"><h3 class="trace-inspector-title">' + esc(dagNodeTitle(dagNode) || dagNode.node_id) + '</h3>' +
        '<div class="trace-inspector-subtitle">' + esc(dagNode.group_label || dagNode.group_id || "") +
        ' · <span class="trace-badge ' + nCls + '">' + esc(nText) + '</span></div></div>' + renderDagInspectorSection(dagNode);
      return;
    }
    if (!span) {
      panel.innerHTML =
        '<div class="trace-inspector-header"><h3 class="trace-inspector-title">Span Inspector</h3>' +
        '<div class="trace-inspector-subtitle trace-unknown-val">选择 Span 以查看任务详情</div></div>' +
        '<div class="trace-inspector-section"><h4 class="trace-section-heading">Model Attribution</h4><div class="trace-kv-list">' +
        renderKvRow("configured_model", { text: "unknown", unknown: true }) +
        renderKvRow("selected_model", { text: "unknown", unknown: true }) +
        renderKvRow("observed_model_id", { text: "unknown", unknown: true }) + '</div></div>' +
        '<div class="trace-inspector-section"><h4 class="trace-section-heading">s5_evidence</h4><div class="trace-evidence-grid">' +
        renderEvidenceHtml(null) + '</div></div>' +
        '<div class="trace-inspector-section"><h4 class="trace-section-heading">Usage &amp; Cost</h4><div class="trace-kv-list">' +
        renderKvRow("token_usage", { text: "unknown", unknown: true }) +
        renderKvRow("cost_estimate", { text: "unknown", unknown: true }) +
        renderKvRow("credit_multiplier", { text: "unknown", unknown: true }) + '</div></div>' +
        '<div class="trace-inspector-section"><h4 class="trace-section-heading">scheduling_decision</h4><div class="trace-kv-list">' +
        renderKvRow("why", { text: "unknown", unknown: true }) +
        renderKvRow("skipped_preferred", { text: "unknown", unknown: true }) +
        renderKvRow("roster_drift_alerts", { text: "unknown", unknown: true }) +
        renderKvRow("cost_quota_policy_source", { text: "unknown", unknown: true }) + '</div></div>' +
        '<div class="trace-inspector-section"><h4 class="trace-section-heading">Causal Flows</h4><ul class="trace-flow-list">' +
        '<li class="trace-flow-item trace-unknown-val">Select a span to inspect causal flows.</li></ul></div>';
      return;
    }
    var timing = extractTiming(span);
    var title = barTitle(span);
    var verdict = formatExecutionAndVerdict(span);
    var pm = poolAndModelText(span);
    var pmText = pm && pm !== "unknown" ? ' · ' + esc(pm) : '';
    var creditInfo;
    if (state.isViewerMode) {
      creditInfo = { text: "[redacted]", unknown: false };
    } else {
      var cmText = formatCreditMultiplier(span.credit_multiplier);
      creditInfo = { text: cmText, unknown: cmText === "unknown" };
    }
    var dagSectionHtml = (state.viewMode === "task" && dagNode) ? renderDagInspectorSection(dagNode) : "";
    panel.innerHTML =
      '<div class="trace-inspector-header"><h3 class="trace-inspector-title">' + esc(title) + '</h3>' +
      '<div class="trace-inspector-subtitle">' + esc(roleText(span)) + pmText +
      ' · <span class="trace-badge ' + verdict.executionClass + '">' + esc(verdict.execution) + '</span>' +
      ' · <span class="trace-badge ' + verdict.verdictClass + '">' + esc(verdict.verdict || "未知") + '</span>' +
      (advisoryBadgeHtml(span, "trace-badge") ? ' · ' + advisoryBadgeHtml(span, "trace-badge") : '') +
      ' · <span class="trace-duration">' + esc(formatDuration(timing)) + '</span></div></div>' +
      renderInspectorTaskContext(span) + dagSectionHtml +
      '<div class="trace-inspector-section"><h4 class="trace-section-heading">Model Attribution</h4><div class="trace-kv-list">' +
      renderKvRow("configured_model", formatModelValue(span.configured_model)) +
      renderKvRow("selected_model", formatModelValue(span.selected_model)) +
      renderKvRow("observed_model_id", formatModelValue(span.observed_model_id)) + '</div></div>' +
      '<div class="trace-inspector-section"><h4 class="trace-section-heading">s5_evidence</h4><div class="trace-evidence-grid">' +
      renderEvidenceHtml(span.s5_evidence) + '</div></div>' +
      '<div class="trace-inspector-section"><h4 class="trace-section-heading">Usage &amp; Cost</h4><div class="trace-kv-list">' +
      renderKvRow("token_usage", formatTokenUsage(span.token_usage)) +
      renderKvRow("cost_estimate", formatCostEstimate(span.cost_estimate)) +
      renderKvRow("credit_multiplier", creditInfo) + '</div></div>' +
      '<div class="trace-inspector-section"><h4 class="trace-section-heading">scheduling_decision</h4><div class="trace-kv-list">' +
      renderKvRow("why", formatSchedulingWhy(span.scheduling_decision)) +
      renderKvRow("skipped_preferred", formatSkippedPreferred(span.scheduling_decision)) +
      renderKvRow("roster_drift_alerts", formatRosterDriftAlerts(span.scheduling_decision)) +
      renderKvRow("cost_quota_policy_source", formatCostQuotaPolicySource(span.scheduling_decision)) + '</div></div>' +
      '<div class="trace-inspector-section"><h4 class="trace-section-heading">Causal Flows</h4><ul class="trace-flow-list">' +
      renderInspectorFlowsHtml(span) + '</ul></div>';
    var jumpBtn = byId("trace-jump-plan-review");
    if (jumpBtn) jumpBtn.addEventListener("click", function () { jumpToPlanReview(span); });
  }

  function isNonEmptyStr(val) {
    return typeof val === "string" && val.trim() !== "";
  }

  function isFiniteNonNeg(val) {
    return typeof val === "number" && isFinite(val) && val >= 0;
  }

  function validateTasksPayload(payload, expectedProject) {
    if (!payload || typeof payload !== "object") return "任务列表响应为空";
    if (payload.schema !== "synodx-trace-tasks/1") return "任务列表 schema 不兼容 (" + String(payload.schema || "missing") + ")";
    if (expectedProject && payload.project_id !== expectedProject) return "任务列表项目不匹配";
    if (!isNonEmptyStr(payload.visibility_epoch)) return "任务列表缺少 visibility_epoch";
    if (!isNonEmptyStr(payload.projection_revision)) return "任务列表缺少 projection_revision";
    if (!Array.isArray(payload.items)) return "任务列表缺少 items";
    if (!payload.pagination || typeof payload.pagination !== "object") return "任务列表缺少 pagination";
    return null;
  }

  function validateTaskTimelinePayload(payload, expectedProject, expectedTaskKey, expectedRunVersion, expectedDetailRev) {
    if (!payload || typeof payload !== "object") return "任务详情响应为空";
    if (payload.schema !== "synodx-trace-task-timeline/1") return "任务详情 schema 不兼容 (" + String(payload.schema || "missing") + ")";
    if (expectedProject && payload.project_id !== expectedProject) return "任务详情项目不匹配";
    if (!isNonEmptyStr(payload.visibility_epoch)) return "任务详情缺少 visibility_epoch";
    if (!isNonEmptyStr(payload.projection_revision)) return "任务详情缺少 projection_revision";
    if (!payload.task || typeof payload.task !== "object") return "任务详情缺少 task";
    if (expectedTaskKey && payload.task.task_key !== expectedTaskKey) return "任务详情 task_key 错位";
    if (expectedRunVersion && payload.task.run_version !== expectedRunVersion) return "任务详情 run_version 错位";
    if (expectedDetailRev && payload.projection_revision !== expectedDetailRev) return "分页版本漂移";
    if (!payload.dag || !Array.isArray(payload.dag.nodes) || !Array.isArray(payload.dag.edges) || !Array.isArray(payload.dag.tentative_links)) {
      return "任务详情缺少完整 dag 结构";
    }
    if (!Array.isArray(payload.tracks) || !Array.isArray(payload.spans) || !Array.isArray(payload.flows)) {
      return "任务详情缺少 tracks/spans/flows";
    }
    if (!payload.pagination || typeof payload.pagination !== "object" || !payload.diagnostics || typeof payload.diagnostics !== "object") {
      return "任务详情缺少 pagination/diagnostics";
    }
    return null;
  }

  function validateTaskExportPayload(payload, expected) {
    if (!payload || typeof payload !== "object") return "导出响应为空";
    if (payload.schema !== "chrome-trace-event/1") return "导出 schema 不兼容";
    if (!isNonEmptyStr(payload.visibility_epoch)) return "导出缺少 visibility_epoch";
    var scope = payload.task_scope;
    if (!scope || typeof scope !== "object") return "导出缺少 task_scope，已拒绝下载";
    if (scope.project_id !== expected.project_id || scope.task_key !== expected.task_key ||
        scope.run_version !== expected.run_version || scope.projection_revision !== expected.projection_revision ||
        scope.order !== expected.order) {
      return "导出 task_scope 与当前选择或版本不一致，已拒绝下载";
    }
    if (!Array.isArray(scope.sources)) return "导出 task_scope.sources 无效";
    var expSrc = expected.sources.slice().sort().join(",");
    var gotSrc = scope.sources.slice().sort().join(",");
    if (expSrc !== gotSrc) return "导出 task_scope.sources 与当前筛选不一致";
    return null;
  }

  function detectViewerTaskMode(payload) {
    if (!payload || typeof payload !== "object") return false;
    var nodes = payload.dag && Array.isArray(payload.dag.nodes) ? payload.dag.nodes : [];
    var tracks = Array.isArray(payload.tracks) ? payload.tracks : [];
    var spans = Array.isArray(payload.spans) ? payload.spans : [];
    var bySrc = payload.diagnostics && payload.diagnostics.by_source && typeof payload.diagnostics.by_source === "object"
      ? payload.diagnostics.by_source : null;
    var noPluginTracks = tracks.length > 0 && tracks.every(function (t) { return !t.plugin_id && !t.kind; });
    var noSourceSpans = spans.length > 0 && spans.every(function (s) { return !s.source_kind && !s.source_record_id; });
    var allRestricted = nodes.length > 0 && nodes.every(function (n) { return n.group_kind === "restricted"; });
    return Boolean(noPluginTracks || noSourceSpans || (allRestricted && bySrc && Object.keys(bySrc).length === 0));
  }

  function applyViewerFilterState(isViewer) {
    state.isViewerMode = Boolean(isViewer);
    var root = byId("trace-timeline-panel");
    if (root && root.querySelectorAll) {
      var boxes = root.querySelectorAll(".trace-source-filter");
      for (var i = 0; i < boxes.length; i++) {
        boxes[i].disabled = state.isViewerMode;
        if (state.isViewerMode) {
          boxes[i].checked = true;
          var src = boxes[i].getAttribute("data-source") || boxes[i].value;
          if (src) state.enabledSources[src] = true;
        }
      }
    }
    updateExportButtonState();
  }

  function taskWallMs(task) {
    if (!task || typeof task !== "object") return null;
    if (isFiniteNonNeg(task.started_at_ms) && isFiniteNonNeg(task.finished_at_ms) &&
        task.finished_at_ms >= task.started_at_ms) {
      return task.finished_at_ms - task.started_at_ms;
    }
    return null;
  }

  function formatTaskWallText(task) {
    var ms = taskWallMs(task);
    if (ms === null) return "unknown";
    return formatDuration({ hasDuration: true, durationMs: ms });
  }

  function taskObservedDurationMs(task) {
    if (!task || typeof task !== "object") return null;
    if (isFiniteNonNeg(task.observed_duration_ms)) return task.observed_duration_ms;
    if (isFiniteNonNeg(task.observed_started_at_ms) && isFiniteNonNeg(task.observed_finished_at_ms) &&
        task.observed_finished_at_ms >= task.observed_started_at_ms) {
      return task.observed_finished_at_ms - task.observed_started_at_ms;
    }
    return null;
  }

  function taskDurationDisplay(task) {
    var t = task && typeof task === "object" ? task : {};
    var wallMs = taskWallMs(t);
    var viewer = Boolean(state.isViewerMode);
    var terminalSource = t.terminal_source ? String(t.terminal_source) : "";
    if (wallMs !== null) {
      var wallText = formatDuration({ hasDuration: true, durationMs: wallMs });
      if (viewer || (!terminalSource && !t.time_source)) {
        return { label: "任务时间跨度", value: wallText };
      }
      if (terminalSource === "result_md_declared") {
        return { label: "已合入 · 观测跨度", value: wallText };
      }
      if (terminalSource) {
        return { label: "本任务墙钟耗时", value: wallText };
      }
    }
    if (!viewer && !isFiniteNonNeg(t.finished_at_ms)) {
      var obsMs = taskObservedDurationMs(t);
      if (obsMs !== null) {
        return {
          label: "观测跨度（未宣称终态）",
          value: formatDuration({ hasDuration: true, durationMs: obsMs })
        };
      }
    }
    return { label: "任务时间跨度", value: "unknown" };
  }

  function taskStatusLabel(status) {
    var key = String(status || "unknown").toLowerCase();
    return TASK_STATUS_TEXT[key] || EXEC_STATUS_TEXT[key] || "未知";
  }

  function taskBaselineKey(task) {
    if (!task || typeof task !== "object") return null;
    if (!isNonEmptyStr(task.task_key) || !isNonEmptyStr(task.run_version)) return null;
    return {
      task_key: String(task.task_key),
      run_version: String(task.run_version),
      finished_at_ms: isFiniteNonNeg(task.finished_at_ms) ? task.finished_at_ms : null
    };
  }

  function isNewerSucceededTask(prev, next) {
    if (!next) return false;
    if (!prev) return true;
    if (prev.task_key === next.task_key && prev.run_version === next.run_version &&
        prev.finished_at_ms === next.finished_at_ms) {
      return false;
    }
    if (isFiniteNonNeg(prev.finished_at_ms) && isFiniteNonNeg(next.finished_at_ms)) {
      if (next.finished_at_ms < prev.finished_at_ms) return false;
    }
    return true;
  }

  function showContractBanner(message, opts) {
    var options = opts || {};
    var banner = byId("trace-contract-banner");
    var textEl = byId("trace-contract-banner-text");
    if (!banner) return;
    if (!message) {
      banner.hidden = true;
      if (textEl) textEl.textContent = "";
      return;
    }
    banner.hidden = false;
    if (banner.classList) {
      banner.classList.toggle("is-err", options.severity === "error");
      banner.classList.toggle("is-warn", options.severity !== "error");
    }
    if (textEl) textEl.textContent = String(message);
    var legacyBtn = byId("trace-banner-legacy-btn");
    if (legacyBtn) legacyBtn.hidden = options.showLegacy === false;
    var latestBtn = byId("trace-banner-latest-btn");
    if (latestBtn) latestBtn.hidden = options.showLatest === false;
  }

  function showPinnedUpdateBanner(task) {
    var banner = byId("trace-pinned-update-banner");
    var textEl = byId("trace-pinned-update-text");
    if (!banner) return;
    if (!task) {
      banner.hidden = true;
      return;
    }
    banner.hidden = false;
    if (textEl) {
      textEl.textContent = "有新任务完成：" + String(task.title || task.task_key) + "（当前历史保持固定）";
    }
  }

  function setSensitiveMasked(masked, message) {
    state.sensitiveMasked = Boolean(masked);
    var root = byId("trace-timeline-panel");
    var maskEl = byId("trace-sensitive-mask");
    var txt = byId("trace-sensitive-mask-text");
    if (root && root.classList) root.classList.toggle("is-masked", state.sensitiveMasked);
    if (maskEl) maskEl.hidden = !state.sensitiveMasked;
    if (txt && message) txt.textContent = String(message);
  }

  function stopForegroundRecheck() {
    if (state.recheckTimer !== null && typeof clearInterval === "function") {
      clearInterval(state.recheckTimer);
    }
    state.recheckTimer = null;
  }

  function armForegroundRecheck() {
    if (state.viewMode !== "task" || !state.visibilityEpoch || !state.projectId) return;
    if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
    if (state.recheckTimer !== null) return;
    if (typeof setInterval === "function") {
      state.recheckTimer = setInterval(function () {
        checkVisibilityAndFreshness("timer");
      }, RECHECK_INTERVAL_MS);
    }
  }

  function abortControllerSafe(ctrl) {
    if (ctrl && typeof ctrl.abort === "function") {
      try { ctrl.abort(); } catch (_err) {}
    }
  }

  function clearVisibilityGuard() {
    if (state.probeGuardTimer !== null) {
      if (typeof clearTimeout === "function") clearTimeout(state.probeGuardTimer);
      state.probeGuardTimer = null;
    }
    state.probeGuardSeq += 1;
  }

  function invalidateVisibilityProbes() {
    state.probeSeq += 1;
    clearVisibilityGuard();
    state.recheckInFlight = null;
    abortControllerSafe(state.probeCtrl);
    state.probeCtrl = null;
  }

  function isVisibilityGuardCurrent(ctx) {
    if (!ctx) return false;
    return ctx.myGuardSeq === state.probeGuardSeq &&
      state.projectId === ctx.expectedPid &&
      state.viewMode === "task" &&
      String(state.selectedTaskKey || "") === String(ctx.capturedKey || "") &&
      String(state.selectedRunVersion || "") === String(ctx.capturedRun || "");
  }

  function isVisibilityProbeCurrent(ctx) {
    if (!ctx) return false;
    return ctx.myProbeSeq === state.probeSeq &&
      isVisibilityGuardCurrent(ctx) &&
      Boolean(state.pinned) === Boolean(ctx.capturedPinned);
  }

  function wipeSensitiveState(reasonMessage, opts) {
    var options = opts || {};
    stopForegroundRecheck();
    state.reqSeq += 1;
    state.tasksSeq += 1;
    invalidateVisibilityProbes();
    state.exportSeq += 1;
    state.jumpSeq += 1;
    abortControllerSafe(state.abortCtrl);
    abortControllerSafe(state.appendAbortCtrl);
    abortControllerSafe(state.tasksCtrl);
    abortControllerSafe(state.exportCtrl);
    state.abortCtrl = null;
    state.appendAbortCtrl = null;
    state.tasksCtrl = null;
    state.exportCtrl = null;
    state.currentTask = null;
    state.selectedTaskKey = "";
    state.selectedRunVersion = "";
    state.detailRevision = "";
    state.tasksRevision = "";
    state.visibilityEpoch = "";
    state.pinned = false;
    state.latestSuccessBaseline = null;
    state.taskList = [];
    state.tasksCursor = null;
    state.tasksHasMore = false;
    state.cursor = null;
    state.hasMore = false;
    state.tracks = [];
    state.spans = [];
    state.spansById = {};
    state.endpointToSpan = {};
    state.flows = [];
    state.dag = { nodes: [], edges: [], tentative_links: [] };
    state.dagNodesById = {};
    state.dagEdgesById = {};
    state.spanToNodeId = {};
    state.selectedNodeId = "";
    state.selectedEdgeId = "";
    state.selectedSpanId = "";
    state.collapsedGroups = {};
    applyViewerFilterState(false);
    state.statsSeq += 1;
    abortControllerSafe(state.statsCtrl);
    state.statsCtrl = null;
    updateDiagnostics({});
    var diagScopeTask = byId("trace-diag-scope-task");
    if (diagScopeTask) diagScopeTask.textContent = "";
    var diagScopePage = byId("trace-diag-scope-page");
    if (diagScopePage) diagScopePage.textContent = "";
    renderCompletionStatsNoData("统计暂不可用", "empty");
    showPinnedUpdateBanner(null);
    updateDriftBanner(false);
    updateLoadMoreBtn();
    renderTaskHeaderAndSummary();
    renderDagSection();
    renderHistoryList();
    renderTracks();
    renderInspector(null);
    setSensitiveMasked(false);
    if (reasonMessage) {
      showContractBanner(reasonMessage, {
        severity: options.severity || "error",
        showLegacy: options.showLegacy !== false,
        showLatest: options.showLatest !== false
      });
    }
  }

  function parseDeepLink(expectedProjectId) {
    if (typeof window === "undefined" || !window.location) return { status: "none" };
    var search = String(window.location.search || "");
    if (!search) return { status: "none" };
    var params;
    try {
      params = new URLSearchParams(search);
    } catch (_err) {
      return { status: "none" };
    }
    var tasks = typeof params.getAll === "function" ? params.getAll("trace_task") : (params.get("trace_task") !== null ? [params.get("trace_task")] : []);
    var runs = typeof params.getAll === "function" ? params.getAll("trace_run") : (params.get("trace_run") !== null ? [params.get("trace_run")] : []);
    if (tasks.length === 0 && runs.length === 0) return { status: "none" };
    if (tasks.length !== 1 || runs.length !== 1 || !String(tasks[0] || "").trim() || !String(runs[0] || "").trim()) {
      return { status: "invalid", reason: "深链参数 trace_task 与 trace_run 必须同时存在、非空且各出现一次，已拒绝宽范围查询。" };
    }
    var urlProj = params.get("project");
    if (urlProj && expectedProjectId && String(urlProj).trim() !== String(expectedProjectId).trim()) {
      return { status: "none" };
    }
    return {
      status: "valid",
      taskKey: String(tasks[0]).trim(),
      runVersion: String(runs[0]).trim()
    };
  }

  function syncDeepLinkUrl() {
    if (typeof window === "undefined" || !window.location || !window.history || typeof window.history.replaceState !== "function") {
      return;
    }
    try {
      var params = new URLSearchParams(String(window.location.search || ""));
      if (state.projectId) params.set("project", state.projectId);
      if (state.viewMode === "task" && state.pinned && state.selectedTaskKey && state.selectedRunVersion) {
        params.set("trace_task", state.selectedTaskKey);
        params.set("trace_run", state.selectedRunVersion);
      } else {
        params.delete("trace_task");
        params.delete("trace_run");
      }
      var qs = params.toString();
      var nextUrl = String(window.location.pathname || "/") + (qs ? "?" + qs : "") + String(window.location.hash || "");
      window.history.replaceState(null, "", nextUrl);
    } catch (_err) {}
  }

  function hasVisibleWorkPackages(nodes) {
    var list = Array.isArray(nodes) ? nodes : [];
    for (var i = 0; i < list.length; i++) {
      if (list[i] && list[i].group_kind === "wp") return true;
    }
    return false;
  }

  function effectiveGroupMode() {
    if (state.viewMode !== "task") return "track";
    if (state.groupMode !== "wp") return "track";
    return hasVisibleWorkPackages(state.dag.nodes) ? "wp" : "track";
  }

  function updateModeButtons() {
    var followBtn = byId("trace-mode-follow");
    var histBtn = byId("trace-history-toggle");
    var legBtn = byId("trace-open-legacy-btn");
    var copyBtn = byId("trace-copy-link-btn");
    var grpSel = byId("trace-group-mode");
    var isTask = state.viewMode === "task";
    if (followBtn && followBtn.classList) {
      followBtn.classList.toggle("is-active", isTask && !state.pinned);
      followBtn.setAttribute("aria-selected", String(isTask && !state.pinned));
    }
    if (histBtn && histBtn.classList) {
      histBtn.classList.toggle("is-active", isTask && state.pinned);
    }
    if (legBtn && legBtn.classList) {
      legBtn.classList.toggle("is-active", !isTask);
      legBtn.textContent = isTask ? "旧版原始事件" : "返回任务视图";
    }
    if (copyBtn) copyBtn.hidden = !(isTask && state.selectedTaskKey && state.selectedRunVersion);
    if (grpSel) {
      grpSel.hidden = !isTask;
      grpSel.value = effectiveGroupMode();
    }
    updateExportButtonState();
  }

  function taskUsageCoverage(covered, total) {
    if (typeof covered === "number" && isFinite(covered) && covered >= 0 &&
        typeof total === "number" && isFinite(total) && total >= 0) {
      return " (" + Math.round(covered) + "/" + Math.round(total) + ")";
    }
    return "";
  }

  function formatTaskTokenUsageText(u) {
    if ((u.total_tokens === null || u.total_tokens === undefined) &&
        u.known_total_tokens_subtotal !== null &&
        u.known_total_tokens_subtotal !== undefined) {
      return "已知小计 " + formatCompactTokens(u.known_total_tokens_subtotal) +
        "（" + String(u.total_tokens_covered_count || 0) + "/" +
        String(u.total_model_calls || 0) + " 次调用有总量）";
    }
    return formatCompactTokens(u.total_tokens) +
      taskUsageCoverage(u.token_covered_count, u.total_model_calls);
  }

  function renderTaskUsageSummaryHtml(u) {
    if (!u || typeof u !== "object" || Array.isArray(u)) return "";
    var tokText = formatTaskTokenUsageText(u);
    var costText = formatFourStateCostSummary(u, "task_usage").text;
    var creditUnits = u.known_credit_units !== undefined ? u.known_credit_units : u.credit_multiplier_total;
    var creditText = "unknown";
    if (typeof creditUnits === "number" && isFinite(creditUnits) && creditUnits >= 0) {
      var creditCoverage = taskUsageCoverage(u.credit_known_count, u.total_model_calls)
        .replace(" (", "（").replace(")", "）");
      if (creditUnits === 0) {
        creditText = formatCreditMultiplier(0) + creditCoverage;
      } else {
        creditText = formatCreditMultiplier(creditUnits) + creditCoverage;
      }
    }
    return '<span class="trace-stats-chip trace-task-usage-chip" data-task-stat="tokens">' +
      '<span class="trace-stats-label">Token 用量</span> <strong class="trace-stats-value">' + esc(tokText) + '</strong></span>' +
      '<span class="trace-stats-chip trace-task-usage-chip" data-task-stat="cost">' +
      '<span class="trace-stats-label">四态成本</span> <strong class="trace-stats-value">' + esc(costText) + '</strong></span>' +
      '<span class="trace-stats-chip trace-task-usage-chip" data-task-stat="credits">' +
      '<span class="trace-stats-label">相对倍率</span> <strong class="trace-stats-value">' + esc(creditText) + '</strong></span>';
  }

  function renderTaskHeaderAndSummary() {
    updateModeButtons();
    var metaEl = byId("trace-task-header-meta");
    var sumEl = byId("trace-task-summary");
    if (!metaEl && !sumEl) return;
    if (state.viewMode !== "task") {
      if (metaEl) metaEl.innerHTML = '<span class="trace-badge is-warn">旧版原始事件模式</span><span>按项目事件流展示</span>';
      if (sumEl) { sumEl.hidden = true; sumEl.innerHTML = ""; }
      return;
    }
    var t = state.currentTask;
    if (!t) {
      if (metaEl) metaEl.innerHTML = '<span class="trace-unknown-val">未选定任务</span>';
      if (sumEl) { sumEl.hidden = true; sumEl.innerHTML = ""; }
      return;
    }
    var stNorm = normalizeStatus(t.status);
    var stCls = STATUS_BADGE_CLASS[stNorm] || "is-unknown";
    var stText = taskStatusLabel(t.status);
    var durInfo = taskDurationDisplay(t);
    var finText = isFiniteNonNeg(t.finished_at_ms) ? formatLocalClock(t.finished_at_ms) : "未完成 / unknown";
    var startText = isFiniteNonNeg(t.started_at_ms) ? formatLocalClock(t.started_at_ms) : "unknown";
    var srcText = t.terminal_source ? String(t.terminal_source) : (state.isViewerMode ? "已脱敏" : "unknown");
    var modeTag = state.pinned ? '<span class="trace-badge is-info">历史已固定</span>' : '<span class="trace-badge is-ok">跟随最新</span>';
    if (metaEl) {
      metaEl.innerHTML =
        modeTag +
        '<span class="trace-task-header-title">' + esc(t.title || t.task_key) + '</span>' +
        '<span class="trace-badge ' + stCls + '">' + esc(stText) + '</span>' +
        '<span>项目 ' + esc(state.projectId) + ' · ' + esc(t.task_key) + ' / ' + esc(t.run_version) + '</span>' +
        '<span>完成：' + esc(finText) + '</span>' +
        '<span>版本：' + esc(String(state.detailRevision || "—").slice(0, 12)) + '</span>';
    }
    if (sumEl) {
      var dt = state.diagnostics && state.diagnostics.task && typeof state.diagnostics.task === "object"
        ? state.diagnostics.task : {};
      var nodesText = isStatNum(dt.nodes_returned) && isStatNum(dt.nodes_total)
        ? String(dt.nodes_returned) + "/" + String(dt.nodes_total) : String(state.dag.nodes.length);
      var edgesText = isStatNum(dt.edges_returned) && isStatNum(dt.edges_total)
        ? String(dt.edges_returned) + "/" + String(dt.edges_total) : String(state.dag.edges.length);
      var truncHtml = dt.truncated === true ? '<span class="trace-badge is-warn">图已截断</span>' : "";
      var usageHtml = (!state.isViewerMode && t.usage_summary)
        ? renderTaskUsageSummaryHtml(t.usage_summary) : "";
      sumEl.hidden = false;
      sumEl.innerHTML =
        '<span class="trace-stats-chip trace-task-summary-chip"><span class="trace-stats-label">' +
        esc(durInfo.label) + '</span> <strong>' + esc(durInfo.value) + '</strong></span>' +
        '<span class="trace-stats-chip"><span class="trace-stats-label">起止</span> <strong>' + esc(startText + " → " + finText) + '</strong></span>' +
        '<span class="trace-stats-chip"><span class="trace-stats-label">终态来源</span> <strong>' + esc(srcText) + '</strong></span>' +
        '<span class="trace-stats-chip"><span class="trace-stats-label">任务图节点/边</span> <strong>' + esc(nodesText + " · " + edgesText) + '</strong></span>' +
        truncHtml + usageHtml;
    }
  }

  function renderHistoryList() {
    var listEl = byId("trace-history-list");
    var moreBtn = byId("trace-history-load-more");
    if (moreBtn) moreBtn.disabled = !(state.tasksHasMore && state.tasksCursor);
    if (!listEl) return;
    if (!Array.isArray(state.taskList) || state.taskList.length === 0) {
      listEl.innerHTML = '<div class="trace-empty-state">暂无匹配的历史任务。</div>';
      return;
    }
    var rows = [];
    for (var i = 0; i < state.taskList.length; i++) {
      var item = state.taskList[i];
      var sel = state.selectedTaskKey === item.task_key && state.selectedRunVersion === item.run_version;
      var stCls = STATUS_BADGE_CLASS[normalizeStatus(item.status)] || "is-unknown";
      var startText = isFiniteNonNeg(item.started_at_ms) ? formatLocalClock(item.started_at_ms) : "unknown";
      var finText = isFiniteNonNeg(item.finished_at_ms) ? formatLocalClock(item.finished_at_ms) : "无终态时间";
      var durInfo = taskDurationDisplay(item);
      var obsMs = taskObservedDurationMs(item);
      var obsFinished = isFiniteNonNeg(item.observed_finished_at_ms) ? item.observed_finished_at_ms : null;
      var timeLine;
      if (!isFiniteNonNeg(item.finished_at_ms) && !state.isViewerMode &&
          (obsMs !== null || obsFinished !== null)) {
        var obsDurText = obsMs !== null
          ? formatDuration({ hasDuration: true, durationMs: obsMs }) : "unknown";
        var lastMs = obsFinished;
        if (lastMs === null && obsMs !== null && isFiniteNonNeg(item.observed_started_at_ms)) {
          lastMs = item.observed_started_at_ms + obsMs;
        }
        timeLine = "观测 " + obsDurText + " · 末次活动 " +
          (lastMs !== null ? formatLocalClock(lastMs) : "unknown");
      } else {
        timeLine = startText + " → " + finText + " · " + durInfo.label + " " + durInfo.value;
      }
      rows.push(
        '<button type="button" class="trace-history-item' + (sel ? " is-selected" : "") +
        '" data-task-key="' + esc(item.task_key) + '" data-run-version="' + esc(item.run_version) + '">' +
        '<span><strong>' + esc(item.title || item.task_key) + '</strong> · ' +
        esc(item.task_key + "/" + item.run_version) + '</span>' +
        '<span><span class="trace-badge ' + stCls + '">' + esc(taskStatusLabel(item.status)) + '</span> · ' +
        esc(timeLine) + '</span></button>'
      );
    }
    listEl.innerHTML = rows.join("");
  }

  function computeDagNodePositions(nodes, layer, groupOrder, groupIdx, maxLayer, metrics) {
    var buckets = {};
    for (var i = 0; i < nodes.length; i++) {
      var col = layer[nodes[i].node_id] || 0;
      if (!buckets[col]) buckets[col] = [];
      buckets[col].push(nodes[i]);
    }
    var positions = {};
    var maxRows = 1;
    for (var c = 0; c <= maxLayer; c++) {
      var colNodes = buckets[c] || [];
      colNodes.sort(function (a, b) {
        var ga = groupIdx[String(a.group_id || "default")] || 0;
        var gb = groupIdx[String(b.group_id || "default")] || 0;
        if (ga !== gb) return ga - gb;
        return a.node_id < b.node_id ? -1 : (a.node_id > b.node_id ? 1 : 0);
      });
      maxRows = Math.max(maxRows, colNodes.length);
      for (var r = 0; r < colNodes.length; r++) {
        var cn = colNodes[r];
        var prefRow = Math.max(r, groupIdx[String(cn.group_id || "default")] || 0);
        var usedRow = r;
        if (colNodes.length === 1 && groupOrder.length > 1 && cn.group_kind === "integration") {
          usedRow = Math.floor((groupOrder.length - 1) / 2);
        } else if (colNodes.length < groupOrder.length) {
          usedRow = Math.max(r, Math.min(prefRow, groupOrder.length - 1));
        }
        maxRows = Math.max(maxRows, usedRow + 1);
        positions[cn.node_id] = {
          node: cn, x: metrics.padX + c * metrics.colPitch, y: metrics.padY + usedRow * metrics.rowPitch,
          w: metrics.nodeW, h: metrics.nodeH, layer: c
        };
      }
    }
    return { positions: positions, maxRows: maxRows };
  }

  function computeDagLayout(dag) {
    var nodes = Array.isArray(dag && dag.nodes) ? dag.nodes : [];
    var edges = Array.isArray(dag && dag.edges) ? dag.edges : [];
    var byIdMap = {}, inDeg = {}, adj = {}, i, n, e;
    for (i = 0; i < nodes.length; i++) {
      n = nodes[i];
      byIdMap[n.node_id] = n; inDeg[n.node_id] = 0; adj[n.node_id] = [];
    }
    var validEdges = [];
    for (i = 0; i < edges.length; i++) {
      e = edges[i];
      if (!byIdMap[e.from_endpoint_id] || !byIdMap[e.to_endpoint_id]) continue;
      validEdges.push(e);
      adj[e.from_endpoint_id].push(e.to_endpoint_id);
      inDeg[e.to_endpoint_id] += 1;
    }
    var layer = {}, queue = [];
    for (i = 0; i < nodes.length; i++) {
      if (inDeg[nodes[i].node_id] === 0) { layer[nodes[i].node_id] = 0; queue.push(nodes[i].node_id); }
    }
    var visited = 0;
    while (queue.length > 0) {
      var u = queue.shift();
      visited += 1;
      var outs = adj[u] || [];
      for (var k = 0; k < outs.length; k++) {
        var v = outs[k];
        layer[v] = Math.max(layer[v] || 0, (layer[u] || 0) + 1);
        inDeg[v] -= 1;
        if (inDeg[v] === 0) queue.push(v);
      }
    }
    var hasCycle = visited < nodes.length, maxLayer = 0;
    for (i = 0; i < nodes.length; i++) {
      if (layer[nodes[i].node_id] !== undefined) maxLayer = Math.max(maxLayer, layer[nodes[i].node_id]);
    }
    if (hasCycle) {
      for (i = 0; i < nodes.length; i++) {
        if (layer[nodes[i].node_id] === undefined) { maxLayer += 1; layer[nodes[i].node_id] = maxLayer; }
      }
    }
    var groupOrder = [], groupIdx = {};
    for (i = 0; i < nodes.length; i++) {
      var gid = String(nodes[i].group_id || "default");
      if (groupIdx[gid] === undefined) { groupIdx[gid] = groupOrder.length; groupOrder.push(gid); }
    }
    var metrics = { nodeW: 232, nodeH: 76, colPitch: 280, rowPitch: 104, padX: 16, padY: 16 };
    var layout = computeDagNodePositions(nodes, layer, groupOrder, groupIdx, maxLayer, metrics);
    return {
      positions: layout.positions, edges: validEdges, hasCycle: hasCycle,
      width: Math.max(420, metrics.padX * 2 + (maxLayer + 1) * metrics.colPitch - (metrics.colPitch - metrics.nodeW)),
      height: Math.max(120, metrics.padY * 2 + layout.maxRows * metrics.rowPitch - (metrics.rowPitch - metrics.nodeH))
    };
  }

  function findDagAdjacency(nodeId) {
    var preds = [], succs = [], incident = {}, linkedNodes = {};
    if (!nodeId) return { preds: preds, succs: succs, incident: incident, linkedNodes: linkedNodes };
    linkedNodes[nodeId] = true;
    var edges = state.dag.edges || [];
    for (var i = 0; i < edges.length; i++) {
      var e = edges[i];
      if (e.to_endpoint_id === nodeId) {
        preds.push(e);
        incident[e.flow_id] = true;
        linkedNodes[e.from_endpoint_id] = true;
      } else if (e.from_endpoint_id === nodeId) {
        succs.push(e);
        incident[e.flow_id] = true;
        linkedNodes[e.to_endpoint_id] = true;
      }
    }
    preds.sort(function (a, b) {
      var sa = a.state === "satisfied" ? 1 : 0;
      var sb = b.state === "satisfied" ? 1 : 0;
      if (sa !== sb) return sa - sb;
      return String(a.flow_id) < String(b.flow_id) ? -1 : 1;
    });
    return { preds: preds, succs: succs, incident: incident, linkedNodes: linkedNodes };
  }

  function findTentativeForNode(nodeId) {
    var out = [];
    if (!nodeId) return out;
    var list = state.dag.tentative_links || [];
    for (var i = 0; i < list.length; i++) {
      var link = list[i];
      var ids = Array.isArray(link && link.node_ids) ? link.node_ids : [];
      if (ids.indexOf(nodeId) !== -1) out.push(link);
    }
    return out;
  }

  function isNodeOffPage(node) {
    if (!node || !Array.isArray(node.span_ids) || node.span_ids.length === 0) return false;
    for (var i = 0; i < node.span_ids.length; i++) {
      if (state.spansById[node.span_ids[i]]) return false;
    }
    return true;
  }

  function dagArrowMarker(edge, isSel) {
    if (isSel) return "trace-arrow-sel";
    if (edge.state === "pending") return "trace-arrow-pending";
    if (edge.state === "unknown") return "trace-arrow-unknown";
    if (edge.relation_type === "triggers") return "trace-arrow-rework";
    return "trace-arrow-ok";
  }

  function dagNodeTitle(node) {
    if (!node) return "";
    return String(node.display_title || node.title || node.label || node.node_id || "");
  }

  function dagNodeRole(node) {
    if (!node) return "";
    return String(node.role_label || node.wp_id || node.group_label || node.group_id || "");
  }

  function dagNodeSpan(node) {
    if (!node || !Array.isArray(node.span_ids)) return null;
    for (var i = 0; i < node.span_ids.length; i++) {
      var sp = state.spansById[node.span_ids[i]];
      if (sp) return sp;
    }
    return null;
  }

  function dagNodeDurationText(node) {
    var sp = dagNodeSpan(node);
    if (sp) {
      var tm = extractTiming(sp);
      if (tm && tm.hasDuration) return formatDuration(tm);
    }
    if (node && isFiniteNonNeg(node.duration_ms)) {
      return formatDuration({ hasDuration: true, durationMs: node.duration_ms });
    }
    return "unknown";
  }

  function dagNodeStatusText(node) {
    var status = node && node.status ? String(node.status) : "unknown";
    return EXEC_STATUS_TEXT[status.toLowerCase()] || status;
  }

  function dagNodeVerdictRaw(node) {
    return String(node && node.audit_verdict || "").toUpperCase();
  }

  function dagNodeAdvisoryHtml(node) {
    if (node && (node.advisory_only === true || node.voting_weight === 0)) {
      return advisoryBadgeHtml({ advisory_only: true }, "trace-badge");
    }
    return "";
  }

  function dagNodeVerdictHtml(node) {
    var raw = dagNodeVerdictRaw(node);
    if (!raw) return "";
    var cls = "trace-verdict-badge " + (VERDICT_CLASS[raw] || "is-unknown");
    return '<span class="' + cls + '" data-verdict="' + esc(raw) + '">' +
      esc(VERDICT_TEXT[raw] || raw) + '</span>';
  }

  function dagNodePoolModelText(node) {
    if (state.isViewerMode) return "";
    var sp = dagNodeSpan(node);
    if (sp) {
      var text = poolAndModelText(sp);
      return text && text !== "unknown" ? text : "";
    }
    if (node && (node.pool || node.selected_model || node.configured_model || node.model)) {
      var nodeText = poolAndModelText(node);
      return nodeText && nodeText !== "unknown" ? nodeText : "";
    }
    return "";
  }

  function dagNodeTooltip(node) {
    var n = node || {};
    var verdictRaw = dagNodeVerdictRaw(n);
    var lines = [
      "标题：" + dagNodeTitle(n),
      "职责：" + dagNodeRole(n),
      "执行状态：" + dagNodeStatusText(n)
    ];
    if (verdictRaw) lines.push("审监结论：" + (VERDICT_TEXT[verdictRaw] || verdictRaw));
    if (n.advisory_only === true || n.voting_weight === 0) lines.push("投票权：0（0 票权顾问）");
    var pm = dagNodePoolModelText(n);
    if (pm) lines.push("源池 / 模型：" + pm);
    lines.push("耗时：" + dagNodeDurationText(n));
    return lines.join("\n");
  }

  function renderDagNodeCardBody(node) {
    var offBadge = isNodeOffPage(node) ? " · 跨页"
      : ((!node.span_ids || node.span_ids.length === 0) ? " · 无时间条" : "");
    var stNorm = normalizeStatus(node.status);
    var stCls = STATUS_BADGE_CLASS[stNorm] || "is-unknown";
    var thirdLeft = state.isViewerMode ? "" : (dagNodePoolModelText(node) || "unknown");
    return '<span class="trace-dag-node-title">' + esc(dagNodeTitle(node)) + '</span>' +
      '<span class="trace-dag-node-meta"><span class="trace-dag-node-role">' +
      esc(dagNodeRole(node) + offBadge) + '</span>' +
      '<span class="trace-badge ' + stCls + '">' + esc(dagNodeStatusText(node)) + '</span>' +
      dagNodeVerdictHtml(node) + dagNodeAdvisoryHtml(node) + '</span>' +
      '<span class="trace-dag-node-meta trace-dag-node-footer"><span>' + esc(thirdLeft) + '</span>' +
      '<span class="trace-dag-node-duration">' + esc(dagNodeDurationText(node)) + '</span></span>';
  }

  function renderDagGraph(layout, adj) {
    var wrap = byId("trace-dag-graph-wrap");
    if (!wrap) return;
    var hasFocus = Boolean(state.selectedNodeId || state.selectedEdgeId);
    var defs =
      '<defs>' +
      '<marker id="trace-arrow-ok" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="var(--accent)" /></marker>' +
      '<marker id="trace-arrow-pending" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="var(--status-warn)" /></marker>' +
      '<marker id="trace-arrow-unknown" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="var(--status-unknown)" /></marker>' +
      '<marker id="trace-arrow-rework" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="var(--status-err)" /></marker>' +
      '<marker id="trace-arrow-sel" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="var(--accent-ink)" /></marker>' +
      '</defs>';
    var svgParts = [];
    for (var i = 0; i < layout.edges.length; i++) {
      var e = layout.edges[i];
      var a = layout.positions[e.from_endpoint_id];
      var b = layout.positions[e.to_endpoint_id];
      if (!a || !b) continue;
      var x1 = a.x + a.w;
      var y1 = a.y + a.h / 2;
      var x2 = b.x;
      var y2 = b.y + b.h / 2;
      var dx = Math.max(24, Math.abs(x2 - x1) * 0.45);
      var dPath = "M " + x1.toFixed(1) + " " + y1.toFixed(1) +
        " C " + (x1 + dx).toFixed(1) + " " + y1.toFixed(1) +
        " " + (x2 - dx).toFixed(1) + " " + y2.toFixed(1) +
        " " + x2.toFixed(1) + " " + y2.toFixed(1);
      var isSel = state.selectedEdgeId === e.flow_id || Boolean(adj.incident[e.flow_id]);
      var cls = "trace-dag-edge" + (isSel ? " is-selected" : (hasFocus ? " is-dimmed" : ""));
      var marker = dagArrowMarker(e, isSel);
      svgParts.push(
        '<path class="trace-dag-edge-hit" data-edge-id="' + esc(e.flow_id) + '" d="' + dPath + '" />' +
        '<path class="' + cls + '" data-edge-id="' + esc(e.flow_id) + '" data-edge-state="' + esc(e.state || "unknown") +
        '" data-edge-rel="' + esc(e.relation_type || "") + '" d="' + dPath + '" marker-end="url(#' + marker + ')" />'
      );
      if (e.state === "pending" || e.relation_type === "triggers") {
        var mx = ((x1 + x2) / 2).toFixed(1);
        var my = ((y1 + y2) / 2 - 6).toFixed(1);
        var lbl = e.state === "pending" ? "待满足" : "返工触发";
        svgParts.push('<text class="trace-dag-edge-label" x="' + mx + '" y="' + my + '" text-anchor="middle">' + esc(lbl) + '</text>');
      }
    }
    var nodeParts = [];
    var nodeList = state.dag.nodes || [];
    for (var j = 0; j < nodeList.length; j++) {
      var n = nodeList[j];
      var pos = layout.positions[n.node_id];
      if (!pos) continue;
      var nStatus = normalizeStatus(n.status);
      var nCls = "trace-dag-node";
      if (state.selectedNodeId === n.node_id) nCls += " is-selected";
      else if (adj.linkedNodes[n.node_id]) nCls += " is-linked";
      else if (state.selectedEdgeId && state.dagEdgesById[state.selectedEdgeId] &&
          (state.dagEdgesById[state.selectedEdgeId].from_endpoint_id === n.node_id ||
           state.dagEdgesById[state.selectedEdgeId].to_endpoint_id === n.node_id)) {
        nCls += " is-linked";
      } else if (hasFocus) {
        nCls += " is-dimmed";
      }
      nodeParts.push(
        '<button type="button" class="' + nCls + '" data-node-id="' + esc(n.node_id) +
        '" data-status="' + esc(nStatus) + '" data-group-kind="' + esc(n.group_kind || "") +
        '" title="' + esc(dagNodeTooltip(n)) +
        '" style="left:' + pos.x + 'px;top:' + pos.y + 'px;width:' + pos.w + 'px;height:' + pos.h + 'px;">' +
        renderDagNodeCardBody(n) +
        '</button>'
      );
    }
    var cycleBanner = layout.hasCycle ? '<div class="trace-banner is-warn">检测到异常环边，已按安全顺序展开。</div>' : "";
    wrap.innerHTML = cycleBanner +
      '<div class="trace-dag-stage" style="width:' + layout.width + 'px;height:' + layout.height + 'px;">' +
      '<svg class="trace-dag-svg" viewBox="0 0 ' + layout.width + ' ' + layout.height + '" aria-hidden="true">' +
      defs + svgParts.join("") + '</svg>' + nodeParts.join("") + '</div>';
  }

  function renderDagMobileList(adj) {
    var listEl = byId("trace-dag-mobile-list");
    if (!listEl) return;
    var nodes = state.dag.nodes || [];
    if (nodes.length === 0) {
      listEl.innerHTML = '<div class="trace-empty-state">暂无依赖节点。</div>';
      return;
    }
    var curId = state.selectedNodeId || nodes[0].node_id;
    var curNode = state.dagNodesById[curId] || nodes[0];
    var curAdj = findDagAdjacency(curNode.node_id);
    function depCards(edgeList, pickEnd) {
      if (!edgeList.length) return '<div class="trace-unknown-val">无</div>';
      var out = [];
      for (var i = 0; i < edgeList.length; i++) {
        var e = edgeList[i];
        var tid = pickEnd === "from" ? e.from_endpoint_id : e.to_endpoint_id;
        var tn = state.dagNodesById[tid];
        var unmet = e.state !== "satisfied";
        out.push(
          '<button type="button" class="trace-dep-card' + (unmet ? " is-unmet" : "") +
          '" data-node-id="' + esc(tid) + '" title="' + esc(tn ? dagNodeTooltip(tn) : tid) + '">' +
          '<span><strong>' + esc(tn ? dagNodeTitle(tn) : tid) + '</strong>' +
          (tn && dagNodeRole(tn) ? ' · ' + esc(dagNodeRole(tn)) : '') +
          ' · ' + esc(REL_TEXT[e.relation_type] || e.relation_type) + '</span>' +
          '<span class="trace-badge ' + (unmet ? "is-warn" : "is-ok") + '">' + esc(EDGE_STATE_TEXT[e.state] || e.state || "unknown") + '</span></button>'
        );
      }
      return out.join("");
    }
    var allBtns = [];
    for (var j = 0; j < nodes.length; j++) {
      var n = nodes[j];
      allBtns.push(
        '<button type="button" class="trace-dep-card trace-dag-mobile-node' +
        (n.node_id === curNode.node_id ? " is-selected" : "") +
        '" data-node-id="' + esc(n.node_id) + '" data-status="' + esc(normalizeStatus(n.status)) +
        '" title="' + esc(dagNodeTooltip(n)) + '">' +
        renderDagNodeCardBody(n) + '</button>'
      );
    }
    listEl.innerHTML =
      '<div class="trace-dep-bucket"><div class="trace-dep-bucket-title">直接前驱（等待谁 / 由谁触发）</div>' + depCards(curAdj.preds, "from") + '</div>' +
      '<div class="trace-dep-bucket"><div class="trace-dep-bucket-title">当前节点：' + esc(dagNodeTitle(curNode)) + '</div></div>' +
      '<div class="trace-dep-bucket"><div class="trace-dep-bucket-title">直接后继（影响谁 / 汇合到哪）</div>' + depCards(curAdj.succs, "to") + '</div>' +
      '<div class="trace-dep-bucket"><div class="trace-dep-bucket-title">全部任务节点（点击逐步追溯）</div>' + allBtns.join("") + '</div>';
  }

  function effectiveDagDisplayMode() {
    if (state.dagDisplayMode === "graph" || state.dagDisplayMode === "list") return state.dagDisplayMode;
    var vw = traceViewportWidth();
    return (vw > 0 && vw <= 767) ? "list" : "graph";
  }

  function renderDagSection() {
    var sec = byId("trace-dag-section");
    var body = byId("trace-dag-body");
    var graphWrap = byId("trace-dag-graph-wrap");
    var mobileList = byId("trace-dag-mobile-list");
    var toggleBtn = byId("trace-dag-toggle");
    var gBtn = byId("trace-dag-mode-graph");
    var lBtn = byId("trace-dag-mode-list");
    if (!sec) return;
    if (state.viewMode !== "task" || !state.dag || !Array.isArray(state.dag.nodes) || state.dag.nodes.length === 0) {
      sec.hidden = true;
      if (graphWrap) graphWrap.innerHTML = "";
      if (mobileList) mobileList.innerHTML = "";
      return;
    }
    sec.hidden = false;
    if (body) body.hidden = state.dagCollapsed;
    if (toggleBtn) {
      toggleBtn.textContent = state.dagCollapsed ? "展开" : "收起";
      toggleBtn.setAttribute("aria-expanded", String(!state.dagCollapsed));
    }
    var mode = effectiveDagDisplayMode();
    if (gBtn && gBtn.classList) gBtn.classList.toggle("is-active", mode === "graph");
    if (lBtn && lBtn.classList) lBtn.classList.toggle("is-active", mode === "list");
    if (graphWrap) graphWrap.hidden = mode !== "graph";
    if (mobileList) mobileList.hidden = mode !== "list";
    var adj = findDagAdjacency(state.selectedNodeId);
    var layout = computeDagLayout(state.dag);
    renderDagGraph(layout, adj);
    renderDagMobileList(adj);
  }

  function renderDagInspectorSection(node) {
    if (!node) return "";
    var adj = findDagAdjacency(node.node_id);
    var tent = findTentativeForNode(node.node_id);
    var parts = ['<div class="trace-inspector-section" data-section="dag-deps"><h4 class="trace-section-heading">依赖与阻塞追溯</h4>'];
    parts.push('<div class="trace-dag-node-summary" data-node-id="' + esc(node.node_id) +
      '" title="' + esc(dagNodeTooltip(node)) + '">' + renderDagNodeCardBody(node) + '</div>');
    function renderEdgeRows(title, list, endKey) {
      parts.push('<div class="trace-kv-key">' + esc(title) + '</div>');
      if (!list.length) {
        parts.push('<div class="trace-unknown-val">无</div>');
        return;
      }
      for (var i = 0; i < list.length; i++) {
        var e = list[i];
        var tid = endKey === "from" ? e.from_endpoint_id : e.to_endpoint_id;
        var tn = state.dagNodesById[tid];
        var unmet = e.state !== "satisfied";
        parts.push(
          '<button type="button" class="trace-dep-card' + (unmet ? " is-unmet" : "") +
          '" data-node-id="' + esc(tid) + '" title="' + esc(tn ? dagNodeTooltip(tn) : tid) + '">' +
          '<span><strong>' + esc(tn ? dagNodeTitle(tn) : tid) + '</strong>' +
          (tn && dagNodeRole(tn) ? ' · ' + esc(dagNodeRole(tn)) : '') +
          ' (' + esc(REL_TEXT[e.relation_type] || e.relation_type) +
          ' · 关系依据版本: ' + esc(e.evidence_version || "unknown") + ')</span>' +
          '<span class="trace-badge ' + (unmet ? "is-warn" : "is-ok") + '">' + esc(EDGE_STATE_TEXT[e.state] || e.state || "unknown") + '</span></button>'
        );
      }
    }
    renderEdgeRows("直接前驱（等待谁 / 由谁触发）", adj.preds, "from");
    renderEdgeRows("直接后继（影响谁 / 汇合到哪）", adj.succs, "to");
    parts.push(renderKvRow("交付版本", { text: "unknown", unknown: true }));
    if (isNodeOffPage(node)) {
      parts.push('<div class="trace-banner is-warn"><span>该节点对应时间条尚未加载到当前页。</span>' +
        '<button type="button" id="trace-locate-offpage-btn" class="trace-btn" data-node-id="' + esc(node.node_id) + '">加载更多定位</button></div>');
    } else if (Array.isArray(node.span_ids) && node.span_ids.length > 0 && !state.isViewerMode) {
      var anyHidden = node.span_ids.every(function (sid) {
        var sp = state.spansById[sid];
        if (!sp) return true;
        var src = getSpanSource(sp);
        return Object.prototype.hasOwnProperty.call(state.enabledSources, src) && !state.enabledSources[src];
      });
      if (anyHidden) {
        parts.push('<div class="trace-banner is-warn"><span>对应时间条被来源筛选隐藏。</span>' +
          '<button type="button" id="trace-clear-source-filter-btn" class="trace-btn">清除筛选定位</button></div>');
      }
    }
    parts.push('<div class="trace-kv-key">待核对关联（仅供参考，不作依赖/阻塞依据）</div>');
    if (tent.length === 0) {
      parts.push('<div class="trace-unknown-val">无</div>');
    } else {
      for (var t = 0; t < tent.length; t++) {
        var ids = tent[t].node_ids || [];
        var labels = ids.map(function (id) { return state.dagNodesById[id] ? dagNodeTitle(state.dagNodesById[id]) : id; });
        parts.push('<div class="trace-flow-item">' + esc(labels.join(" ↔ ")) + ' · ' + esc(tent[t].reason || "unknown") + '</div>');
      }
    }
    parts.push('</div>');
    return parts.join("");
  }

  function renderEdgeInspector(edge) {
    var panel = byId("trace-span-inspector");
    if (!panel || !edge) return;
    var fn = state.dagNodesById[edge.from_endpoint_id];
    var tn = state.dagNodesById[edge.to_endpoint_id];
    var stCls = edge.state === "satisfied" ? "is-ok" : (edge.state === "pending" ? "is-warn" : "is-unknown");
    panel.innerHTML =
      '<div class="trace-inspector-header"><h3 class="trace-inspector-title">依赖边详情</h3>' +
      '<div class="trace-inspector-subtitle"><span class="trace-badge ' + stCls + '">' +
      esc(EDGE_STATE_TEXT[edge.state] || edge.state || "unknown") + '</span> · ' +
      esc(REL_TEXT[edge.relation_type] || edge.relation_type) + '</div></div>' +
      '<div class="trace-inspector-section"><div class="trace-kv-list">' +
      renderKvRow("flow_id", { text: String(edge.flow_id || "unknown"), unknown: !edge.flow_id }) +
      renderKvRow("relation_type", { text: String(edge.relation_type || "unknown"), unknown: !edge.relation_type }) +
      renderKvRow("关系依据版本", { text: String(edge.evidence_version || "unknown"), unknown: !edge.evidence_version }) +
      renderKvRow("交付版本", { text: "unknown", unknown: true }) +
      '</div><button type="button" class="trace-dep-card" data-node-id="' + esc(edge.from_endpoint_id) + '">前置：' +
      esc(fn ? dagNodeTitle(fn) + (dagNodeRole(fn) ? " · " + dagNodeRole(fn) : "") : edge.from_endpoint_id) + '</button>' +
      '<button type="button" class="trace-dep-card" data-node-id="' + esc(edge.to_endpoint_id) + '">后继：' +
      esc(tn ? dagNodeTitle(tn) + (dagNodeRole(tn) ? " · " + dagNodeRole(tn) : "") : edge.to_endpoint_id) + '</button></div>';
  }

  function selectDagNode(nodeId) {
    var nid = String(nodeId || "");
    state.selectedEdgeId = "";
    state.selectedNodeId = nid;
    var node = nid ? state.dagNodesById[nid] : null;
    var matchedSpanId = "";
    if (node && Array.isArray(node.span_ids)) {
      for (var i = 0; i < node.span_ids.length; i++) {
        if (state.spansById[node.span_ids[i]]) {
          matchedSpanId = node.span_ids[i];
          break;
        }
      }
    }
    state.jumpSeq += 1;
    state.selectedSpanId = matchedSpanId;
    renderDagSection();
    renderTracks();
    renderInspector(matchedSpanId ? state.spansById[matchedSpanId] : null, node);
  }

  function selectDagEdge(edgeId) {
    var eid = String(edgeId || "");
    state.selectedEdgeId = eid;
    state.selectedNodeId = "";
    state.selectedSpanId = "";
    renderDagSection();
    renderTracks();
    renderEdgeInspector(eid ? state.dagEdgesById[eid] : null);
  }

  function updateDiagnostics(diag) {
    var d = diag && typeof diag === "object" ? diag : {};
    var structured = Boolean(d.by_source !== undefined || d.task !== undefined || d.page !== undefined);
    var corrupt = null, unreadable = null, unlinked = null;
    var bySourceEl = byId("trace-diag-by-source");
    var bySourceList = byId("trace-diag-by-source-list");
    var taskScopeEl = byId("trace-diag-scope-task");
    var pageScopeEl = byId("trace-diag-scope-page");
    if (structured) {
      var bs = d.by_source && typeof d.by_source === "object" ? d.by_source : {};
      var bsKeys = Object.keys(bs);
      var cSum = 0, uSum = 0, hasC = false, hasU = false;
      var srcRows = [];
      for (var k = 0; k < bsKeys.length; k++) {
        var sk = bsKeys[k];
        var sv = bs[sk] && typeof bs[sk] === "object" ? bs[sk] : {};
        if (isFiniteNonNeg(sv.corrupt)) { cSum += sv.corrupt; hasC = true; }
        if (isFiniteNonNeg(sv.unreadable)) { uSum += sv.unreadable; hasU = true; }
        var sc = isFiniteNonNeg(sv.corrupt) ? String(sv.corrupt) : "—";
        var su = isFiniteNonNeg(sv.unreadable) ? String(sv.unreadable) : "—";
        var sl = isFiniteNonNeg(sv.unlinked) ? String(sv.unlinked) : "—";
        srcRows.push(
          '<div class="trace-diag-source-row"><span>' + esc(sk) + '</span>' +
          '<span>corrupt ' + esc(sc) + ' · unreadable ' + esc(su) + ' · unlinked ' + esc(sl) + '</span></div>'
        );
      }
      corrupt = hasC ? cSum : null;
      unreadable = hasU ? uSum : null;
      var pg = d.page && typeof d.page === "object" ? d.page : {};
      unlinked = isFiniteNonNeg(pg.unlinked) ? pg.unlinked : null;
      state.diagnostics = {
        by_source: bs,
        task: d.task && typeof d.task === "object" ? d.task : null,
        page: pg,
        corrupt: corrupt,
        unreadable: unreadable,
        unlinked: unlinked
      };
      if (bySourceEl) bySourceEl.hidden = bsKeys.length === 0;
      if (bySourceList) bySourceList.innerHTML = srcRows.join("");
      if (taskScopeEl) {
        var dt = state.diagnostics.task;
        if (dt) {
          taskScopeEl.hidden = false;
          var nr = isFiniteNonNeg(dt.nodes_returned) ? String(dt.nodes_returned) : "—";
          var nt = isFiniteNonNeg(dt.nodes_total) ? String(dt.nodes_total) : "—";
          var er = isFiniteNonNeg(dt.edges_returned) ? String(dt.edges_returned) : "—";
          var et = isFiniteNonNeg(dt.edges_total) ? String(dt.edges_total) : "—";
          taskScopeEl.textContent = "任务图 " + nr + "/" + nt + " 节点 · " + er + "/" + et + " 边" +
            (dt.truncated === true ? "（已截断）" : "");
        } else {
          taskScopeEl.hidden = true;
        }
      }
      if (pageScopeEl) {
        if (isFiniteNonNeg(pg.span_count)) {
          pageScopeEl.hidden = false;
          pageScopeEl.textContent = "本页明细 " + String(pg.span_count) + " 条";
        } else {
          pageScopeEl.hidden = true;
        }
      }
    } else {
      corrupt = Number(d.corrupt !== undefined ? d.corrupt : (d.corrupt_count || 0)) || 0;
      unreadable = Number(d.unreadable !== undefined ? d.unreadable : (d.unreadable_count || 0)) || 0;
      unlinked = Number(d.unlinked !== undefined ? d.unlinked : (d.unlinked_count || 0)) || 0;
      state.diagnostics = { corrupt: corrupt, unreadable: unreadable, unlinked: unlinked };
      if (bySourceEl) bySourceEl.hidden = true;
      if (bySourceList) bySourceList.innerHTML = "";
      if (taskScopeEl) taskScopeEl.hidden = true;
      if (pageScopeEl) pageScopeEl.hidden = true;
    }
    var pairs = [
      ["trace-diag-corrupt", corrupt],
      ["trace-diag-unreadable", unreadable],
      ["trace-diag-unlinked", unlinked]
    ];
    for (var i = 0; i < pairs.length; i++) {
      var countEl = byId(pairs[i][0]);
      if (countEl) {
        var val = pairs[i][1];
        countEl.textContent = val === null ? "—" : String(val);
        var pill = countEl.closest ? countEl.closest(".trace-diag-pill") : null;
        if (pill && pill.classList) {
          if (val !== null && val > 0) pill.classList.add("trace-diag-warn");
          else pill.classList.remove("trace-diag-warn");
        }
      }
    }
  }

  function updateDriftBanner(drifted) {
    state.drifted = Boolean(drifted);
    var banner = byId("trace-drift-banner");
    if (!banner) return;
    if (state.drifted) {
      banner.hidden = false;
      banner.classList.add("is-visible");
    } else {
      banner.hidden = true;
      banner.classList.remove("is-visible");
    }
  }

  function updateLoadMoreBtn() {
    var btn = byId("trace-load-more");
    if (!btn) return;
    btn.disabled = !(state.hasMore && state.cursor);
  }

  function enabledSourceList() {
    var list = [];
    for (var i = 0; i < SOURCES.length; i++) {
      if (state.enabledSources[SOURCES[i]]) list.push(SOURCES[i]);
    }
    return list;
  }

  function buildTraceQuery(extraParams) {
    var extra = extraParams && typeof extraParams === "object" ? extraParams : {};
    var includePagination = extra.includePagination !== false;
    var pid = extra.projectId !== undefined && extra.projectId !== null
      ? String(extra.projectId)
      : String(state.projectId || "");
    var sourceList = enabledSourceList();
    var parts = [
      "project=" + encodeURIComponent(pid),
      "project_id=" + encodeURIComponent(pid)
    ];
    if (includePagination) {
      parts.push("limit=" + encodeURIComponent(String(state.limit)));
    }
    parts.push("order=" + encodeURIComponent(String(state.order || "latest")));
    parts.push("sources=" + encodeURIComponent(sourceList.join(",")));
    if (sourceList.length === 0) {
      parts.push("sources=" + encodeURIComponent(" "));
    }
    if (includePagination && extra.cursor !== undefined && extra.cursor !== null &&
        extra.cursor !== "") {
      parts.push("cursor=" + encodeURIComponent(String(extra.cursor)));
    }
    return parts.join("&");
  }

  function taskSourceSelectionState() {
    if (state.isViewerMode) return { state: "all", sources: [] };
    var list = enabledSourceList();
    if (list.length === 0) return { state: "none", sources: [] };
    if (list.length === SOURCES.length) return { state: "all", sources: [] };
    return { state: "partial", sources: list };
  }

  function taskSourceSelection() {
    return taskSourceSelectionState().sources;
  }

  function isTaskSourceSelectionEmpty() {
    return state.viewMode === "task" && taskSourceSelectionState().state === "none";
  }

  function updateExportButtonState() {
    var btn = byId("trace-export-btn");
    if (!btn) return;
    var blocked = isTaskSourceSelectionEmpty();
    btn.disabled = blocked;
    if (typeof btn.setAttribute === "function") {
      btn.setAttribute("aria-disabled", blocked ? "true" : "false");
    }
    if (blocked) {
      btn.title = "请至少保留一个来源后再导出，当前已取消选中全部来源。";
    } else if (typeof btn.removeAttribute === "function") {
      btn.removeAttribute("title");
    }
  }

  function buildTasksQuery(opts) {
    var o = opts && typeof opts === "object" ? opts : {};
    var pid = o.projectId !== undefined && o.projectId !== null ? String(o.projectId) : String(state.projectId || "");
    var parts = [
      "project=" + encodeURIComponent(pid),
      "project_id=" + encodeURIComponent(pid)
    ];
    if (o.status && o.status !== "all") parts.push("status=" + encodeURIComponent(String(o.status)));
    if (o.q) parts.push("q=" + encodeURIComponent(String(o.q)));
    if (isFiniteNonNeg(o.fromMs)) parts.push("from_ms=" + encodeURIComponent(String(Math.floor(o.fromMs))));
    if (isFiniteNonNeg(o.toMs)) parts.push("to_ms=" + encodeURIComponent(String(Math.floor(o.toMs))));
    if (isFiniteNonNeg(o.limit) && o.limit > 0) parts.push("limit=" + encodeURIComponent(String(Math.floor(o.limit))));
    if (o.cursor) parts.push("cursor=" + encodeURIComponent(String(o.cursor)));
    if (o.checkTaskKey && o.checkRunVersion) {
      parts.push("check_task_key=" + encodeURIComponent(String(o.checkTaskKey)));
      parts.push("check_run_version=" + encodeURIComponent(String(o.checkRunVersion)));
    }
    return parts.join("&");
  }

  function buildTaskTimelineQuery(opts) {
    var o = opts && typeof opts === "object" ? opts : {};
    var pid = o.projectId !== undefined && o.projectId !== null ? String(o.projectId) : String(state.projectId || "");
    var orderVal = o.order || state.taskOrder || "latest";
    var parts = [
      "project=" + encodeURIComponent(pid),
      "project_id=" + encodeURIComponent(pid),
      "scope=task",
      "task_key=" + encodeURIComponent(String(o.taskKey || state.selectedTaskKey || "")),
      "run_version=" + encodeURIComponent(String(o.runVersion || state.selectedRunVersion || "")),
      "order=" + encodeURIComponent(String(orderVal)),
      "limit=" + encodeURIComponent(String(o.limit || state.limit))
    ];
    var srcs = taskSourceSelection();
    if (srcs.length > 0) parts.push("sources=" + encodeURIComponent(srcs.join(",")));
    if (o.cursor) parts.push("cursor=" + encodeURIComponent(String(o.cursor)));
    return parts.join("&");
  }

  function buildTaskExportQuery(opts) {
    var o = opts && typeof opts === "object" ? opts : {};
    var pid = o.projectId !== undefined && o.projectId !== null ? String(o.projectId) : String(state.projectId || "");
    var orderVal = o.order || state.taskOrder || "latest";
    var parts = [
      "project=" + encodeURIComponent(pid),
      "project_id=" + encodeURIComponent(pid),
      "scope=task",
      "task_key=" + encodeURIComponent(String(o.taskKey || state.selectedTaskKey || "")),
      "run_version=" + encodeURIComponent(String(o.runVersion || state.selectedRunVersion || "")),
      "order=" + encodeURIComponent(String(orderVal)),
      "projection_revision=" + encodeURIComponent(String(o.projectionRevision || state.detailRevision || ""))
    ];
    var srcs = taskSourceSelection();
    if (srcs.length > 0) parts.push("sources=" + encodeURIComponent(srcs.join(",")));
    return parts.join("&");
  }

  function safeReadErrorCode(resp) {
    if (!resp || typeof resp.json !== "function") return Promise.resolve("");
    return resp.json().then(function (body) {
      return body && typeof body === "object" && typeof body.error === "string" ? body.error : "";
    }).catch(function () { return ""; });
  }

  function isTracePanelVisible() {
    var node = byId("trace-timeline-panel");
    if (!node) return false;
    while (node) {
      if (node.hidden === true) return false;
      if (node.classList && typeof node.classList.contains === "function" &&
          node.classList.contains("hidden")) return false;
      node = node.parentNode || null;
    }
    return true;
  }

  function handleVisibilityRecheckResponse(resp, ctx) {
    if (!isVisibilityProbeCurrent(ctx)) {
      return null;
    }
    if (!resp) {
      setSensitiveMasked(true, "可见性复核无响应，已遮罩敏感视图。");
      return { ok: false, reason: "empty" };
    }
    if (resp.status === 401 || resp.status === 403) {
      wipeSensitiveState("会话权限已失效（HTTP " + resp.status + "），已清空敏感视图。", {
        severity: "error", showLegacy: false, showLatest: false
      });
      return { ok: false, reason: "auth" };
    }
    if (resp.status === 404) {
      return safeReadErrorCode(resp).then(function (code) {
        if (!isVisibilityProbeCurrent(ctx)) return null;
        if (code === "trace_task_not_found" || ctx.capturedKey) {
          wipeSensitiveState("当前展示任务已不可见或无权访问（404），已清空原敏感视图。", {
            severity: "warn", showLegacy: false, showLatest: true
          });
          return { ok: false, reason: "not_found" };
        }
        return { ok: false, reason: "route_404" };
      });
    }
    if (!resp.ok) {
      setSensitiveMasked(true, "可见性复核失败（HTTP " + resp.status + "），已遮罩敏感视图。");
      return { ok: false, reason: "http_error" };
    }
    return resp.json().then(function (payload) {
      if (!isVisibilityProbeCurrent(ctx)) {
        return null;
      }
      var vErr = validateTasksPayload(payload, ctx.expectedPid);
      if (vErr) {
        wipeSensitiveState("复核响应校验失败：" + vErr, {
          severity: "error", showLegacy: true, showLatest: false
        });
        return { ok: false, reason: "contract" };
      }
      if (String(payload.visibility_epoch) !== ctx.expectedEpoch) {
        wipeSensitiveState("检测到访问范围或身份降权，已清空原视图并按新权限重新加载。", {
          severity: "warn", showLegacy: false, showLatest: false
        });
        state.projectId = ctx.expectedPid;
        if (ctx.capturedKey && ctx.capturedRun) {
          return selectTask(ctx.capturedKey, ctx.capturedRun, {
            projectId: ctx.expectedPid, pinned: ctx.capturedPinned, skipEpochCheck: true
          }).then(function () { return { ok: true, downgraded: true }; });
        }
        return reload(ctx.expectedPid, { append: false }).then(function () { return { ok: true, downgraded: true }; });
      }
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return null;
      if (typeof setSensitiveMasked === "function") setSensitiveMasked(false);
      state.tasksRevision = String(payload.projection_revision);
      var topTask = payload.items && payload.items.length > 0 ? payload.items[0] : null;
      var nextBase = taskBaselineKey(topTask);
      if (ctx.capturedPinned) {
        if (!state.latestSuccessBaseline) {
          state.latestSuccessBaseline = nextBase;
        } else if (isNewerSucceededTask(state.latestSuccessBaseline, nextBase)) {
          state.latestSuccessBaseline = nextBase;
          showPinnedUpdateBanner(topTask);
        }
        return { ok: true, sameEpoch: true };
      }
      if (topTask && (topTask.task_key !== ctx.capturedKey || topTask.run_version !== ctx.capturedRun)) {
        state.latestSuccessBaseline = nextBase;
        return selectTask(topTask.task_key, topTask.run_version, {
          projectId: ctx.expectedPid, pinned: false
        }).then(function () { return { ok: true, switched: true }; });
      }
      if (ctx.trigger === "sse" && ctx.capturedKey && ctx.capturedRun) {
        return loadTaskTimeline(ctx.expectedPid, ctx.capturedKey, ctx.capturedRun, {
          append: false, pinned: false, sharedSignal: null
        }).then(function () { return { ok: true, refreshed: true }; });
      }
      return { ok: true, sameEpoch: true };
    });
  }

  function checkVisibilityAndFreshness(trigger) {
    if (typeof document !== "undefined" && document.visibilityState === "hidden") {
      return Promise.resolve(false);
    }
    if (state.viewMode !== "task" && state.projectId) {
      return loadLegacyTimeline(state.projectId, { append: false, recheck: true });
    }
    if (state.viewMode !== "task" || !state.projectId || !state.visibilityEpoch) {
      return Promise.resolve(null);
    }
    if (state.recheckInFlight) return state.recheckInFlight;
    var expectedPid = state.projectId;
    var myProbeSeq = ++state.probeSeq;
    abortControllerSafe(state.probeCtrl);
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    state.probeCtrl = ctrl;
    var timedOut = false;
    var p = null;
    var ctx = {
      trigger: trigger, expectedPid: expectedPid, expectedEpoch: state.visibilityEpoch,
      capturedKey: state.selectedTaskKey, capturedRun: state.selectedRunVersion,
      capturedPinned: state.pinned, myProbeSeq: myProbeSeq,
      myGuardSeq: state.probeGuardSeq
    };
    if (state.probeGuardTimer === null && typeof setTimeout === "function") {
      state.probeGuardTimer = setTimeout(function () {
        if (!isVisibilityGuardCurrent(ctx)) return;
        timedOut = true;
        state.recheckInFlight = null;
        abortControllerSafe(ctrl);
        abortControllerSafe(state.probeCtrl);
        state.probeCtrl = null;
        state.probeSeq += 1;
        clearVisibilityGuard();
        setSensitiveMasked(true, "可见性复核超时（>5s），已遮罩敏感视图。请点击立即复核。");
      }, RECHECK_TIMEOUT_MS);
    }
    var q = buildTasksQuery({
      projectId: expectedPid, status: "succeeded", limit: 1,
      checkTaskKey: ctx.capturedKey, checkRunVersion: ctx.capturedRun
    });
    var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
    if (ctrl) fetchOpts.signal = ctrl.signal;
    p = fetch("/api/v1/trace/tasks?" + q, fetchOpts)
      .then(function (resp) { return handleVisibilityRecheckResponse(resp, ctx); })
      .catch(function (err) {
        if (timedOut) return { ok: false, reason: "timeout" };
        if (err && err.name === "AbortError") return null;
        if (isVisibilityProbeCurrent(ctx)) {
          setSensitiveMasked(true, "网络不可用，无法复核可见性，已遮罩敏感视图。");
          return { ok: false, reason: "network" };
        }
        return null;
      })
      .then(function (res) {
        var stillCurrent = isVisibilityProbeCurrent(ctx);
        if (stillCurrent) clearVisibilityGuard();
        if (state.recheckInFlight === p) state.recheckInFlight = null;
        if (!stillCurrent && isVisibilityGuardCurrent(ctx) &&
            Boolean(state.pinned) !== Boolean(ctx.capturedPinned) &&
            !state.recheckInFlight) {
          checkVisibilityAndFreshness("pin");
        }
        return res;
      });
    state.recheckInFlight = p;
    return p;
  }

  function verifyDriftVisibility(pid, taskKey, runVersion) {
    var expectedEpoch = state.visibilityEpoch;
    var q = buildTasksQuery({
      projectId: pid, status: "succeeded", limit: 1,
      checkTaskKey: taskKey, checkRunVersion: runVersion
    });
    return fetch("/api/v1/trace/tasks?" + q, { method: "GET", headers: buildAuthHeaders() })
      .then(function (resp) {
        if (state.projectId !== pid || state.viewMode !== "task") return false;
        if (!resp) {
          setSensitiveMasked(true, "漂移核验无响应，已遮罩敏感视图。");
          return false;
        }
        if (resp.status === 401 || resp.status === 403 || resp.status === 404) {
          wipeSensitiveState("版本漂移核验确认当前任务已不可见（HTTP " + resp.status + "），已清空视图。", {
            severity: "warn", showLegacy: false, showLatest: true
          });
          return false;
        }
        if (!resp.ok) {
          setSensitiveMasked(true, "漂移核验失败（HTTP " + resp.status + "），已遮罩敏感视图。");
          return false;
        }
        return resp.json().then(function (payload) {
          if (state.projectId !== pid || state.viewMode !== "task") return false;
          if (validateTasksPayload(payload, pid) || String(payload.visibility_epoch) !== expectedEpoch) {
            wipeSensitiveState("可见域已变更，已清空旧视图并重新加载。", {
              severity: "warn", showLegacy: false, showLatest: false
            });
            state.projectId = pid;
            reload(pid, { append: false });
            return false;
          }
          state.cursor = null;
          state.hasMore = false;
          updateLoadMoreBtn();
          updateDriftBanner(true);
          setStatus("Snapshot drifted (409); reload to fetch latest");
          return true;
        });
      })
      .catch(function () {
        if (state.projectId === pid && state.viewMode === "task") {
          setSensitiveMasked(true, "漂移核验网络失败，已遮罩敏感视图。");
        }
        return false;
      });
  }

  function onVisibilityChange() {
    if (typeof document === "undefined") return;
    if (document.visibilityState === "hidden") {
      stopForegroundRecheck();
      if (state.viewMode === "legacy") {
        state.reqSeq += 1;
        abortControllerSafe(state.abortCtrl);
        state.abortCtrl = null;
        abortControllerSafe(state.appendAbortCtrl);
        state.appendAbortCtrl = null;
        abortControllerSafe(state.exportCtrl);
        state.exportCtrl = null;
        setSensitiveMasked(true, "页面处于后台，返回前台时将自动复核可见性。");
        state.legacyNeedsRecheck = true;
        return;
      }
      if (state.viewMode !== "task" || (!state.visibilityEpoch && !state.currentTask)) return;
      state.reqSeq += 1;
      state.tasksSeq += 1;
      state.exportSeq += 1;
      abortControllerSafe(state.abortCtrl);
      state.abortCtrl = null;
      abortControllerSafe(state.appendAbortCtrl);
      state.appendAbortCtrl = null;
      abortControllerSafe(state.tasksCtrl);
      state.tasksCtrl = null;
      invalidateVisibilityProbes();
      abortControllerSafe(state.exportCtrl);
      state.exportCtrl = null;
      if (state.viewMode === "task" && (state.visibilityEpoch || state.currentTask)) {
        setSensitiveMasked(true, "页面处于后台，返回前台时将自动复核可见性。");
      }
      return;
    }
    if (state.viewMode === "legacy" && state.projectId && state.legacyNeedsRecheck) {
      loadLegacyTimeline(state.projectId, { append: false, recheck: true });
      return;
    }
    if (state.viewMode === "task" && state.visibilityEpoch && state.projectId) {
      checkVisibilityAndFreshness("visibility");
      armForegroundRecheck();
    }
  }

  function onAuthOrStorageChanged(evt) {
    if (evt && evt.type === "storage" && evt.key &&
        !/auth|token|session|role|pair|cookie/i.test(String(evt.key))) {
      return;
    }
    state.authEpoch += 1;
    state.reqSeq += 1;
    state.statsSeq += 1;
    var headers = buildAuthHeaders();
    var devicesLogout = evt && evt.type === "coop:devices-changed" &&
      !headers["X-Synodx-Session-Token"] && !headers.Authorization;
    if (evt && (evt.type === "coop:logout" || devicesLogout)) {
      wipeSensitiveState("登录态已注销，已清空敏感视图。", {
        severity: "warn", showLegacy: false, showLatest: false
      });
      return;
    }
    if (evt && evt.type === "coop:devices-changed" && state.viewMode === "task") {
      var taskPid = state.projectId;
      wipeSensitiveState("身份状态已变化，正在按新权限重新加载。", {
        severity: "info", showLegacy: false, showLatest: false
      });
      state.viewMode = "task";
      state.projectId = taskPid;
      if (taskPid) reload(taskPid, { append: false });
      return;
    }
    if (state.viewMode === "legacy") {
      var prevPid = state.projectId;
      wipeSensitiveState("身份状态已变化，正在按新权限重新加载…", {
        severity: "info", showLegacy: false, showLatest: false
      });
      state.viewMode = "legacy";
      state.projectId = prevPid;
      if (prevPid) reload(prevPid, { append: false });
      return;
    }
    if (state.viewMode === "task" && state.visibilityEpoch && state.projectId) {
      checkVisibilityAndFreshness("auth");
    }
  }

  function onTraceLiveEvent(evt) {
    if (typeof document !== "undefined" && document.visibilityState === "hidden" && state.viewMode !== "task") return;
    var detail = evt && evt.detail && typeof evt.detail === "object" ? evt.detail : {};
    var currentPid = String(state.projectId || "").trim();
    if (!currentPid) return;
    var rawPid = detail.project_id;
    var detailPid = rawPid !== undefined && rawPid !== null ? String(rawPid).trim() : "";
    if (detailPid) {
      if (detailPid !== currentPid) return;
    } else if (!isTracePanelVisible()) {
      return;
    }
    if (state.viewMode === "task" && state.visibilityEpoch) {
      checkVisibilityAndFreshness("sse");
      return;
    }
    reload(currentPid, { append: false });
  }

  function isStatNum(val) {
    return typeof val === "number" && isFinite(val);
  }

  function statCountText(val) {
    return isStatNum(val) ? String(Math.round(val)) : "—";
  }

  function statDurationText(val) {
    if (!isStatNum(val) || val < 0) return "—";
    if (val < 1000) return Math.round(val) + "ms";
    if (val < 60000) return (val / 1000).toFixed(2) + "s";
    return (val / 60000).toFixed(2) + "m";
  }

  function statPercentText(val) {
    if (!isStatNum(val)) return "—";
    return (val * 100).toFixed(1) + "%";
  }

  function coverageStatus(summary, label) {
    if (!summary || typeof summary !== "object") return label + "=unknown";
    var bucket = label === "token" ? summary.token_coverage_bucket : summary.cost_coverage_bucket;
    if (typeof bucket === "string" && bucket.trim()) {
      return label + "=" + bucket.trim() + (summary.redacted === true ? " [redacted]" : "");
    }
    var knownKey = label === "token" ? "token_covered_count" : "known_count";
    var known = summary[knownKey];
    if (known === undefined && label === "token") known = summary.known_count;
    var total = summary.total_count;
    var ratio = label === "token" ? summary.token_coverage_ratio : summary.cost_coverage_ratio;
    var sourceKey = label === "token" ? "usage_source" : "cost_source";
    var source = typeof summary[sourceKey] === "string" ? String(summary[sourceKey]).trim() : "";
    if (isStatNum(total) && total > 0 && isStatNum(known)) {
      var suffix = source && source.toLowerCase() !== "unknown" ? " (" + source + ")" : "";
      return label + "=" + Math.round(known) + "/" + Math.round(total) + suffix;
    }
    if (isStatNum(ratio) && ratio >= 0) {
      return label + "=" + (ratio * 100).toFixed(1) + "%";
    }
    if (source && source.toLowerCase() !== "unknown") return label + "=" + source;
    return label + "=unknown";
  }

  function statsChipHtml(key, label, value, unknownFlag, extraClass) {
    var cls = "trace-stats-chip";
    if (unknownFlag) cls += " is-unknown";
    if (extraClass) cls += " " + extraClass;
    return '<span class="' + cls + '" data-stat="' + esc(key) + '">' +
      '<span class="trace-stats-label">' + esc(label) + '</span> ' +
      '<strong class="trace-stats-value">' + esc(value) + '</strong></span>';
  }

  function statsGroupHtml(group, title, chips) {
    return '<div class="trace-stats-group" data-stats-group="' + esc(group) + '">' +
      '<div class="trace-stats-group-title">' + esc(title) + '</div>' +
      chips.join("") + '</div>';
  }

  function formatCreditUnitsSummary(breakdown) {
    if (!breakdown || typeof breakdown !== "object" || Array.isArray(breakdown)) {
      return { text: "unknown", unknown: true };
    }
    var hasKey = function (key) { return Object.prototype.hasOwnProperty.call(breakdown, key); };
    if (!hasKey("credit_known_count") || !hasKey("total_count") || !hasKey("known_credit_units")) {
      return { text: "unknown", unknown: true };
    }
    var known = breakdown.credit_known_count;
    var total = breakdown.total_count;
    var units = breakdown.known_credit_units;
    if (typeof known !== "number" || !isFinite(known) || !Number.isInteger(known) || known < 0 ||
        typeof total !== "number" || !isFinite(total) || !Number.isInteger(total) || total < 0 ||
        typeof units !== "number" || !isFinite(units) || units < 0) {
      return { text: "unknown", unknown: true };
    }
    if (units === 0) {
      return { text: formatCreditMultiplier(0) + "（" + known + "/" + total + "）", unknown: false };
    }
    return {
      text: formatCreditMultiplier(units) + "（" + known + "/" + total + "）",
      unknown: false
    };
  }

  function renderSliceTaskStatsGroup(sliceRaw, payload) {
    var slice = sliceRaw && typeof sliceRaw === "object" && !Array.isArray(sliceRaw) ? sliceRaw : {};
    var breakdown = slice.cost_breakdown && typeof slice.cost_breakdown === "object" &&
      !Array.isArray(slice.cost_breakdown)
      ? slice.cost_breakdown
      : (payload && payload.cost_breakdown && typeof payload.cost_breakdown === "object" &&
        !Array.isArray(payload.cost_breakdown) ? payload.cost_breakdown : null);
    var completed = statCountText(slice.completed_tasks);
    var total = statCountText(slice.total_tasks);
    var completedText = completed === "—" ? "—" : (total === "—" ? completed : completed + " / " + total);
    var succeeded = statCountText(slice.succeeded_tasks);
    var failed = statCountText(slice.failed_tasks);
    var rate = statPercentText(slice.task_success_rate);
    var successText = "—";
    if (!(succeeded === "—" && failed === "—" && rate === "—")) {
      successText = succeeded + " / " + failed + " (" + rate + ")";
    }
    var p50 = statDurationText(slice.p50_task_wall_duration_ms);
    var audit = statCountText(slice.audit_calls);
    var costFmt = formatFourStateCostSummary(breakdown, "cost_breakdown");
    var creditFmt = formatCreditUnitsSummary(breakdown);
    var chips = [
      statsChipHtml("slice_completed_tasks", "完成任务", completedText, completedText === "—", ""),
      statsChipHtml("slice_task_success_rate", "成功/失败", successText, successText === "—", ""),
      statsChipHtml("slice_p50_task_wall_duration_ms", "P50 耗时", p50, p50 === "—", ""),
      statsChipHtml("slice_audit_calls", "审计调用", audit, audit === "—", ""),
      statsChipHtml("cost_breakdown", "四态成本", costFmt.text, costFmt.unknown, ""),
      statsChipHtml("credit_units", "相对倍率", creditFmt.text, creditFmt.unknown, "")
    ];
    return statsGroupHtml("slice_task", "整次任务 / 切片口径（单位：次任务 / 切片）", chips);
  }

  function renderCompletionStatsNoData(message, stateAttr) {
    var box = byId("trace-completion-stats");
    if (!box) return;
    var parts = [
      statsChipHtml("completed_tasks", "完成任务", "—", true, ""),
      statsChipHtml("task_success_rate", "成功/失败", "—", true, ""),
      statsChipHtml("p50_task_duration_ms", "P50 耗时", "—", true, ""),
      statsChipHtml("in_progress_tasks", "进行中", "—", true, ""),
      statsChipHtml("cancelled_tasks", "已取消", "—", true, ""),
      statsChipHtml("known_free_call_share", "免费占比", "—", true, ""),
      statsChipHtml("audit_calls", "审计调用", "—", true, ""),
      statsChipHtml("watched_exec_runs_total", "Watched Exec", "—", true, ""),
      statsChipHtml("cost_token_coverage", "成本/Token 覆盖", "—", true, ""),
      statsChipHtml("stats_status", "状态", message || "unknown", true, "is-error")
    ];
    box.hidden = false;
    box.setAttribute("data-stats-state", stateAttr || "error");
    box.innerHTML = parts.join("");
  }

  function renderCompletionStatsUnavailable(message) {
    renderCompletionStatsNoData(message || "统计暂不可用", "error");
  }

  function completionStatsHasOwnerBlocks(box) {
    var html = box && box.innerHTML ? String(box.innerHTML) : "";
    if (!html) return false;
    if (html.indexOf('data-stats-group="slice_task"') !== -1) return true;
    if (html.indexOf('data-stat="cost_breakdown"') !== -1) return true;
    if (html.indexOf('data-stat="credit_units"') !== -1) return true;
    return html.indexOf('data-stat="viewer_redacted"') === -1;
  }

  function invalidateOwnerStatsForViewer() {
    if (!state.isViewerMode) return;
    state.statsSeq += 1;
    abortControllerSafe(state.statsCtrl);
    state.statsCtrl = null;
    var box = byId("trace-completion-stats");
    if (!box) return;
    if (completionStatsHasOwnerBlocks(box)) {
      renderCompletionStatsNoData("视图已脱敏（redacted）", "redacted");
    }
  }

  function renderCompletionStats(payload) {
    var box = byId("trace-completion-stats");
    if (!box) return;
    if (!payload || typeof payload !== "object") {
      renderCompletionStatsUnavailable();
      return;
    }
    var ts = payload.task_summary && typeof payload.task_summary === "object" ? payload.task_summary : {};
    var we = payload.watched_exec_runs && typeof payload.watched_exec_runs === "object"
      ? payload.watched_exec_runs
      : (ts.watched_exec_runs && typeof ts.watched_exec_runs === "object" ? ts.watched_exec_runs : {});
    var completed = statCountText(ts.completed_tasks);
    var succeeded = statCountText(ts.succeeded_tasks);
    var failed = statCountText(ts.failed_tasks);
    var rate = statPercentText(ts.task_success_rate);
    var successText = "—";
    if (!(completed === "—" && succeeded === "—" && failed === "—" && rate === "—")) {
      successText = succeeded + " / " + failed + " (" + rate + ")";
    }
    var p50 = statDurationText(ts.p50_task_duration_ms);
    var inProgress = statCountText(ts.in_progress_tasks);
    var cancelled = statCountText(ts.cancelled_tasks);
    var freeShare = statPercentText(ts.known_free_call_share);
    if (freeShare !== "—" && isStatNum(ts.free_share_known_count) && isStatNum(ts.free_share_total_known)) {
      freeShare += " (" + Math.round(ts.free_share_known_count) + "/" + Math.round(ts.free_share_total_known) + ")";
    }
    var auditCalls = statCountText(ts.audit_calls);
    if (auditCalls !== "—" && (isStatNum(ts.audit_succeeded) || isStatNum(ts.audit_failed))) {
      auditCalls += " (ok " + statCountText(ts.audit_succeeded) + " / fail " + statCountText(ts.audit_failed) + ")";
    }
    var watchedTotal = statCountText(we.total);
    var coverage = coverageStatus(payload.cost_summary, "cost") + " · " + coverageStatus(payload.token_summary, "token");
    var parts = [
      statsChipHtml("completed_tasks", "完成任务", completed, completed === "—", ""),
      statsChipHtml("task_success_rate", "成功/失败", successText, successText === "—", ""),
      statsChipHtml("p50_task_duration_ms", "P50 耗时", p50, p50 === "—", ""),
      statsChipHtml("in_progress_tasks", "进行中", inProgress, inProgress === "—", ""),
      statsChipHtml("cancelled_tasks", "已取消", cancelled, cancelled === "—", ""),
      statsChipHtml("known_free_call_share", "免费占比", freeShare, freeShare === "—", ""),
      statsChipHtml("audit_calls", "审计调用", auditCalls, auditCalls === "—", ""),
      statsChipHtml("watched_exec_runs_total", "Watched Exec", watchedTotal, watchedTotal === "—", ""),
      statsChipHtml("cost_token_coverage", "成本/Token 覆盖", coverage, coverage.indexOf("unknown") !== -1, "")
    ];
    var redactedStats = state.isViewerMode || payload.redacted === true || payload.viewer === true;
    if (redactedStats) {
      parts.push(statsChipHtml("viewer_redacted", "视图", "redacted", false, "is-redacted"));
      box.hidden = false;
      box.setAttribute("data-stats-state", "ready");
      box.innerHTML = parts.join("");
      return;
    }
    var sliceHtml = renderSliceTaskStatsGroup(payload.slice_task_summary, payload);
    var dispatchHtml = statsGroupHtml("dispatch_group", "派发组口径（单位：派发组）", parts);
    box.hidden = false;
    box.setAttribute("data-stats-state", "ready");
    box.innerHTML = sliceHtml + dispatchHtml;
  }

  function matchesRequestedProject(payload, reqPid) {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return false;
    if (typeof reqPid !== "string" || reqPid.length <= 0) return false;
    if (typeof payload.project_id !== "string") return false;
    var trimmed = payload.project_id.trim();
    if (trimmed === "") return false;
    return trimmed === reqPid;
  }

  function loadCompletionStats(pid, sharedSignal) {
    var myAuthEpoch = state.authEpoch;
    var reqPid = String(pid || "").trim();
    var mySeq = ++state.statsSeq;
    if (!reqPid) {
      renderCompletionStatsNoData("未选择项目", "empty");
      return Promise.resolve(null);
    }
    if (!sharedSignal) {
      if (state.statsCtrl && typeof state.statsCtrl.abort === "function") state.statsCtrl.abort();
      state.statsCtrl = typeof AbortController === "function" ? new AbortController() : null;
    }
    var signal = sharedSignal || (state.statsCtrl ? state.statsCtrl.signal : null);
    var primaryUrl = "/api/v1/analytics?project=" + encodeURIComponent(reqPid) +
      "&project_id=" + encodeURIComponent(reqPid) + "&window_days=7";
    var fallbackUrl = "/api/v1/control-center/analytics?project=" + encodeURIComponent(reqPid) +
      "&window_days=7";
    function isCurrent() {
      return myAuthEpoch === state.authEpoch && mySeq === state.statsSeq && String(state.projectId || "").trim() === reqPid;
    }
    function requestStats(url) {
      var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
      if (signal) fetchOpts.signal = signal;
      return fetch(url, fetchOpts);
    }
    function hasStatsPayload(payload) {
      return Boolean(payload && typeof payload === "object" &&
        (payload.task_summary || payload.watched_exec_runs));
    }
    function unavailable() {
      if (!isCurrent()) return null;
      renderCompletionStatsUnavailable("统计暂不可用");
      return null;
    }
    function projectMismatch() {
      if (!isCurrent()) return null;
      renderCompletionStatsUnavailable("项目统计归属不可核验");
      return null;
    }
    function acceptPayload(payload) {
      if (!isCurrent()) return null;
      if (!matchesRequestedProject(payload, reqPid)) return projectMismatch();
      if (hasStatsPayload(payload)) {
        renderCompletionStats(payload);
        return payload;
      }
      return unavailable();
    }
    function fallback() {
      if (!isCurrent()) return Promise.resolve(null);
      return requestStats(fallbackUrl)
        .then(function (resp) {
          if (!isCurrent()) return null;
          if (!resp || !resp.ok) return unavailable();
          return resp.json().then(acceptPayload);
        })
        .catch(function (err) {
          if (err && err.name === "AbortError") return null;
          return unavailable();
        });
    }
    return requestStats(primaryUrl)
      .then(function (resp) {
        if (!isCurrent()) return null;
        if (resp && resp.ok) {
          return resp.json().then(acceptPayload);
        }
        if (resp && resp.status === 404) return fallback();
        return unavailable();
      })
      .catch(function (err) {
        if (err && err.name === "AbortError") return null;
        return unavailable();
      });
  }

  function buildTrackGroups(visibleSpans) {
    var groups = [];
    var indexByKey = {};
    if (effectiveGroupMode() === "wp") {
      var nodes = state.dag && Array.isArray(state.dag.nodes) ? state.dag.nodes : [];
      for (var n = 0; n < nodes.length; n++) {
        var nd = nodes[n];
        var gKey = "wp:" + String(nd.group_id || "unassigned");
        if (indexByKey[gKey] === undefined) {
          indexByKey[gKey] = groups.length;
          groups.push({
            key: gKey,
            label: String(nd.group_label || nd.group_id || "未归属"),
            trackLabel: String(nd.group_kind || "wp"),
            collapsible: true,
            spans: []
          });
        }
      }
      for (var s = 0; s < visibleSpans.length; s++) {
        var spWp = visibleSpans[s];
        var sid = getSpanId(spWp);
        var mappedNode = (spWp.node_id && state.dagNodesById[spWp.node_id]) ||
          (state.spanToNodeId[sid] ? state.dagNodesById[state.spanToNodeId[sid]] : null);
        var spGk = mappedNode ? ("wp:" + String(mappedNode.group_id || "unassigned")) : "wp:unassigned";
        if (indexByKey[spGk] === undefined) {
          indexByKey[spGk] = groups.length;
          groups.push({
            key: spGk,
            label: mappedNode ? String(mappedNode.group_label || mappedNode.group_id || "未归属") : "未归属",
            trackLabel: mappedNode ? String(mappedNode.group_kind || "unassigned") : "unassigned",
            collapsible: true,
            spans: []
          });
        }
        groups[indexByKey[spGk]].spans.push(spWp);
      }
      var nonEmptyWp = [];
      for (var w = 0; w < groups.length; w++) {
        if (groups[w].spans.length > 0) nonEmptyWp.push(groups[w]);
      }
      return nonEmptyWp;
    }
    for (var i = 0; i < state.tracks.length; i++) {
      var t = state.tracks[i];
      var key = String(t.track_id || t.id || t.source || "");
      if (!key) continue;
      indexByKey[key] = groups.length;
      groups.push({
        key: key,
        label: String(t.display_label || t.label || t.name || key),
        trackLabel: String(t.label || t.name || key),
        spans: []
      });
    }
    for (var j = 0; j < visibleSpans.length; j++) {
      var sp = visibleSpans[j];
      var spKey = String(sp.track_id || getSpanSource(sp));
      if (indexByKey[spKey] === undefined) {
        indexByKey[spKey] = groups.length;
        groups.push({ key: spKey, label: spKey, trackLabel: spKey, spans: [] });
      }
      groups[indexByKey[spKey]].spans.push(sp);
    }
    var nonEmpty = [];
    for (var k = 0; k < groups.length; k++) {
      if (groups[k].spans.length > 0) nonEmpty.push(groups[k]);
    }
    return nonEmpty;
  }

  function placeSpanGeometry(span, minMs, rangeMs) {
    var timing = extractTiming(span);
    var leftPct = Math.max(0, Math.min(99.2, ((timing.startMs - minMs) / rangeMs) * 100));
    var widthPct = Math.max(0.8, Math.min(100 - leftPct, ((timing.endMs - timing.startMs) / rangeMs) * 100));
    return { timing: timing, leftPct: leftPct, widthPct: widthPct };
  }

  function traceViewportWidth() {
    if (typeof window !== "undefined" && typeof window.innerWidth === "number" && window.innerWidth > 0) {
      return window.innerWidth;
    }
    return 0;
  }

  function traceGutterPx() {
    var vw = traceViewportWidth();
    return (vw > 0 && vw <= 767) ? 0 : 148;
  }

  function unzoomedLaneWidthPx(canvas) {
    var gutterPx = traceGutterPx();
    var containerW = canvas && typeof canvas.clientWidth === "number" && canvas.clientWidth > 0
      ? canvas.clientWidth : 948;
    return Math.max(320, containerW - gutterPx);
  }

  function syncRenderedBarDensities(canvas) {
    if (!canvas || typeof canvas.querySelectorAll !== "function") return;
    var bars = canvas.querySelectorAll(".trace-bar");
    for (var i = 0; i < bars.length; i++) {
      var bar = bars[i];
      var width = 0;
      if (typeof bar.getBoundingClientRect === "function") {
        var rect = bar.getBoundingClientRect();
        width = rect && typeof rect.width === "number" ? rect.width : 0;
      }
      if (!(width > 0) && typeof bar.clientWidth === "number") width = bar.clientWidth;
      if (!(width > 0)) continue;
      var density = computeBarDensity(width);
      if (bar.getAttribute("data-density") !== density) {
        bar.setAttribute("data-density", density);
      }
      var hasExt = typeof bar.getAttribute === "function" &&
        bar.getAttribute("data-has-ext-label") === "1";
      if (typeof bar.querySelector === "function") {
        var label = bar.querySelector(".trace-bar-label");
        var dur = bar.querySelector(".trace-bar-dur");
        if (label && label.classList) label.classList.toggle("sr-only", hasExt || density === "compact");
        if (dur && dur.classList) dur.classList.toggle("sr-only", hasExt || density !== "full");
      }
    }
  }

  function selectSpan(spanId) {
    var nextId = spanId === undefined || spanId === null ? "" : String(spanId);
    var prevId = String(state.selectedSpanId || "");
    if (nextId === prevId) return;
    state.jumpSeq += 1;
    state.selectedSpanId = nextId;
    if (state.viewMode === "task") {
      state.selectedEdgeId = "";
      var sp = nextId ? state.spansById[nextId] : null;
      state.selectedNodeId = nextId ? (state.spanToNodeId[nextId] || (sp && sp.node_id ? String(sp.node_id) : "")) : "";
      renderDagSection();
    }
    renderTracks();
    renderInspector(state.selectedSpanId ? state.spansById[state.selectedSpanId] : null);
  }

  function traceBarHeightPx() {
    try {
      if (typeof window !== "undefined" && typeof window.getComputedStyle === "function" &&
          typeof document !== "undefined" && document.body) {
        var probe = document.createElement("button");
        probe.className = "trace-bar";
        probe.style.visibility = "hidden";
        probe.style.position = "absolute";
        probe.style.left = "-9999px";
        probe.style.top = "0";
        document.body.appendChild(probe);
        var height = probe.getBoundingClientRect().height;
        if (typeof probe.remove === "function") probe.remove();
        if (isFinite(height) && height > 0) return height;
      }
    } catch (_err) {
      /* fallback to the desktop bar height */
    }
    return 22;
  }

  function extLabelPlacement(barPx, barLeftPx, barRightPx, availRight, availLeft, totalLanePx) {
    if (barPx >= FULL_BAR_MIN_PX) {
      return {
        extSide: "none", extBoxPx: 0, extLeftPx: barLeftPx,
        packLeftPx: barLeftPx, packRightPx: barRightPx, inlineFallback: false
      };
    }
    if (availRight >= EXT_LABEL_PREFERRED_PX ||
        (availRight >= availLeft && availRight >= EXT_LABEL_MIN_PX)) {
      var boxR = Math.min(EXT_LABEL_PREFERRED_PX, availRight);
      return {
        extSide: "right", extBoxPx: boxR, extLeftPx: barRightPx + EXT_LABEL_GAP_PX,
        packLeftPx: barLeftPx, packRightPx: barRightPx + EXT_LABEL_GAP_PX + boxR,
        inlineFallback: false
      };
    }
    if (availLeft >= EXT_LABEL_MIN_PX) {
      var boxL = Math.min(EXT_LABEL_PREFERRED_PX, availLeft);
      return {
        extSide: "left", extBoxPx: boxL, extLeftPx: barLeftPx - EXT_LABEL_GAP_PX - boxL,
        packLeftPx: barLeftPx - EXT_LABEL_GAP_PX - boxL, packRightPx: barRightPx,
        inlineFallback: false
      };
    }
    return {
      extSide: "none", extBoxPx: 0, extLeftPx: barLeftPx,
      packLeftPx: barLeftPx, packRightPx: barRightPx, inlineFallback: true
    };
  }

  function packTrackSpans(spans, minMs, rangeMs, totalLanePx, placementFn) {
    var items = [];
    var lanePx = isFinite(totalLanePx) && totalLanePx > 0 ? totalLanePx : 800;
    var place = typeof placementFn === "function" ? placementFn : extLabelPlacement;
    for (var i = 0; i < spans.length; i++) {
      var span = spans[i];
      var geo = placeSpanGeometry(span, minMs, rangeMs);
      var barPx = Math.max(MIN_BAR_PX, Math.min(lanePx, Math.round(geo.widthPct / 100 * lanePx)));
      var barLeftPx = Math.max(0, Math.min(lanePx - barPx, Math.round(geo.leftPct / 100 * lanePx)));
      var barRightPx = barLeftPx + barPx;
      var availRight = Math.max(0, lanePx - barRightPx - EXT_LABEL_GAP_PX);
      var availLeft = Math.max(0, barLeftPx - EXT_LABEL_GAP_PX);
      var decision = place(barPx, barLeftPx, barRightPx, availRight, availLeft, lanePx);
      items.push({
        span: span,
        sid: getSpanId(span),
        timing: geo.timing,
        startMs: geo.timing.startMs,
        endMs: geo.timing.endMs,
        barPx: barPx,
        barLeftPx: barLeftPx,
        barRightPx: barRightPx,
        leftPct: barLeftPx / lanePx * 100,
        widthPct: barPx / lanePx * 100,
        extSide: decision.extSide,
        extBoxPx: decision.extBoxPx,
        extLeftPx: decision.extLeftPx,
        extLeftPct: decision.extLeftPx / lanePx * 100,
        extWidthPct: decision.extBoxPx / lanePx * 100,
        packLeftPx: decision.packLeftPx,
        packRightPx: decision.packRightPx,
        inlineFallback: decision.inlineFallback
      });
    }
    items.sort(function (a, b) {
      if (a.startMs !== b.startMs) return a.startMs - b.startMs;
      if (a.endMs !== b.endMs) return a.endMs - b.endMs;
      return a.sid < b.sid ? -1 : (a.sid > b.sid ? 1 : 0);
    });
    var rowIntervals = [];
    for (var j = 0; j < items.length; j++) {
      var item = items[j];
      var subRow = -1;
      for (var r = 0; r < rowIntervals.length; r++) {
        var ivs = rowIntervals[r];
        var fits = true;
        for (var k = 0; k < ivs.length; k++) {
          var iv = ivs[k];
          if (!(iv.right <= item.packLeftPx || item.packRightPx <= iv.left)) {
            fits = false;
            break;
          }
        }
        if (fits) {
          subRow = r;
          ivs.push({ left: item.packLeftPx, right: item.packRightPx });
          break;
        }
      }
      if (subRow < 0) {
        subRow = rowIntervals.length;
        rowIntervals.push([{ left: item.packLeftPx, right: item.packRightPx }]);
      }
      item.subRow = subRow;
    }
    return { items: items, rowCount: Math.max(1, rowIntervals.length) };
  }

  function renderUntimedStrip(untimedSpans, conn) {
    var strip = byId("trace-untimed-strip");
    if (!strip) return;
    var list = Array.isArray(untimedSpans) ? untimedSpans : [];
    if (list.length === 0) {
      strip.hidden = true;
      strip.innerHTML = "";
      return;
    }
    var linked = conn && conn.linkedSpanIds ? conn.linkedSpanIds : {};
    var chips = [];
    for (var i = 0; i < list.length; i++) {
      var span = list[i];
      var sid = getSpanId(span);
      var status = normalizeStatus(span.status);
      var cls = "trace-untimed-chip";
      if (state.selectedSpanId) {
        if (sid === state.selectedSpanId) cls += " is-selected";
        else if (linked[sid]) cls += " is-flow-linked";
        else cls += " is-dimmed";
      }
      var label = barTitle(span);
      chips.push(
        '<button type="button" class="' + cls + '" data-span-id="' + esc(sid) +
        '" data-status="' + esc(status) + '" title="' + esc(label + " (untimed)") + '">' +
        '<span class="trace-untimed-chip-label">' + esc(label) + '</span>' +
        advisoryBadgeHtml(span) +
        '<span class="trace-untimed-chip-meta">untimed</span></button>'
      );
    }
    strip.hidden = false;
    strip.innerHTML = '<span class="trace-untimed-strip-title">无时序 Span (' + esc(String(list.length)) + ')</span>' + chips.join("");
  }

  function renderTimeAxisHtml(minMs, maxMs, rangeMs) {
    var fractions = [0, 0.25, 0.5, 0.75, 1];
    var ticks = [];
    for (var i = 0; i < fractions.length; i++) {
      ticks.push('<span class="trace-axis-tick">+' + esc(formatRelativeSpan(rangeMs * fractions[i])) + '</span>');
    }
    var summary = formatLocalClock(minMs) + " → " + formatLocalClock(maxMs) + " · 跨度 " + formatRelativeSpan(rangeMs);
    return '<div class="trace-time-axis">' +
      '<div class="trace-axis-ticks">' + ticks.join("") + '</div>' +
      '<div class="trace-axis-summary">' + esc(summary) + '</div>' +
      '</div>';
  }

  function renderFlowSvg(flows, posMap, totalHeight) {
    if (!state.selectedSpanId || flows.length === 0 || !(totalHeight > 0)) return "";
    var height = Math.max(1, Math.round(totalHeight));
    var defs =
      '<defs><marker id="trace-flow-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">' +
      '<path d="M 0 1 L 10 5 L 0 9 z" fill="var(--accent)" /></marker></defs>';
    var paths = [];
    for (var i = 0; i < flows.length; i++) {
      var fl = flows[i];
      var fromKey = state.endpointToSpan[String(fl.from_endpoint_id || "")] || String(fl.from_endpoint_id || "");
      var toKey = state.endpointToSpan[String(fl.to_endpoint_id || "")] || String(fl.to_endpoint_id || "");
      var a = posMap[fromKey];
      var b = posMap[toKey];
      if (!a || !b) continue;
      var x1 = (a.centerPct * 10).toFixed(1);
      var y1 = Number(a.centerY).toFixed(1);
      var x2 = (b.centerPct * 10).toFixed(1);
      var y2 = Number(b.centerY).toFixed(1);
      var midX = (((a.centerPct + b.centerPct) / 2) * 10).toFixed(1);
      paths.push(
        '<path class="trace-flow-path" d="M ' + x1 + ' ' + y1 + ' C ' + midX + ' ' + y1 + ' ' + midX + ' ' + y2 + ' ' + x2 + ' ' + y2 +
        '" fill="none" stroke="var(--accent)" stroke-width="2" stroke-opacity="0.85" marker-end="url(#trace-flow-arrow)" />'
      );
    }
    if (paths.length === 0) return "";
    return '<svg class="trace-flow-svg" viewBox="0 0 1000 ' + height + '" preserveAspectRatio="none" aria-hidden="true">' + defs + paths.join("") + '</svg>';
  }

  function visibleSpans() {
    var list = [];
    for (var i = 0; i < state.spans.length; i++) {
      var sp = state.spans[i];
      var src = getSpanSource(sp);
      if (Object.prototype.hasOwnProperty.call(state.enabledSources, src) &&
          !state.enabledSources[src]) continue;
      list.push(sp);
    }
    return list;
  }

  function renderTrackRow(grp, packed, ctx) {
    var compact = ctx.compact;
    var conn = ctx.conn;
    var trackTop = ctx.trackTop;
    var fullTitle = grp.label === grp.trackLabel
      ? grp.label : grp.label + " · " + grp.trackLabel;
    if (grp.collapsible && state.collapsedGroups[grp.key]) {
      var collapsedH = 36;
      var cHtml =
        '<div class="trace-track-row is-collapsed" style="min-height:' + String(collapsedH) + 'px;">' +
        '<div class="trace-track-label" data-track-id="' + esc(grp.key) + '" data-group-toggle="' + esc(grp.key) +
        '" title="' + esc(fullTitle) + '"><span>▸ ' + esc(grp.label) +
        '</span><span class="pill-count">' + esc(String(packed.items.length)) + '</span></div>' +
        '<div class="trace-track-lane" style="height:' + String(collapsedH) + 'px;min-height:' + String(collapsedH) +
        'px;"><span class="trace-unknown-val">已折叠（点击组名展开）</span></div></div>';
      return { html: cHtml, laneHeight: collapsedH };
    }
    var rowCount = packed.rowCount;
    var laneHeight = Math.max(1, rowCount) * ctx.rowPitch;
    var bars = [];
    var totalLanePx = ctx.laneWidthPx;
    for (var b = 0; b < packed.items.length; b++) {
      var item = packed.items[b];
      var sid = item.sid;
      var subRow = item.subRow;
      var centerY = trackTop + subRow * ctx.rowPitch + ctx.rowPitch / 2;
      var leftCss, widthCss, density, gapHtml = "", extHtml = "", hasExt = false;
      if (compact) {
        leftCss = item.leftPx.toFixed(0) + "px";
        widthCss = item.widthPx.toFixed(0) + "px";
        density = "full";
        if (item.gapText) {
          gapHtml = '<span class="trace-compact-gap" style="left:' +
            (item.leftPx - COMPACT_GAP_PX).toFixed(0) + "px;width:" +
            COMPACT_GAP_PX + 'px;">' + esc(item.gapText) + '</span>';
        }
      } else {
        leftCss = item.leftPct.toFixed(4) + "%";
        widthCss = item.widthPct.toFixed(4) + "%";
        density = computeBarDensity(item.barPx);
        hasExt = item.extSide === "right" || item.extSide === "left";
      }
      var centerPct = compact
        ? ((item.leftPx + item.widthPx / 2) / compact.totalWidthPx * 100)
        : ((item.barLeftPx + item.barPx / 2) / totalLanePx * 100);
      ctx.posMap[sid] = {
        row: ctx.rowIndex,
        subRow: subRow,
        leftPct: centerPct,
        widthPct: compact ? 0 : item.widthPct,
        trackTop: trackTop,
        centerPct: centerPct,
        centerY: centerY
      };
      var topPx = (subRow * ctx.rowPitch + (ctx.rowPitch - ctx.barHeightPx) / 2).toFixed(0);
      if (hasExt) extHtml = renderExtLabelHtml(item, conn, topPx);
      bars.push(gapHtml + renderBarHtml(item, conn, density, leftCss, widthCss, topPx, hasExt) + extHtml);
    }
    var toggleAttr = grp.collapsible ? ' data-group-toggle="' + esc(grp.key) + '"' : "";
    var labelPrefix = grp.collapsible ? "▾ " : "";
    var html =
      '<div class="trace-track-row" style="min-height:' + String(laneHeight) + 'px;">' +
      '<div class="trace-track-label" data-track-id="' + esc(grp.key) + '"' + toggleAttr +
      ' title="' + esc(fullTitle) + '"><span>' + labelPrefix + esc(grp.label) +
      '</span><span class="pill-count">' + esc(String(packed.items.length)) + '</span></div>' +
      '<div class="trace-track-lane" data-sub-rows="' + esc(String(rowCount)) +
      '" style="height:' + String(laneHeight) + 'px;min-height:' + String(laneHeight) +
      'px;">' + bars.join("") + '</div></div>';
    return { html: html, laneHeight: laneHeight };
  }

  function renderTracks() {
    var canvas = byId("trace-tracks-canvas");
    if (!canvas) return;
    var baseLanePx = unzoomedLaneWidthPx(canvas);
    var gutterPx = traceGutterPx();
    var totalLanePx = Math.max(320, Math.round(baseLanePx * Math.max(1, state.zoom)));
    state.lastLaneWidthPx = totalLanePx;
    state.lastGutterPx = gutterPx;
    var allVisible = visibleSpans();
    var timed = [];
    var untimed = [];
    var minMs = Infinity;
    var maxMs = -Infinity;
    for (var i = 0; i < allVisible.length; i++) {
      var sp = allVisible[i];
      var tm = extractTiming(sp);
      if (!tm.hasDuration && tm.startMs === 0) {
        untimed.push(sp);
        continue;
      }
      if (tm.startMs < minMs) minMs = tm.startMs;
      if (tm.endMs > maxMs) maxMs = tm.endMs;
      timed.push(sp);
    }
    var selSpan = state.selectedSpanId ? state.spansById[state.selectedSpanId] : null;
    var conn = findConnectedFlows(selSpan);
    renderUntimedStrip(untimed, conn);
    renderSpanTable(allVisible);
    if (timed.length === 0) {
      state.timeRange = { minMs: 0, maxMs: 1 };
      canvas.innerHTML = '<div class="trace-empty-state">No timed trace spans match the active filters.</div>';
      return;
    }
    if (!isFinite(minMs)) minMs = 0;
    if (!isFinite(maxMs) || maxMs <= minMs) maxMs = minMs + 1;
    state.timeRange = { minMs: minMs, maxMs: maxMs };
    var rangeMs = Math.max(1, maxMs - minMs);
    var groups = buildTrackGroups(timed);
    var posMap = {};
    var rowsHtml = [];
    var trackTop = 0;
    var barHeightPx = traceBarHeightPx();
    var rowPitch = Math.max(38, barHeightPx + 8);
    var compact = state.layoutMode === "compact"
      ? computeCompactLayout(groups, baseLanePx, state.zoom, rangeMs, gutterPx)
      : null;
    for (var r = 0; r < groups.length; r++) {
      var grp = compact ? compact.groups[r] : groups[r];
      var packed = compact
        ? { items: grp.items, rowCount: 1 }
        : packTrackSpans(grp.spans, minMs, rangeMs, totalLanePx);
      var rendered = renderTrackRow(grp, packed, {
        compact: compact, conn: conn, rowIndex: r, trackTop: trackTop,
        barHeightPx: barHeightPx, rowPitch: rowPitch, laneWidthPx: totalLanePx,
        effectiveZoom: Math.max(1, state.zoom), posMap: posMap
      });
      rowsHtml.push(rendered.html);
      trackTop += rendered.laneHeight;
    }
    var widthCss = compact
      ? Math.round(compact.innerWidthPx) + "px"
      : Math.round(totalLanePx + gutterPx) + "px";
    var axisHtml = renderTimeAxisHtml(minMs, maxMs, rangeMs);
    var svgHtml = renderFlowSvg(conn.flows, posMap, trackTop);
    canvas.innerHTML =
      '<div class="trace-tracks-inner" style="width:' + widthCss + ';">' +
      axisHtml + '<div class="trace-rows-wrap">' + svgHtml + rowsHtml.join("") + '</div></div>';
    syncRenderedBarDensities(canvas);
  }

  function mergePayload(data, append) {
    var incomingSpans = Array.isArray(data.spans) ? data.spans : [];
    var incomingTracks = Array.isArray(data.tracks) ? data.tracks : [];
    var incomingFlows = (Array.isArray(data.flows) ? data.flows : []).concat(
      Array.isArray(data.cross_page_flows) ? data.cross_page_flows : []);
    if (!append) {
      state.spans = [];
      state.spansById = {};
      state.endpointToSpan = {};
      state.tracks = incomingTracks.slice();
      state.flows = [];
    } else if (incomingTracks.length > 0) {
      var seenTracks = {};
      for (var t = 0; t < state.tracks.length; t++) {
        seenTracks[String(state.tracks[t].track_id || state.tracks[t].id || "")] = true;
      }
      for (var nt = 0; nt < incomingTracks.length; nt++) {
        var tid = String(incomingTracks[nt].track_id || incomingTracks[nt].id || "");
        if (tid && !seenTracks[tid]) {
          state.tracks.push(incomingTracks[nt]);
          seenTracks[tid] = true;
        }
      }
    }
    for (var i = 0; i < incomingSpans.length; i++) {
      var sp = incomingSpans[i];
      var sid = getSpanId(sp);
      if (!sid) continue;
      if (!state.spansById[sid]) state.spans.push(sp);
      state.spansById[sid] = sp;
      if (sp.endpoint_id) state.endpointToSpan[String(sp.endpoint_id)] = sid;
    }
    // A full reload replaces spansById. If the previously selected span is
    // gone, drop the selection and invalidate any in-flight jump immediately;
    // when it is still present, keep the SSE-repainted selection/conflict UI.
    if (!append && state.selectedSpanId && !state.spansById[state.selectedSpanId]) {
      state.selectedSpanId = "";
      state.jumpSeq += 1;
    }
    var seenFlows = {};
    for (var f = 0; f < state.flows.length; f++) {
      var ef = state.flows[f];
      seenFlows[String(ef.relation_type) + "|" + String(ef.from_endpoint_id) + "|" + String(ef.to_endpoint_id) + "|" + String(ef.evidence_version)] = true;
    }
    for (var nf = 0; nf < incomingFlows.length; nf++) {
      var fl = incomingFlows[nf];
      var fk = String(fl.relation_type) + "|" + String(fl.from_endpoint_id) + "|" + String(fl.to_endpoint_id) + "|" + String(fl.evidence_version);
      if (!seenFlows[fk]) {
        state.flows.push(fl);
        seenFlows[fk] = true;
      }
    }
    var pg = data.pagination || {};
    state.cursor = pg.next_cursor || null;
    state.hasMore = Boolean(state.cursor && pg.has_more !== false);
    updateDiagnostics(data.diagnostics);
    updateDriftBanner(pg.drifted === true);
    updateLoadMoreBtn();
  }

  function rebuildDagIndex(dag) {
    var d = dag && typeof dag === "object" ? dag : {};
    var nodes = Array.isArray(d.nodes) ? d.nodes : [];
    var edges = Array.isArray(d.edges) ? d.edges : [];
    var tent = Array.isArray(d.tentative_links) ? d.tentative_links : [];
    state.dag = { nodes: nodes, edges: edges, tentative_links: tent };
    state.dagNodesById = {};
    state.dagEdgesById = {};
    state.spanToNodeId = {};
    for (var i = 0; i < nodes.length; i++) {
      var n = nodes[i];
      if (!n || !n.node_id) continue;
      state.dagNodesById[String(n.node_id)] = n;
      if (Array.isArray(n.span_ids)) {
        for (var j = 0; j < n.span_ids.length; j++) {
          if (n.span_ids[j]) state.spanToNodeId[String(n.span_ids[j])] = String(n.node_id);
        }
      }
    }
    for (var k = 0; k < edges.length; k++) {
      if (edges[k] && edges[k].flow_id) state.dagEdgesById[String(edges[k].flow_id)] = edges[k];
    }
  }

  function mergeTaskPayload(data, append) {
    state.visibilityEpoch = String(data.visibility_epoch || "");
    state.detailRevision = String(data.projection_revision || "");
    state.currentTask = data.task || null;
    if (data.task && data.task.task_key) state.selectedTaskKey = String(data.task.task_key);
    if (data.task && data.task.run_version) state.selectedRunVersion = String(data.task.run_version);
    if (data.task && String(data.task.status || "").toLowerCase() === "succeeded") {
      var tBase = taskBaselineKey(data.task);
      if (tBase && (!state.latestSuccessBaseline || isNewerSucceededTask(state.latestSuccessBaseline, tBase))) {
        state.latestSuccessBaseline = tBase;
      }
    }
    var wasViewerMode = state.isViewerMode;
    applyViewerFilterState(detectViewerTaskMode(data));
    if (state.isViewerMode && !wasViewerMode) invalidateOwnerStatsForViewer();
    rebuildDagIndex(data.dag);
    mergePayload(data, append);
    for (var i = 0; i < state.spans.length; i++) {
      var sp = state.spans[i];
      var sid = getSpanId(sp);
      if (sid && sp.node_id && !state.spanToNodeId[sid]) state.spanToNodeId[sid] = String(sp.node_id);
    }
    if (!append) {
      if (state.selectedNodeId && !state.dagNodesById[state.selectedNodeId]) state.selectedNodeId = "";
      if (state.selectedEdgeId && !state.dagEdgesById[state.selectedEdgeId]) state.selectedEdgeId = "";
    }
    showContractBanner("");
    if (typeof document !== "undefined" && document.visibilityState === "hidden" && typeof setSensitiveMasked === "function") setSensitiveMasked(true);
    renderTaskHeaderAndSummary();
    renderDagSection();
    renderHistoryList();
    renderTracks();
    var selNode = state.selectedNodeId ? state.dagNodesById[state.selectedNodeId] : null;
    if (state.selectedEdgeId && state.dagEdgesById[state.selectedEdgeId]) {
      renderEdgeInspector(state.dagEdgesById[state.selectedEdgeId]);
    } else {
      renderInspector(state.selectedSpanId ? state.spansById[state.selectedSpanId] : null, selNode);
    }
    syncDeepLinkUrl();
    armForegroundRecheck();
  }

  function handleAppendEpochChange(ctx) {
    // Append paging crossed into a different visibility/permission domain. The
    // page belongs to new permissions: drop all sensitive state, never append
    // the page, then reload the current task from head once with anti-loop
    // guards (skipEpochCheck keeps the fresh load from re-triggering this path).
    wipeSensitiveState("翻页时访问权限或可见域发生变化，已清空原敏感视图并按新权限重新加载。", {
      severity: "warn", showLegacy: false, showLatest: false
    });
    state.projectId = ctx.pid;
    state.pinned = Boolean(ctx.pinned);
    return selectTask(ctx.taskKey, ctx.runVersion, {
      projectId: ctx.pid, pinned: Boolean(ctx.pinned), skipEpochCheck: true
    });
  }

  function handleTaskTimelineResponse(resp, ctx) {
    if (ctx.mySeq !== state.reqSeq || state.projectId !== ctx.pid || state.viewMode !== "task") return null;
    if (!resp) { setStatus("Trace load failed"); return null; }
    if (resp.status === 401 || resp.status === 403) {
      wipeSensitiveState("登录态或访问权限不足（HTTP " + resp.status + "），已清空敏感视图。", {
        severity: "error", showLegacy: false, showLatest: false
      });
      setStatus("Unauthorized (HTTP " + resp.status + ")");
      return null;
    }
    if (resp.status === 404) {
      return safeReadErrorCode(resp).then(function (code) {
        if (ctx.mySeq !== state.reqSeq || state.projectId !== ctx.pid) return null;
        if (code === "trace_task_not_found") {
          wipeSensitiveState("所选任务不存在或无权访问（404 trace_task_not_found），已清空视图。", {
            severity: "warn", showLegacy: false, showLatest: true
          });
        } else {
          showContractBanner("任务详情路由不可用（HTTP 404），可显式切换旧版原始事件。", {
            severity: "warn", showLegacy: true, showLatest: false
          });
        }
        setStatus("Task not found (HTTP 404)");
        return null;
      });
    }
    if (resp.status === 409) return verifyDriftVisibility(ctx.pid, ctx.taskKey, ctx.runVersion).then(function () { return null; });
    if (resp.status === 413 || resp.status === 503 || !resp.ok) {
      return safeReadErrorCode(resp).then(function (code) {
        if (ctx.mySeq !== state.reqSeq || state.projectId !== ctx.pid) return null;
        var msg = resp.status === 413 ? "任务明细超出查询上限（413 " + (code || "trace_scope_too_large") + "）。"
          : (resp.status === 503 ? "Trace 数据源暂不可用（503 " + (code || "trace_source_unavailable") + "）。"
            : "任务详情加载失败（HTTP " + resp.status + (code ? " " + code : "") + "）。");
        showContractBanner(msg, { severity: "error", showLegacy: true, showLatest: true });
        setStatus("Trace load failed (HTTP " + resp.status + ")");
        return null;
      });
    }
    return resp.json().then(function (payload) {
      if (ctx.mySeq !== state.reqSeq || state.projectId !== ctx.pid || state.viewMode !== "task") return null;
      if (ctx.append && ctx.expectedEpoch && payload && typeof payload === "object" &&
          String(payload.visibility_epoch) !== ctx.expectedEpoch) {
        return handleAppendEpochChange(ctx);
      }
      var err = validateTaskTimelinePayload(payload, ctx.pid, ctx.taskKey, ctx.runVersion, ctx.expectedDetailRev);
      if (err) {
        if (!ctx.append) {
          wipeSensitiveState("服务端返回不兼容的任务详情响应：" + err + "。请升级服务或显式切至旧版原始事件。", {
            severity: "error", showLegacy: true, showLatest: false
          });
          state.projectId = ctx.pid;
        } else {
          showContractBanner("分页校验失败：" + err, { severity: "error", showLegacy: false, showLatest: true });
        }
        setStatus("Incompatible response");
        return null;
      }
      if (ctx.expectedEpoch && String(payload.visibility_epoch) !== ctx.expectedEpoch) {
        wipeSensitiveState("检测到访问权限或可见域变化，已清空原敏感视图并加载新权限视图。", {
          severity: "warn", showLegacy: false, showLatest: false
        });
        state.projectId = ctx.pid;
        state.pinned = Boolean(ctx.pinned);
      }
      mergeTaskPayload(payload, ctx.append);
      setStatus(String(state.spans.length) + " spans");
      return { ok: true, project_id: ctx.pid, payload: payload };
    });
  }

  function loadTaskTimeline(pid, taskKey, runVersion, opts) {
    var options = opts || {};
    var append = Boolean(options.append && state.cursor && pid === state.projectId);
    if (append) abortControllerSafe(state.appendAbortCtrl);
    else if (!options.sharedCtrl || state.abortCtrl !== options.sharedCtrl) {
      abortControllerSafe(state.appendAbortCtrl);
      abortControllerSafe(state.abortCtrl);
    }
    var mySeq = ++state.reqSeq;
    var ctrl = options.sharedCtrl || (typeof AbortController === "function" ? new AbortController() : null);
    if (append) state.appendAbortCtrl = ctrl; else state.abortCtrl = ctrl;
    var ctx = {
      pid: pid, taskKey: taskKey, runVersion: runVersion, mySeq: mySeq, append: append,
      pinned: Boolean(options.pinned),
      expectedDetailRev: append ? state.detailRevision : "",
      expectedEpoch: options.skipEpochCheck ? "" : state.visibilityEpoch
    };
    var query = buildTaskTimelineQuery({
      projectId: pid, taskKey: taskKey, runVersion: runVersion, cursor: append ? state.cursor : ""
    });
    setStatus("Loading task...");
    var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
    if (ctrl) fetchOpts.signal = ctrl.signal;
    return fetch("/api/v1/trace/timeline?" + query, fetchOpts)
      .then(function (resp) { return handleTaskTimelineResponse(resp, ctx); })
      .catch(function (err) {
        if (err && err.name === "AbortError") return null;
        if (mySeq !== state.reqSeq) return null;
        setStatus("Trace load error");
        return null;
      });
  }

  function selectTask(taskKey, runVersion, opts) {
    var options = opts || {};
    var pid = (options.projectId !== undefined && options.projectId !== null)
      ? String(options.projectId) : String(state.projectId || "");
    if (!pid) {
      setStatus("No project selected");
      return Promise.resolve(null);
    }
    var switching = pid !== state.projectId;
    if (switching) {
      wipeSensitiveState("");
      state.projectId = pid;
      renderCompletionStatsNoData("统计加载中", "loading");
    }
    var tk = String(taskKey || "").trim();
    var rv = String(runVersion || "").trim();
    if (!tk || !rv) {
      showContractBanner("任务选择缺少 task_key 或 run_version，已拒绝查询。", {
        severity: "error", showLegacy: false, showLatest: true
      });
      return Promise.resolve(null);
    }
    state.viewMode = "task";
    state.pinned = options.pinned !== undefined ? Boolean(options.pinned) : true;
    state.exportSeq += 1;
    abortControllerSafe(state.exportCtrl);
    state.exportCtrl = null;
    state.selectedTaskKey = tk;
    state.selectedRunVersion = rv;
    invalidateVisibilityProbes();
    state.cursor = null;
    state.hasMore = false;
    state.selectedSpanId = "";
    state.selectedNodeId = "";
    state.selectedEdgeId = "";
    showPinnedUpdateBanner(null);
    updateDriftBanner(false);
    updateLoadMoreBtn();
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    var statsPromise = switching ? loadCompletionStats(pid, ctrl ? ctrl.signal : null) : Promise.resolve(null);
    var detailPromise = loadTaskTimeline(pid, tk, rv, {
      append: false,
      pinned: state.pinned,
      sharedCtrl: ctrl,
      skipEpochCheck: Boolean(options.skipEpochCheck)
    });
    return Promise.all([detailPromise, statsPromise]).then(function (res) { return res[0]; });
  }

  function parseHistoryTimeMs(raw) {
    var txt = String(raw || "").trim();
    if (!txt) return null;
    if (/^\d+$/.test(txt)) {
      var n = Number(txt);
      return isFinite(n) && n >= 0 ? n : NaN;
    }
    var parsed = Date.parse(txt);
    return isFinite(parsed) && parsed >= 0 ? parsed : NaN;
  }

  function loadHistoryTasks(opts) {
    var options = opts || {};
    var pid = String(options.projectId || state.projectId || "");
    if (!pid) return Promise.resolve(null);
    var append = Boolean(options.append && state.tasksCursor);
    var statusEl = byId("trace-history-status");
    var qEl = byId("trace-history-q");
    var fromEl = byId("trace-history-from");
    var toEl = byId("trace-history-to");
    var st = options.status !== undefined ? String(options.status) : (statusEl ? String(statusEl.value || "all") : "all");
    var qText = options.q !== undefined ? String(options.q) : (qEl ? String(qEl.value || "").trim() : "");
    var fromVal = fromEl ? parseHistoryTimeMs(fromEl.value) : null;
    var toVal = toEl ? parseHistoryTimeMs(toEl.value) : null;
    if ((fromVal !== null && isNaN(fromVal)) || (toVal !== null && isNaN(toVal)) ||
        (fromVal !== null && toVal !== null && fromVal > toVal)) {
      showContractBanner("历史任务时间范围非法（需合法时间且开始 <= 结束）。", {
        severity: "warn", showLegacy: false, showLatest: false
      });
      return Promise.resolve(null);
    }
    abortControllerSafe(state.tasksCtrl);
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    state.tasksCtrl = ctrl;
    var mySeq = ++state.tasksSeq;
    var query = buildTasksQuery({
      projectId: pid,
      status: st,
      q: qText,
      fromMs: fromVal !== null ? fromVal : undefined,
      toMs: toVal !== null ? toVal : undefined,
      limit: 20,
      cursor: append ? state.tasksCursor : ""
    });
    var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
    if (ctrl) fetchOpts.signal = ctrl.signal;
    return fetch("/api/v1/trace/tasks?" + query, fetchOpts)
      .then(function (resp) {
        if (mySeq !== state.tasksSeq || state.projectId !== pid) return null;
        if (!resp) return null;
        if (resp.status === 401 || resp.status === 403) {
          wipeSensitiveState("登录态或访问权限不足（HTTP " + resp.status + "），已清空敏感视图。", {
            severity: "error", showLegacy: false, showLatest: false
          });
          return null;
        }
        if (!resp.ok) {
          showContractBanner("历史任务列表加载失败（HTTP " + resp.status + "）。", {
            severity: "error", showLegacy: true, showLatest: false
          });
          return null;
        }
        return resp.json().then(function (payload) {
          if (mySeq !== state.tasksSeq || state.projectId !== pid) return null;
          var err = validateTasksPayload(payload, pid);
          if (err) {
            showContractBanner("历史任务列表契约不兼容：" + err, {
              severity: "error", showLegacy: true, showLatest: false
            });
            return null;
          }
          if (state.visibilityEpoch && String(payload.visibility_epoch) !== state.visibilityEpoch) {
            wipeSensitiveState("历史列表检测到权限域变化，已清空旧视图并重新加载。", {
              severity: "warn", showLegacy: false, showLatest: false
            });
            state.projectId = pid;
            return reload(pid, { append: false });
          }
          state.visibilityEpoch = String(payload.visibility_epoch);
          state.tasksRevision = String(payload.projection_revision);
          var items = Array.isArray(payload.items) ? payload.items : [];
          if (!append) state.taskList = items.slice();
          else {
            var seen = {};
            for (var i = 0; i < state.taskList.length; i++) {
              seen[state.taskList[i].task_key + "|" + state.taskList[i].run_version] = true;
            }
            for (var j = 0; j < items.length; j++) {
              var k = items[j].task_key + "|" + items[j].run_version;
              if (!seen[k]) { state.taskList.push(items[j]); seen[k] = true; }
            }
          }
          var pg = payload.pagination || {};
          state.tasksCursor = pg.next_cursor || null;
          state.tasksHasMore = Boolean(state.tasksCursor && pg.has_more !== false);
          renderHistoryList();
          return payload;
        });
      })
      .catch(function (err) {
        if (err && err.name === "AbortError") return null;
        return null;
      });
  }

  function setViewMode(mode) {
    var next = mode === "legacy" ? "legacy" : "task";
    if (next === state.viewMode) {
      updateModeButtons();
      return;
    }
    var pid = state.projectId;
    wipeSensitiveState("");
    state.projectId = pid;
    state.viewMode = next;
    showContractBanner("");
    renderTaskHeaderAndSummary();
    renderDagSection();
    syncDeepLinkUrl();
  }

  function loadLegacyTimeline(pid, opts) {
    var options = opts || {};
    if (options.recheck) renderCompletionStatsNoData("统计复核中", "loading");
    var myAuthEpoch = state.authEpoch;
    var append = Boolean(options.append && state.cursor && pid === state.projectId);
    var ctrl = options.sharedCtrl || (typeof AbortController === "function" ? new AbortController() : null);
    if (!options.sharedCtrl) {
      if (append) abortControllerSafe(state.appendAbortCtrl);
      else { abortControllerSafe(state.appendAbortCtrl); abortControllerSafe(state.abortCtrl); }
      if (append) state.appendAbortCtrl = ctrl;
      else state.abortCtrl = ctrl;
    }
    var mySeq = ++state.reqSeq;
    var statsPromise = !options.recheck && (options.skipStats || append)
      ? Promise.resolve(null) : loadCompletionStats(pid, ctrl ? ctrl.signal : null);
    var query = buildTraceQuery(append && state.cursor ? { cursor: state.cursor } : null);
    var url = "/api/v1/trace/timeline?" + query;
    setStatus("Loading...");
    var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
    if (ctrl) fetchOpts.signal = ctrl.signal;
    var timelinePromise = fetch(url, fetchOpts)
      .then(function (resp) {
        if (myAuthEpoch !== state.authEpoch || mySeq !== state.reqSeq) return null;
        if (!resp.ok) {
          if (resp.status === 401 || resp.status === 403 || options.recheck) {
            wipeSensitiveState("无权访问或权限复核失败，已清空旧时间线详情。", {
              severity: "warn", showLegacy: false, showLatest: false
            });
            state.viewMode = "legacy";
            state.projectId = pid;
            return null;
          }
          setStatus("Trace load failed (HTTP " + resp.status + ")");
          return null;
        }
        return resp.json().then(function (payload) {
          if (myAuthEpoch !== state.authEpoch || mySeq !== state.reqSeq) return null;
          var drifted = Boolean(payload && payload.pagination && payload.pagination.drifted === true);
          if (append === true && drifted) {
            wipeSensitiveState("游标或权限域已变化，已清空旧时间线并按当前权限重新加载。", {
              severity: "info", showLegacy: false, showLatest: false
            });
            state.viewMode = "legacy";
            state.projectId = pid;
          }
          mergePayload(payload || {}, append && !drifted);
          renderTracks();
          renderInspector(state.selectedSpanId ? state.spansById[state.selectedSpanId] : null);
          setStatus(String(state.spans.length) + " spans");
          return { ok: true, project_id: pid, payload: payload || {} };
        });
      })
      .catch(function (err) {
        if (myAuthEpoch !== state.authEpoch) return null;
        if (mySeq !== state.reqSeq) return null;
        if (options.recheck) {
          wipeSensitiveState("无权访问或权限复核失败，已清空旧时间线详情。", {
            severity: "warn", showLegacy: false, showLatest: false
          });
          state.viewMode = "legacy";
          state.projectId = pid;
          return null;
        }
        if (err && err.name === "AbortError") return null;
        setStatus("Trace load error");
        return null;
      });
    return Promise.all([timelinePromise, statsPromise]).then(function (results) {
      if (options.recheck && myAuthEpoch === state.authEpoch && mySeq === state.reqSeq &&
          !(typeof document !== "undefined" && document.visibilityState === "hidden") &&
          results[0] && results[0].ok === true) {
        state.legacyNeedsRecheck = false;
        setSensitiveMasked(false);
      }
      return results[0];
    });
  }

  function reload(projectId, opts) {
    var myAuthEpoch = state.authEpoch;
    var options = opts || {};
    state.exportSeq += 1;
    abortControllerSafe(state.exportCtrl);
    state.exportCtrl = null;
    var pid = (projectId !== undefined && projectId !== null)
      ? String(projectId)
      : (state.projectId || (byId("trace-timeline-panel") && byId("trace-timeline-panel").getAttribute("data-project-id")) || "");
    var append = Boolean(options.append && state.cursor && pid === state.projectId);
    if (!append) {
      invalidateVisibilityProbes();
      var hadPreviousProject = Boolean(state.projectId);
      var switching = pid !== state.projectId;
      if (switching) {
        var prevMode = state.viewMode;
        wipeSensitiveState("");
        state.viewMode = prevMode;
        state.projectId = pid;
        renderCompletionStatsNoData("统计加载中", "loading");
        if (hadPreviousProject) syncDeepLinkUrl();
      } else {
        state.projectId = pid;
        state.cursor = null;
        state.hasMore = false;
      }
      updateLoadMoreBtn();
    }
    if (!pid) {
      setStatus("No project selected");
      renderTaskHeaderAndSummary();
      renderDagSection();
      renderTracks();
      renderCompletionStatsNoData("未选择项目", "empty");
      return Promise.resolve(null);
    }
    if (myAuthEpoch !== state.authEpoch) return Promise.resolve(null);
    if (state.viewMode === "legacy") {
      if (state.legacyNeedsRecheck && options.recheck !== false) {
        options = Object.assign({}, options, { append: false, recheck: true });
      }
      return loadLegacyTimeline(pid, options);
    }
    if (append) {
      if (!state.selectedTaskKey || !state.selectedRunVersion) return Promise.resolve(null);
      return loadTaskTimeline(pid, state.selectedTaskKey, state.selectedRunVersion, {
        append: true, pinned: state.pinned
      });
    }
    abortControllerSafe(state.appendAbortCtrl);
    abortControllerSafe(state.abortCtrl);
    var sharedCtrl = typeof AbortController === "function" ? new AbortController() : null;
    state.abortCtrl = sharedCtrl;
    var statsPromise = loadCompletionStats(pid, sharedCtrl ? sharedCtrl.signal : null);
    if (!options.skipDeepLink && !state.currentTask) {
      var dl = parseDeepLink(pid);
      if (dl.status === "invalid") {
        showContractBanner(dl.reason, { severity: "error", showLegacy: false, showLatest: true });
        setStatus("Invalid deep link");
        renderTaskHeaderAndSummary();
        return statsPromise.then(function () { return null; });
      }
      if (dl.status === "valid") {
        state.pinned = true;
        state.selectedTaskKey = dl.taskKey;
        state.selectedRunVersion = dl.runVersion;
        var dlPromise = loadTaskTimeline(pid, dl.taskKey, dl.runVersion, {
          append: false, pinned: true, sharedCtrl: sharedCtrl
        });
        return Promise.all([dlPromise, statsPromise]).then(function (r) { return r[0]; });
      }
    }
    if (state.pinned && state.selectedTaskKey && state.selectedRunVersion && !options.followLatest) {
      var pinnedPromise = loadTaskTimeline(pid, state.selectedTaskKey, state.selectedRunVersion, {
        append: false, pinned: true, sharedCtrl: sharedCtrl
      });
      return Promise.all([pinnedPromise, statsPromise]).then(function (r) { return r[0]; });
    }
    return loadLatestTasks(pid, sharedCtrl, statsPromise, options);
  }

  function handleLatestTasksPayload(pid, sharedCtrl, mySeq, payload) {
    if (mySeq !== state.reqSeq || state.projectId !== pid || state.viewMode !== "task") return null;
    var vErr = validateTasksPayload(payload, pid);
    if (vErr) {
      wipeSensitiveState("服务端返回不兼容的任务列表响应：" + vErr + "。请升级服务或显式切至旧版原始事件。", {
        severity: "error", showLegacy: true, showLatest: false
      });
      state.projectId = pid;
      setStatus("Incompatible response");
      return null;
    }
    if (state.visibilityEpoch && String(payload.visibility_epoch) !== state.visibilityEpoch) {
      wipeSensitiveState("检测到访问范围变化，已清空原敏感视图并按新权限重载。", {
        severity: "warn", showLegacy: false, showLatest: false
      });
      state.projectId = pid;
    }
    state.visibilityEpoch = String(payload.visibility_epoch);
    state.tasksRevision = String(payload.projection_revision);
    var items = Array.isArray(payload.items) ? payload.items : [];
    if (items.length === 0) {
      state.currentTask = null;
      state.selectedTaskKey = "";
      state.selectedRunVersion = "";
      state.spans = [];
      state.spansById = {};
      state.tracks = [];
      state.flows = [];
      rebuildDagIndex({});
      showContractBanner("");
      renderTaskHeaderAndSummary();
      renderDagSection();
      renderTracks();
      renderInspector(null);
      armForegroundRecheck();
      var canvas = byId("trace-tracks-canvas");
      if (canvas) {
        canvas.innerHTML = '<div class="trace-empty-state">暂无已确认成功的任务运行。可打开「历史任务」查看失败/取消/进行中任务，或切换「旧版原始事件」。</div>';
      }
      setStatus("No succeeded tasks");
      return { ok: true, project_id: pid, payload: payload };
    }
    var latest = items[0];
    state.latestSuccessBaseline = taskBaselineKey(latest);
    state.pinned = false;
    state.selectedTaskKey = String(latest.task_key);
    state.selectedRunVersion = String(latest.run_version);
    return loadTaskTimeline(pid, latest.task_key, latest.run_version, {
      append: false, pinned: false, sharedCtrl: sharedCtrl
    });
  }

  function loadLatestTasks(pid, sharedCtrl, statsPromise, options) {
    var mySeq = ++state.reqSeq;
    var q = buildTasksQuery({ projectId: pid, status: "succeeded", limit: 1 });
    setStatus("Loading latest task...");
    var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
    if (sharedCtrl) fetchOpts.signal = sharedCtrl.signal;
    var latestPromise = fetch("/api/v1/trace/tasks?" + q, fetchOpts)
      .then(function (resp) {
        if (mySeq !== state.reqSeq || state.projectId !== pid || state.viewMode !== "task") return null;
        if (!resp) {
          setStatus("Trace load failed");
          return null;
        }
        if (resp.status === 401 || resp.status === 403) {
          wipeSensitiveState("登录态或访问权限不足（HTTP " + resp.status + "），已清空敏感视图。", {
            severity: "error", showLegacy: false, showLatest: false
          });
          setStatus("Unauthorized (HTTP " + resp.status + ")");
          return null;
        }
        if (resp.status === 404) {
          return safeReadErrorCode(resp).then(function (code) {
            if (mySeq !== state.reqSeq || state.projectId !== pid) return null;
            if (code === "trace_task_not_found") {
              wipeSensitiveState("该项目不可见或未找到任务记录（404 trace_task_not_found）。", {
                severity: "warn", showLegacy: false, showLatest: false
              });
            } else {
              showContractBanner("当前服务未启用任务级 Trace 路由（HTTP 404），请升级或显式点击「旧版原始事件」查看。", {
                severity: "warn", showLegacy: true, showLatest: false
              });
            }
            setStatus("Tasks route unavailable (HTTP 404)");
            return null;
          });
        }
        if (!resp.ok) {
          showContractBanner("最新任务查询失败（HTTP " + resp.status + "）。", {
            severity: "error", showLegacy: true, showLatest: false
          });
          setStatus("Trace load failed (HTTP " + resp.status + ")");
          return null;
        }
        return resp.json().then(function (payload) {
          return handleLatestTasksPayload(pid, sharedCtrl, mySeq, payload);
        });
      })
      .catch(function (err) {
        if (err && err.name === "AbortError") return null;
        if (mySeq !== state.reqSeq) return null;
        setStatus("Trace load error");
        return null;
      });
    return Promise.all([latestPromise, statsPromise]).then(function (results) {
      return results[0];
    });
  }

  function exportJson(projectIdOverride) {
    var pid = (projectIdOverride !== undefined && projectIdOverride !== null)
      ? String(projectIdOverride)
      : (state.projectId || (byId("trace-timeline-panel") && byId("trace-timeline-panel").getAttribute("data-project-id")) || "");
    if (!pid) {
      setStatus("Select a project before exporting");
      return Promise.resolve(null);
    }
    if (isTaskSourceSelectionEmpty()) {
      updateExportButtonState();
      setStatus("至少选择一个来源后再导出，已取消选中全部来源。");
      return Promise.resolve(null);
    }
    if (state.viewMode !== "task") {
      return exportLegacyJson(pid);
    }
    return exportTaskJson(pid);
  }

  function exportLegacyJson(pid) {
    if (state.sensitiveMasked || state.legacyNeedsRecheck) {
      setStatus("请先完成权限复核再导出。");
      return Promise.resolve(null);
    }
    abortControllerSafe(state.exportCtrl);
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    state.exportCtrl = ctrl;
    var myExpSeq = ++state.exportSeq;
    var myAuthEpoch = state.authEpoch;
    var legacyUrl = "/api/v1/trace/export?" + buildTraceQuery({
      projectId: pid, includePagination: false
    });
    var legacyFile = "coop-trace-" + sanitizeFilenamePart(pid) + ".json";
    function isCurrent() {
      return myAuthEpoch === state.authEpoch && myExpSeq === state.exportSeq &&
        pid === state.projectId && state.viewMode !== "task" &&
        !state.sensitiveMasked && !state.legacyNeedsRecheck;
    }
    var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
    if (ctrl) fetchOpts.signal = ctrl.signal;
    setStatus("Exporting...");
    return fetch(legacyUrl, fetchOpts).then(function (resp) {
      if (!isCurrent()) return null;
      if (!resp.ok) {
        if (resp.status === 401 || resp.status === 403) {
          wipeSensitiveState("无权导出或身份已失效，已清空旧时间线详情。", {
            severity: "warn", showLegacy: false, showLatest: false
          });
          state.viewMode = "legacy";
          state.projectId = pid;
        } else if (resp.status === 413) {
          setStatus("导出范围超过上限（HTTP 413），请缩小来源过滤或按任务导出。");
        } else setStatus("Export failed (HTTP " + resp.status + ")");
        return null;
      }
      return resp.blob().then(function (blob) {
        if (!isCurrent()) return null;
        var objUrl = URL.createObjectURL(blob);
        var link = document.createElement("a");
        link.href = objUrl;
        link.download = legacyFile;
        document.body.appendChild(link);
        if (!isCurrent()) {
          link.remove();
          URL.revokeObjectURL(objUrl);
          return null;
        }
        link.click();
        link.remove();
        setTimeout(function () { URL.revokeObjectURL(objUrl); }, 1000);
        setStatus("Exported " + legacyFile);
        return legacyFile;
      });
    }).catch(function (err) {
      if ((err && err.name === "AbortError") || !isCurrent()) return null;
      setStatus("Export error");
      return null;
    }).finally(function () {
      if (state.exportCtrl === ctrl) state.exportCtrl = null;
    });
  }

  function isExportSelectionCurrent(expected, pid, myExpSeq) {
    if (myExpSeq !== state.exportSeq || state.projectId !== pid || state.viewMode !== "task") return false;
    if (state.sensitiveMasked) return false;
    if (expected && typeof expected === "object") {
      if (expected.task_key !== state.selectedTaskKey) return false;
      if (expected.run_version !== state.selectedRunVersion) return false;
      if (expected.projection_revision !== state.detailRevision) return false;
      if (expected.visibility_epoch !== state.visibilityEpoch) return false;
    }
    return true;
  }

  function downloadTaskExportPayload(payload, expected, pid, myExpSeq, filename) {
    if (!isExportSelectionCurrent(expected, pid, myExpSeq)) return null;
    var err = validateTaskExportPayload(payload, expected);
    if (err) {
      showContractBanner(err, { severity: "error", showLegacy: false, showLatest: false });
      setStatus("Export rejected");
      return null;
    }
    if (expected.visibility_epoch && String(payload.visibility_epoch) !== expected.visibility_epoch) {
      wipeSensitiveState("导出响应可见域已变化，已中止下载并清空原敏感视图。", {
        severity: "warn", showLegacy: false, showLatest: false
      });
      state.projectId = pid;
      reload(pid, { append: false });
      return null;
    }
    var jsonText = JSON.stringify(payload, null, 2);
    var blob = typeof Blob === "function"
      ? new Blob([jsonText], { type: "application/json" })
      : { size: jsonText.length, type: "application/json" };
    var objUrl = URL.createObjectURL(blob);
    var link = document.createElement("a");
    link.href = objUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(objUrl); }, 1000);
    setStatus("Exported " + filename);
    return filename;
  }

  function exportTaskJson(pid) {
    if (isTaskSourceSelectionEmpty()) {
      updateExportButtonState();
      setStatus("至少选择一个来源后再导出，已取消选中全部来源。");
      return Promise.resolve(null);
    }
    if (!state.selectedTaskKey || !state.selectedRunVersion || !state.detailRevision) {
      setStatus("Select a task before exporting");
      return Promise.resolve(null);
    }
    abortControllerSafe(state.exportCtrl);
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    state.exportCtrl = ctrl;
    var myExpSeq = ++state.exportSeq;
    var expected = {
      project_id: pid, task_key: state.selectedTaskKey, run_version: state.selectedRunVersion,
      projection_revision: state.detailRevision, order: state.taskOrder || "latest",
      sources: taskSourceSelection(), visibility_epoch: state.visibilityEpoch
    };
    var url = "/api/v1/trace/export?" + buildTaskExportQuery({
      projectId: pid, taskKey: expected.task_key, runVersion: expected.run_version,
      projectionRevision: expected.projection_revision, order: expected.order
    });
    var filename = "coop-trace-" + sanitizeFilenamePart(pid) + "-" +
      sanitizeFilenamePart(expected.task_key) + "-" + sanitizeFilenamePart(expected.run_version) + ".json";
    setStatus("Exporting task...");
    var fetchOpts = { method: "GET", headers: buildAuthHeaders() };
    if (ctrl) fetchOpts.signal = ctrl.signal;
    return fetch(url, fetchOpts).then(function (resp) {
      if (!isExportSelectionCurrent(null, pid, myExpSeq)) return null;
      if (!resp) return null;
      if (resp.status === 401 || resp.status === 403) {
        wipeSensitiveState("导出鉴权失败（HTTP " + resp.status + "），已清空敏感视图。", {
          severity: "error", showLegacy: false, showLatest: false
        });
        setStatus("Export unauthorized (HTTP " + resp.status + ")");
        return null;
      }
      if (resp.status === 404) {
        wipeSensitiveState("导出目标任务已不可见（404），已清空原敏感视图。", {
          severity: "warn", showLegacy: false, showLatest: true
        });
        setStatus("Export task not found (HTTP 404)");
        return null;
      }
      if (resp.status === 409) {
        return verifyDriftVisibility(pid, expected.task_key, expected.run_version).then(function () { return null; });
      }
      if (!resp.ok) {
        showContractBanner("导出失败（HTTP " + resp.status + "）。", {
          severity: "error", showLegacy: false, showLatest: false
        });
        setStatus("Export failed (HTTP " + resp.status + ")");
        return null;
      }
      return resp.json().then(function (payload) {
        return downloadTaskExportPayload(payload, expected, pid, myExpSeq, filename);
      });
    }).catch(function (err) {
      if (err && err.name === "AbortError") return null;
      setStatus("Export error");
      return null;
    });
  }

  function setZoom(nextZoom) {
    state.zoom = Math.max(0.5, Math.min(8, nextZoom));
    var resetBtn = byId("trace-zoom-reset");
    if (resetBtn) resetBtn.textContent = Math.round(state.zoom * 100) + "%";
    renderTracks();
  }

  var resizeObserver = null;

  function onCanvasResize() {
    var canvas = byId("trace-tracks-canvas");
    if (!canvas || state.spans.length <= 0) return;
    syncRenderedBarDensities(canvas);
    var gutterPx = traceGutterPx();
    var laneWidthPx = Math.max(320, Math.round(unzoomedLaneWidthPx(canvas) * Math.max(1, state.zoom)));
    if (Math.abs(laneWidthPx - state.lastLaneWidthPx) < 2 && gutterPx === state.lastGutterPx) return;
    renderTracks();
  }

  function attachCanvasResizeObserver(canvas) {
    if (!canvas || resizeObserver) return;
    var RO = typeof window !== "undefined" ? window.ResizeObserver : null;
    if (typeof RO !== "function") return;
    try {
      resizeObserver = new RO(function () { onCanvasResize(); });
      resizeObserver.observe(canvas);
    } catch (_err) {
      resizeObserver = null;
    }
  }

  function onShellProjectChanged(evt) {
    var detail = evt && evt.detail && typeof evt.detail === "object" ? evt.detail : {};
    var pid = detail.project_id !== undefined && detail.project_id !== null
      ? String(detail.project_id).trim() : "";
    if (pid) latestShellProjectId = pid;
    state.jumpSeq += 1;
  }

  function onSwitcherProjectChanged() {
    var switcher = byId("project-switcher");
    var pid = switcher && switcher.value ? String(switcher.value).trim() : "";
    if (pid) latestShellProjectId = pid;
    state.jumpSeq += 1;
  }

  function onShellNavigationChanged(evt) {
    var detail = evt && evt.detail && typeof evt.detail === "object" ? evt.detail : {};
    var rawTab = detail.tab_id !== undefined && detail.tab_id !== null
      ? detail.tab_id : detail.tab;
    var rawFlow = detail.flow_view !== undefined && detail.flow_view !== null
      ? detail.flow_view : detail.flowView;
    var tabId = rawTab !== undefined && rawTab !== null ? String(rawTab).trim() : "";
    var flowView = rawFlow !== undefined && rawFlow !== null ? String(rawFlow).trim() : "";
    // resize -> reconcileTabs -> coop:tab-activated(view-swimlane) keeps the
    // current Trace view; only invalidate when actually leaving it.
    if (tabId && tabId !== "view-swimlane") {
      state.jumpSeq += 1;
      return;
    }
    if (flowView && flowView !== "trace") state.jumpSeq += 1;
  }

  function onFlowSubtabClick(evt) {
    if (state.ignoreFlowClick) return;
    var target = evt && evt.target ? evt.target : null;
    var tab = target && typeof target.closest === "function" ? target.closest(".flow-subtab") : null;
    if (tab) state.jumpSeq += 1;
  }

  function bindJumpInvalidationEvents() {
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("coop:project-changed", onShellProjectChanged);
      window.addEventListener("coop:tab-activated", onShellNavigationChanged);
    }
    var switcher = byId("project-switcher");
    if (switcher && typeof switcher.addEventListener === "function") {
      switcher.addEventListener("change", onSwitcherProjectChanged);
    }
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("click", onFlowSubtabClick);
    }
  }

  function bindSpanSelectionEvents(canvas, untimedStrip, tableWrap) {
    if (canvas) {
      canvas.addEventListener("click", function (evt) {
        var grpToggle = evt.target && evt.target.closest ? evt.target.closest("[data-group-toggle]") : null;
        if (grpToggle) {
          var gk = grpToggle.getAttribute("data-group-toggle") || "";
          if (gk) {
            state.collapsedGroups[gk] = !state.collapsedGroups[gk];
            renderTracks();
          }
          return;
        }
        var target = evt.target && evt.target.closest ? evt.target.closest(".trace-bar") : null;
        if (!target && evt.target && evt.target.closest) {
          target = evt.target.closest(".trace-ext-label");
        }
        if (!target) return;
        var sid = target.getAttribute("data-span-id") || "";
        selectSpan(state.selectedSpanId === sid ? "" : sid);
      });
    }
    if (untimedStrip) {
      untimedStrip.addEventListener("click", function (evt) {
        var chip = evt.target && evt.target.closest ? evt.target.closest(".trace-untimed-chip") : null;
        if (!chip) return;
        var sid = chip.getAttribute("data-span-id") || "";
        selectSpan(state.selectedSpanId === sid ? "" : sid);
      });
    }
    if (tableWrap) {
      tableWrap.addEventListener("click", function (evt) {
        var row = evt.target && evt.target.closest ? evt.target.closest(".trace-span-row") : null;
        if (!row) return;
        var sid = row.getAttribute("data-span-id") || "";
        selectSpan(state.selectedSpanId === sid ? "" : sid);
      });
    }
  }

  function releaseClientResources() {
    stopForegroundRecheck();
    abortControllerSafe(state.abortCtrl);
    abortControllerSafe(state.appendAbortCtrl);
    abortControllerSafe(state.tasksCtrl);
    abortControllerSafe(state.probeCtrl);
    abortControllerSafe(state.exportCtrl);
    if (typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("resize", onCanvasResize);
      window.removeEventListener("coop:project-changed", onShellProjectChanged);
      window.removeEventListener("coop:tab-activated", onShellNavigationChanged);
      window.removeEventListener("coop:auth-changed", onAuthOrStorageChanged);
      window.removeEventListener("coop:logout", onAuthOrStorageChanged);
      window.removeEventListener("coop:paired", onAuthOrStorageChanged);
      window.removeEventListener("coop:devices-changed", onAuthOrStorageChanged);
      window.removeEventListener("storage", onAuthOrStorageChanged);
    }
    var switcher = byId("project-switcher");
    if (switcher && typeof switcher.removeEventListener === "function") {
      switcher.removeEventListener("change", onSwitcherProjectChanged);
    }
    if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
      document.removeEventListener("click", onFlowSubtabClick);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    }
    if (resizeObserver && typeof resizeObserver.disconnect === "function") {
      try {
        resizeObserver.disconnect();
      } catch (_err) {
        /* ignore observer teardown failures */
      }
    }
    resizeObserver = null;
  }

  function bindHistoryEvents() {
    var histToggle = byId("trace-history-toggle");
    var histDrawer = byId("trace-history-drawer");
    var histQuery = byId("trace-history-q");
    var histApply = byId("trace-history-apply");
    var histReset = byId("trace-history-reset");
    var histList = byId("trace-history-list");
    var histMore = byId("trace-history-load-more");
    if (histToggle && histDrawer) {
      histToggle.addEventListener("click", function () {
        var open = Boolean(histDrawer.hidden);
        histDrawer.hidden = !open;
        histToggle.setAttribute("aria-expanded", String(open));
        if (open) loadHistoryTasks({ append: false });
      });
    }
    if (histQuery) {
      histQuery.addEventListener("keydown", function (evt) {
        if (evt && evt.key === "Enter") {
          if (typeof evt.preventDefault === "function") evt.preventDefault();
          loadHistoryTasks({ append: false });
        }
      });
    }
    if (histApply) histApply.addEventListener("click", function () { loadHistoryTasks({ append: false }); });
    if (histReset) {
      histReset.addEventListener("click", function () {
        var stEl = byId("trace-history-status");
        var qEl = byId("trace-history-q");
        var fEl = byId("trace-history-from");
        var tEl = byId("trace-history-to");
        if (stEl) stEl.value = "all";
        if (qEl) qEl.value = "";
        if (fEl) fEl.value = "";
        if (tEl) tEl.value = "";
        loadHistoryTasks({ append: false });
      });
    }
    if (histMore) histMore.addEventListener("click", function () { loadHistoryTasks({ append: true }); });
    if (histList) {
      histList.addEventListener("click", function (evt) {
        var item = evt.target && evt.target.closest ? evt.target.closest(".trace-history-item") : null;
        if (!item) return;
        var tk = item.getAttribute("data-task-key") || "";
        var rv = item.getAttribute("data-run-version") || "";
        if (histDrawer) histDrawer.hidden = true;
        if (histToggle) histToggle.setAttribute("aria-expanded", "false");
        selectTask(tk, rv, { projectId: state.projectId, pinned: true });
      });
    }
  }

  function bindDagEvents() {
    var dagToggle = byId("trace-dag-toggle");
    var dagModeG = byId("trace-dag-mode-graph");
    var dagModeL = byId("trace-dag-mode-list");
    var dagWrap = byId("trace-dag-graph-wrap");
    var dagList = byId("trace-dag-mobile-list");
    var inspector = byId("trace-span-inspector");
    if (dagToggle) {
      dagToggle.addEventListener("click", function () {
        state.dagCollapsed = !state.dagCollapsed;
        renderDagSection();
      });
    }
    if (dagModeG) {
      dagModeG.addEventListener("click", function () {
        state.dagDisplayMode = "graph";
        renderDagSection();
      });
    }
    if (dagModeL) {
      dagModeL.addEventListener("click", function () {
        state.dagDisplayMode = "list";
        renderDagSection();
      });
    }
    if (dagWrap) {
      dagWrap.addEventListener("click", function (evt) {
        var nBtn = evt.target && evt.target.closest ? evt.target.closest(".trace-dag-node") : null;
        if (nBtn) {
          var nid = nBtn.getAttribute("data-node-id") || "";
          selectDagNode(state.selectedNodeId === nid ? "" : nid);
          return;
        }
        var eEl = evt.target && evt.target.closest ? evt.target.closest("[data-edge-id]") : null;
        if (eEl) {
          var eid = eEl.getAttribute("data-edge-id") || "";
          selectDagEdge(state.selectedEdgeId === eid ? "" : eid);
        }
      });
    }
    if (dagList) {
      dagList.addEventListener("click", function (evt) {
        var cBtn = evt.target && evt.target.closest ? evt.target.closest("[data-node-id]") : null;
        if (cBtn) selectDagNode(cBtn.getAttribute("data-node-id") || "");
      });
    }
    if (inspector) {
      inspector.addEventListener("click", function (evt) {
        var locBtn = evt.target && evt.target.closest ? evt.target.closest("#trace-locate-offpage-btn") : null;
        if (locBtn) {
          var targetNodeId = locBtn.getAttribute("data-node-id") || state.selectedNodeId;
          if (state.hasMore && state.cursor) {
            reload(state.projectId, { append: true }).then(function () {
              if (targetNodeId) selectDagNode(targetNodeId);
            });
          }
          return;
        }
        var clrBtn = evt.target && evt.target.closest ? evt.target.closest("#trace-clear-source-filter-btn") : null;
        if (clrBtn) {
          var rootEl = byId("trace-timeline-panel");
          var boxes = rootEl && rootEl.querySelectorAll ? rootEl.querySelectorAll(".trace-source-filter") : [];
          for (var i = 0; i < boxes.length; i++) {
            boxes[i].checked = true;
            var s = boxes[i].getAttribute("data-source") || boxes[i].value;
            if (s) state.enabledSources[s] = true;
          }
          updateExportButtonState();
          reload(state.projectId, { append: false });
          return;
        }
        var depBtn = evt.target && evt.target.closest ? evt.target.closest("[data-node-id]") : null;
        if (depBtn) selectDagNode(depBtn.getAttribute("data-node-id") || "");
      });
    }
  }

  function bindBannerEvents() {
    var pinJumpBtn = byId("trace-return-latest-btn");
    var pinDismissBtn = byId("trace-dismiss-update-btn");
    var banRetry = byId("trace-banner-retry-btn");
    var banLatest = byId("trace-banner-latest-btn");
    var banLegacy = byId("trace-banner-legacy-btn");
    var maskBtn = byId("trace-mask-recheck-btn");
    if (pinJumpBtn) {
      pinJumpBtn.addEventListener("click", function () {
        state.pinned = false;
        showPinnedUpdateBanner(null);
        syncDeepLinkUrl();
        reload(state.projectId, { append: false, followLatest: true, skipDeepLink: true });
      });
    }
    if (pinDismissBtn) {
      pinDismissBtn.addEventListener("click", function () { showPinnedUpdateBanner(null); });
    }
    if (banRetry) banRetry.addEventListener("click", function () { reload(state.projectId, { append: false }); });
    if (banLatest) {
      banLatest.addEventListener("click", function () {
        state.viewMode = "task";
        state.pinned = false;
        state.selectedTaskKey = "";
        state.selectedRunVersion = "";
        showContractBanner("");
        syncDeepLinkUrl();
        reload(state.projectId, { append: false, followLatest: true, skipDeepLink: true });
      });
    }
    if (banLegacy) {
      banLegacy.addEventListener("click", function () {
        setViewMode("legacy");
        reload(state.projectId, { append: false, skipDeepLink: true });
      });
    }
    if (maskBtn) {
      maskBtn.addEventListener("click", function () { checkVisibilityAndFreshness("manual"); });
    }
  }

  function bindTaskAndDagEvents() {
    var followBtn = byId("trace-mode-follow");
    var copyLinkBtn = byId("trace-copy-link-btn");
    var legacyBtn = byId("trace-open-legacy-btn");
    var groupSel = byId("trace-group-mode");
    if (followBtn) {
      followBtn.addEventListener("click", function () {
        state.viewMode = "task";
        state.pinned = false;
        showPinnedUpdateBanner(null);
        syncDeepLinkUrl();
        reload(state.projectId, { append: false, followLatest: true, skipDeepLink: true });
      });
    }
    bindHistoryEvents();
    if (copyLinkBtn) {
      copyLinkBtn.addEventListener("click", function () {
        state.pinned = true;
        syncDeepLinkUrl();
        var href = (typeof window !== "undefined" && window.location) ? String(window.location.href || "") : "";
        if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function" && href) {
          navigator.clipboard.writeText(href).catch(function () {});
        }
        setStatus("已复制任务链接");
      });
    }
    if (legacyBtn) {
      legacyBtn.addEventListener("click", function () {
        setViewMode(state.viewMode === "task" ? "legacy" : "task");
        reload(state.projectId, { append: false, skipDeepLink: true });
      });
    }
    if (groupSel) {
      groupSel.addEventListener("change", function () {
        state.groupMode = String(groupSel.value || "wp") === "track" ? "track" : "wp";
        renderTracks();
        updateModeButtons();
      });
    }
    bindDagEvents();
    bindBannerEvents();
  }

  function bindEvents() {
    var root = byId("trace-timeline-panel");
    if (!root || root.getAttribute("data-trace-bound") === "1") return;
    root.setAttribute("data-trace-bound", "1");
    var checkboxes = root.querySelectorAll(".trace-source-filter");
    for (var i = 0; i < checkboxes.length; i++) {
      checkboxes[i].addEventListener("change", function (evt) {
        if (state.isViewerMode) return;
        var target = evt && evt.target ? evt.target : null;
        if (!target) return;
        var src = target.getAttribute("data-source") || target.value;
        if (SOURCES.indexOf(src) === -1) return;
        state.enabledSources[src] = Boolean(target.checked);
        state.cursor = null;
        state.hasMore = false;
        updateLoadMoreBtn();
        updateExportButtonState();
        renderTracks();
        reload(state.projectId, { append: false });
      });
    }
    var orderSelect = byId("trace-order-select");
    if (orderSelect) {
      orderSelect.value = state.order || "latest";
      orderSelect.addEventListener("change", function () {
        var nextOrder = String(orderSelect.value || "latest");
        state.order = nextOrder === "asc" ? "asc" : "latest";
        state.taskOrder = state.order;
        state.cursor = null;
        state.hasMore = false;
        updateLoadMoreBtn();
        reload(state.projectId, { append: false });
      });
    }
    var layoutSelect = byId("trace-layout-mode");
    if (layoutSelect) {
      layoutSelect.addEventListener("change", function () {
        state.layoutMode = String(layoutSelect.value || "timeline") === "compact"
          ? "compact" : "timeline";
        var canvasEl = byId("trace-tracks-canvas");
        if (canvasEl) canvasEl.scrollLeft = 0;
        renderTracks();
      });
    }
    var zoomOut = byId("trace-zoom-out");
    var zoomReset = byId("trace-zoom-reset");
    var zoomIn = byId("trace-zoom-in");
    var refreshBtn = byId("trace-refresh");
    var loadMoreBtn = byId("trace-load-more");
    var exportBtn = byId("trace-export-btn");
    var driftBtn = byId("trace-drift-reload-btn");
    var canvas = byId("trace-tracks-canvas");
    var untimedStrip = byId("trace-untimed-strip");
    var tableWrap = byId("trace-span-table-wrap");
    if (zoomOut) zoomOut.addEventListener("click", function () { setZoom(state.zoom / 1.5); });
    if (zoomReset) zoomReset.addEventListener("click", function () { setZoom(1); });
    if (zoomIn) zoomIn.addEventListener("click", function () { setZoom(state.zoom * 1.5); });
    if (refreshBtn) refreshBtn.addEventListener("click", function () { reload(state.projectId, { append: false }); });
    if (loadMoreBtn) loadMoreBtn.addEventListener("click", function () { reload(state.projectId, { append: true }); });
    if (exportBtn) exportBtn.addEventListener("click", function () { exportJson(state.projectId); });
    updateExportButtonState();
    if (driftBtn) driftBtn.addEventListener("click", function () { reload(state.projectId, { append: false }); });
    bindSpanSelectionEvents(canvas, untimedStrip, tableWrap);
    bindTaskAndDagEvents();
    bindJumpInvalidationEvents();
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("coop:telemetry-updated", onTraceLiveEvent);
      window.addEventListener("coop:turns-updated", onTraceLiveEvent);
      window.addEventListener("coop:config-applied", onTraceLiveEvent);
      window.addEventListener("coop:auth-changed", onAuthOrStorageChanged);
      window.addEventListener("coop:logout", onAuthOrStorageChanged);
      window.addEventListener("coop:paired", onAuthOrStorageChanged);
      window.addEventListener("coop:devices-changed", onAuthOrStorageChanged);
      window.addEventListener("storage", onAuthOrStorageChanged);
      window.addEventListener("resize", onCanvasResize);
      if (window.__coopCore && typeof window.__coopCore.registerCleanup === "function") {
        window.__coopCore.registerCleanup(releaseClientResources);
      } else {
        window.addEventListener("pagehide", releaseClientResources);
      }
    }
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }
    attachCanvasResizeObserver(canvas);
  }

  window.__coopTraceUI = {
    reload: reload,
    exportJson: exportJson,
    buildTraceQuery: buildTraceQuery,
    buildTasksQuery: buildTasksQuery,
    buildTaskTimelineQuery: buildTaskTimelineQuery,
    buildTaskExportQuery: buildTaskExportQuery,
    loadCompletionStats: loadCompletionStats,
    renderCompletionStats: renderCompletionStats,
    formatDuration: formatDuration,
    formatCompactTokens: formatCompactTokens,
    formatCreditMultiplier: formatCreditMultiplier,
    formatCostEstimate: formatCostEstimate,
    normalizeFourStateCostCounts: normalizeFourStateCostCounts,
    formatFourStateCostSummary: formatFourStateCostSummary,
    matchesRequestedProject: matchesRequestedProject,
    selectTask: selectTask,
    selectDagNode: selectDagNode,
    selectDagEdge: selectDagEdge,
    setViewMode: setViewMode,
    loadHistoryTasks: loadHistoryTasks,
    checkVisibilityAndFreshness: checkVisibilityAndFreshness,
    computeDagLayout: computeDagLayout,
    effectiveGroupMode: effectiveGroupMode,
    computeBarDensity: computeBarDensity,
    computeCompactLayout: computeCompactLayout,
    formatExecutionAndVerdict: formatExecutionAndVerdict,
    normalizeStatus: normalizeStatus,
    renderSpanTable: renderSpanTable,
    renderInspectorTaskContext: renderInspectorTaskContext,
    jumpToPlanReview: jumpToPlanReview,
    refreshBarDensities: renderTracks,
    unzoomedLaneWidthPx: unzoomedLaneWidthPx,
    traceGutterPx: traceGutterPx,
    poolAndModelText: poolAndModelText,
    barTitle: barTitle,
    buildSpanTooltip: buildSpanTooltip,
    extLabelPlacement: extLabelPlacement,
    packTrackSpans: packTrackSpans
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();"""


def _render_source_filters_html() -> str:
    """Render the source filter checkbox chips for all canonical trace sources."""
    chips = []
    for source in TRACE_SOURCES:
        safe = html.escape(source, quote=True)
        chips.append(
            f'      <label class="trace-filter-chip">'
            f'<input type="checkbox" class="trace-source-filter" data-source="{safe}" value="{safe}" checked>'
            f'<span>{safe}</span></label>'
        )
    return "\n".join(chips)


def _render_evidence_placeholders_html() -> str:
    """Render the 4-column s5_evidence badge placeholders for the inspector."""
    badges = []
    for key in S5_EVIDENCE_KEYS:
        safe = html.escape(key, quote=True)
        badges.append(
            f'          <div class="trace-evidence-badge is-unknown" data-evidence="{safe}">'
            f'<span class="trace-evidence-key">{safe}</span>'
            f'<span class="trace-evidence-val">unknown</span></div>'
        )
    return "\n".join(badges)


def render_trace_timeline_pane_html() -> str:
    """Return the HTML fragment for the #trace-timeline-panel workspace pane."""
    return "\n".join(
        (
            _TRACE_PANEL_HEAD_HTML,
            _render_source_filters_html(),
            _TRACE_PANEL_CONTROLS_HTML,
            _render_evidence_placeholders_html(),
            _TRACE_PANEL_TAIL_HTML,
        )
    )


def get_trace_timeline_client_js() -> str:
    """Return the self-contained client JS IIFE for window.__coopTraceUI."""
    return _TRACE_CLIENT_JS
