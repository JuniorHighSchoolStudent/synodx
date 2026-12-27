"""配置中心单列卡片布局：样式与面板 HTML。"""

from .dashboard_plugins_ui import (
    get_plugins_ui_css,
    render_bootstrap_eval_card_html,
    render_gc_and_cost_card_html,
    render_plugins_card_html,
    render_remote_import_card_html,
)
from .dashboard_scheduler_app_ui import render_scheduler_app_card_html

_CSS = """\
.cfg-stack { max-width: 1180px; margin: 0 auto; display: grid; gap: 18px; min-width: 0; }
.cfg-card { background: var(--panel); border: 1px solid var(--line); border-radius: 16px; padding: 20px; min-width: 0; box-shadow: var(--shadow); }
.cfg-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; padding-bottom: 12px; border-bottom: 1px solid color-mix(in srgb, var(--line) 75%, transparent); }
.cfg-card h2 { margin: 0; font-size: 16px; letter-spacing: -0.01em; }
.cfg-head .muted { display: block; margin: 2px 0 0; font-size: 13px; }
.cfg-actions { min-height: 40px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.cfg-stack button { min-height: 36px; padding: 8px 12px; border: 1px solid var(--line); border-radius: 8px; background: var(--panel-2); color: var(--ink); }
.cfg-stack .btn-save-apply { background: var(--primary-bg); color: var(--on-primary); border-color: transparent; } .cfg-stack .btn-save-apply:hover { background: var(--primary-hover); }
.cfg-stack :focus-visible, .switch input:focus-visible + span { outline: 3px solid var(--accent); outline-offset: 2px; }
.cfg-stack [id] { scroll-margin-top: 72px; } .cfg-stack > :target { border-color: var(--accent); } .cfg-stack button:disabled { opacity: 0.5; }
.cfg-card > summary { list-style: none; cursor: pointer; } .cfg-card > summary::-webkit-details-marker { display: none; }
.cfg-fold > span:first-child { flex: 1; min-width: 0; }
.cfg-fold::after { content: ""; width: 8px; height: 8px; margin-top: 6px; flex: none; border-right: 2px solid var(--muted); border-bottom: 2px solid var(--muted); transform: rotate(45deg); }
details[open] > summary .cfg-fold::after { transform: rotate(-135deg); margin-top: 10px; }
/* Default-collapsed drawer cards use canonical light/dark tokens only. */
details.cfg-card { background: var(--surface); border: 1px solid var(--border); color: var(--ink); }
details.cfg-card > summary { color: var(--ink); }
details.cfg-card > summary .muted { color: var(--muted); }
details.cfg-card > .cfg-body { background: var(--surface-subtle); border-radius: 10px; }
.sched-advanced-fold .cfg-head h2 { color: var(--ink); }
#cfg-kpi-summary .kpi-grid { padding: 0; }
.cfg-body { margin-top: 14px; display: grid; gap: 12px; }
.cfg-form { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.cfg-form label, label.stack { display: grid; gap: 4px; color: var(--muted); font-size: 12px; min-width: 0; }
.cfg-form input, .cfg-form select, .cfg-form textarea, label.stack textarea, .pool-manual input { width: 100%; max-width: 100%; }
.inline { display: flex; align-items: center; gap: 8px; min-width: 0; }
/* Scheduler selection card */
.cfg-scheduler-card { border-left: 4px solid var(--accent); }
.sched-primary-row { display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr); gap: 14px; align-items: end; }
#cc-role-select-SCHEDULER { min-height: 40px; font-weight: 500; }
.sched-auto-banner { background: var(--panel-2); border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; font-size: 13px; color: var(--muted); }
.role-override-drawer { margin-top: 10px; border: 1px dashed var(--line); border-radius: 10px; padding: 10px 12px; background: var(--panel-2); }
.role-override-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 10px; margin-top: 10px; }
/* Pool tabs bar */
.pool-tabs { display: flex; gap: 8px; overflow-x: auto; padding: 12px 0 4px; scrollbar-width: thin; }
.pool-tab-btn { flex: none; display: inline-flex; align-items: center; gap: 7px; padding: 8px 13px; border-radius: 10px; border: 1px solid var(--line); background: var(--panel-2); color: var(--ink); font-size: 13px; font-weight: 500; transition: border-color .15s, background .15s; }
.pool-tab-btn.active { background: var(--primary-bg); color: var(--on-primary); border-color: transparent; font-weight: 600; }
.pool-tab-btn.is-off { opacity: 0.65; }
.pool-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); flex: none; }
.pool-dot.on { background: var(--emerald); }
.pool-tab-btn.active .pool-dot.on { background: #86efac; }
.pool-tab-meta { font-size: 11px; opacity: 0.85; padding: 1px 6px; border-radius: 999px; background: color-mix(in srgb, currentColor 12%, transparent); }
/* Full-width pool workspace: the single-column grid below replaces the legacy repeat(auto-fill, minmax(320px, 1fr)) multi-column layout. */
.pool-grid { display: grid; gap: 14px; grid-template-columns: minmax(320px, 1fr); grid-template-columns: minmax(0, 1fr); margin-top: 12px; }
.pool-card { min-width: 0; background: var(--panel-2); border: 1px solid var(--line); border-radius: 14px; padding: 16px; }
.pool-card.is-tab-hidden { display: none; }
.pool-card.is-off .dim { opacity: 0.6; }
.pool-card-head { display: flex; align-items: center; gap: 8px; }
.pool-card-head strong { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.status-pill { color: var(--muted); background: var(--panel); border: 1px solid var(--line); border-radius: 999px; padding: 2px 8px; font-size: 12px; } .status-pill.on { color: var(--emerald); border-color: var(--emerald); }
.switch { position: relative; width: 44px; height: 26px; flex: none; } .switch span { display: block; width: 44px; height: 26px; border-radius: 999px; background: var(--line); position: relative; pointer-events: none; }
.switch span::after { content: ""; position: absolute; top: 3px; left: 3px; width: 20px; height: 20px; border-radius: 50%; background: var(--panel); }
.switch input:checked + span { background: var(--emerald); } .switch input:checked + span::after { transform: translateX(18px); }
.weight-row { display: flex; align-items: center; gap: 8px; margin: 10px 0; } .pool-card .weight-row input[type="number"] { width: 80px; }
.pool-card .weight-meter { flex: 1; height: 4px; margin: 0; background: var(--line); } .pool-card .weight-fill { display: block; height: 100%; background: var(--accent); }
.pool-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin: 10px 0 12px; padding: 10px 12px; border-radius: 10px; background: var(--panel); border: 1px solid var(--line); }
.pool-search { flex: 1 1 180px; min-width: 140px; }
.btn-disable-legacy { border-color: var(--amber); color: var(--amber); background: transparent; }
.family-group { margin-top: 12px; border: 1px solid var(--line); border-radius: 12px; background: var(--panel); overflow: hidden; }
.family-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 12px; background: color-mix(in srgb, var(--panel-2) 80%, transparent); border-bottom: 1px solid var(--line); font-size: 12px; font-weight: 600; }
.family-meta { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); font-weight: 500; }
.model-label, .cfg-sub { margin: 8px 0 4px; color: var(--muted); font-size: 12px; }
.model-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 12px; border-bottom: 1px solid color-mix(in srgb, var(--line) 70%, transparent); min-width: 0; } .model-row.is-disabled { opacity: 0.45; }
.family-group .model-row:last-child { border-bottom: none; }
.model-row.is-filtered-out { display: none; }
.model-row.is-legacy { background: color-mix(in srgb, var(--amber) 4%, transparent); }
.model-main { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; flex: 1 1 220px; min-width: 0; }
.model-controls { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; flex: 0 1 auto; }
.model-id { min-width: 0; flex: 1 1 8rem; overflow-wrap: anywhere; }
.default-pill { margin-left: 6px; background: var(--primary-bg); color: var(--on-primary); border-radius: 999px; padding: 0 6px; font-size: 11px; }
/* Generation badges */
.gen-pill { display: inline-flex; align-items: center; border-radius: 999px; padding: 1px 8px; font-size: 11px; font-weight: 600; border: 1px solid var(--line); flex: none; }
.gen-pill.latest { color: var(--emerald); border-color: var(--emerald); background: color-mix(in srgb, var(--emerald) 10%, transparent); }
.gen-pill.fast { color: var(--accent); border-color: var(--accent); background: color-mix(in srgb, var(--accent) 10%, transparent); }
.gen-pill.legacy { color: var(--amber); border-color: var(--amber); background: color-mix(in srgb, var(--amber) 10%, transparent); }
.probe-badge, .tool-def { display: inline-block; border-radius: 999px; padding: 0 6px; font-size: 11px; }
.probe-badge { margin-top: 8px; } .probe-badge.ok { color: var(--emerald); } .probe-badge.err { color: var(--rose); }
.probe-badge.none, .model-lbl, .tool-def, .auto-probe { color: var(--muted); }
.model-lbl, .tool-def { margin-left: 6px; } .model-lbl { font-size: 11px; } .tool-def { border: 1px solid var(--line); }
.auto-probe { display: inline-flex; align-items: center; gap: 4px; font-size: 12px; } .auto-probe input { width: auto; min-height: 0; }
.tier-pill { display: inline-block; margin: 0 6px 0 0; border-radius: 999px; padding: 0 6px; font-size: 11px; border: 1px solid var(--line); color: var(--muted); flex: none; }
.tier-pill.exec { color: var(--emerald); border-color: var(--emerald); }
.tier-pill.audit { color: var(--accent); border-color: var(--accent); }
.model-row select { max-width: 9.5rem; flex: none; }
.model-row .credit-in input[type="number"] { width: 6.5rem; flex: none; }
.credit-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(175px, 1fr)); gap: 8px; margin-top: 8px; }
.credit-grid label { display: grid; gap: 4px; color: var(--muted); font-size: 12px; min-width: 0; }
.quorum-source { display: block; margin-top: 8px; color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
.pick, .ena { display: inline-flex; align-items: center; gap: 4px; color: var(--muted); font-size: 12px; flex: none; }
.switch.sm { width: 36px; height: 20px; } .switch.sm span { width: 36px; height: 20px; } .switch.sm span::after { width: 14px; height: 14px; } .switch.sm input:checked + span::after { transform: translateX(16px); }
.pool-manual { margin-top: 8px; } .pool-manual summary { cursor: pointer; color: var(--muted); }
.pool-manual label { display: grid; gap: 4px; margin-top: 8px; color: var(--muted); font-size: 12px; } .pool-manual label.adv { font-size: 11px; opacity: 0.75; }
.pool-manual .add-row { display: flex; gap: 8px; align-items: center; margin-top: 8px; min-width: 0; } .pool-manual .add-row input { flex: 1 1 auto; min-width: 0; width: auto; }
.cfg-status { margin: 12px 0 0; color: var(--muted); overflow-wrap: anywhere; } .cfg-status[hidden] { display: none; }
/* Analytics & cooldown polish */
.analytics-kpis { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 10px; }
.analytics-kpi { padding: 10px 12px; border-radius: 10px; border: 1px solid var(--line); background: var(--panel-2); display: grid; gap: 4px; }
.analytics-kpi-label { font-size: 12px; color: var(--muted); }
.analytics-kpi-value { font-size: 1.15rem; }
.cooldown-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 8px 12px; border-radius: 10px; border: 1px solid var(--amber); background: color-mix(in srgb, var(--amber) 8%, transparent); font-size: 13px; }
.cfg-card .table-wrap { max-width: 100%; overflow: auto; } .cfg-card th, .cfg-card td { white-space: nowrap; } #view-config { overflow-x: hidden; }
@media (max-width: 767px) {
  .pool-grid, .cfg-form, .sched-primary-row, .role-override-grid { grid-template-columns: minmax(0, 1fr); }
  .cfg-stack button, .cfg-stack input, .cfg-stack select { min-height: 44px; }
  .model-row input[type="radio"], .switch input, .auto-probe input { min-height: 0; width: auto; }
}
.switch input { position: absolute; opacity: 0; inset: 0; width: 100%; height: 100%; margin: 0; min-height: 0; cursor: pointer; }
#cfg-advisory-seats-enabled { width: auto; min-height: 0; }
#digest.digest-badge { max-width: 9ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: inline-block; vertical-align: middle; }
.settings-shell { display: grid; grid-template-columns: minmax(200px, 240px) minmax(0, 1fr); gap: 18px; align-items: start; min-width: 0; }
.settings-sidebar { display: grid; gap: 6px; position: sticky; top: 16px; background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 10px; box-shadow: var(--shadow); }
.cfg-stack .settings-nav-btn { width: 100%; text-align: left; cursor: pointer; font-size: 13px; font-weight: 500; border-color: transparent; background: transparent; color: var(--muted); transition: background .15s, color .15s, border-color .15s; }
.cfg-stack .settings-nav-btn:hover { background: var(--panel-2); color: var(--ink); }
.cfg-stack .settings-nav-btn.is-active { background: var(--primary-bg); color: var(--on-primary); border-color: transparent; font-weight: 600; }
.settings-content { min-width: 0; }
#cc-policy-toolbar { position: sticky; top: 12px; z-index: 20; margin-bottom: 16px; background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 12px 16px; box-shadow: var(--shadow); display: grid; gap: 8px; }
#cc-policy-toolbar[hidden] { display: none !important; }
.cc-policy-toolbar-row { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }
.cc-policy-toolbar-title { display: grid; gap: 2px; min-width: 0; }
.cc-policy-toolbar-title strong { font-size: 14px; }
.cc-policy-toolbar-title .muted { font-size: 12px; }
.pool-model-controls { margin-top: 10px; padding: 12px; border: 1px solid var(--line); border-radius: 12px; background: var(--panel); display: grid; gap: 10px; min-width: 0; }
.pmc-inputs-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(220px, 100%), 1fr)); gap: 10px; min-width: 0; }
.pool-model-controls label.adv { display: grid; gap: 4px; color: var(--muted); font-size: 12px; min-width: 0; }
.pool-model-controls label.adv input { width: 100%; max-width: 100%; min-width: 0; }
.pool-allowed-roles-group { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding-top: 6px; border-top: 1px dashed var(--line); }
.pool-allowed-roles-group .model-label, .pool-allowed-roles-group [data-pool-roles-detail], .pool-allowed-roles-group [data-pool-roles-hint] { flex: 1 0 100%; margin: 0; }
.settings-pane { display: none; min-width: 0; }
.settings-pane.is-active { display: grid; gap: 16px; }
.settings-pane > :target { border-color: var(--accent); }
.settings-honest-badge { display: inline-block; margin-left: 6px; padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; color: var(--amber); border: 1px solid var(--amber); background: color-mix(in srgb, var(--amber) 10%, transparent); vertical-align: middle; }
.settings-quick-links { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.settings-quick-link { display: inline-flex; align-items: center; gap: 6px; padding: 8px 12px; border-radius: 8px; border: 1px solid var(--line); background: var(--panel-2); color: var(--ink); font-size: 13px; text-decoration: none; }
.settings-quick-link:hover { border-color: var(--accent); color: var(--accent); }
@media (max-width: 767px) {
  .settings-shell { grid-template-columns: minmax(0, 1fr); }
  .settings-sidebar { position: static; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); }
  #cc-policy-toolbar { position: static; }
}
/* WP-A3 multi-dimensional analytics / cost report */
.analytics-filters { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; padding: 12px 0 4px; }
.analytics-filters label { display: grid; gap: 4px; color: var(--muted); font-size: 12px; min-width: 0; flex: 1 1 160px; }
.analytics-filters select, .analytics-filters input { min-height: 36px; width: 100%; max-width: 100%; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--ink); padding: 6px 8px; }
.analytics-tabs { display: flex; flex-wrap: wrap; gap: 8px; padding: 12px 0 4px; }
.analytics-tab { flex: none; padding: 7px 13px; border-radius: 999px; border: 1px solid var(--border); background: var(--surface-subtle); color: var(--muted); font-size: 13px; cursor: pointer; }
.analytics-tab.is-active { background: var(--accent); color: var(--surface); border-color: var(--accent); font-weight: 600; }
.analytics-strata-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
.analytics-stratum { min-width: 0; padding: 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface-subtle); display: grid; gap: 6px; }
.analytics-stratum h4 { margin: 0; font-size: 13px; color: var(--ink); }
.analytics-stratum-body { font-size: 12px; color: var(--muted); overflow-wrap: anywhere; }
.analytics-badge-warn, .analytics-badge-ok, .analytics-badge-err { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
.analytics-badge-warn { color: var(--status-warn); background: var(--status-warn-bg); border: 1px solid var(--status-warn); }
.analytics-badge-ok { color: var(--status-ok); background: var(--status-ok-bg); border: 1px solid var(--status-ok); }
.analytics-badge-err { color: var(--status-err); background: var(--status-err-bg); border: 1px solid var(--status-err); }
.table-wrap { max-width: 100%; overflow-x: auto; }
@media (max-width: 479px) {
  .analytics-strata-grid { grid-template-columns: minmax(0, 1fr); }
  .analytics-filters label { flex-basis: 100%; }
}
"""

_PANEL = """\
<div id="control-center-studio" class="cfg-stack" aria-label="Unified Discovery, Onboard and Model Control">
  <div class="settings-shell">
    <div class="settings-sidebar" role="tablist" aria-label="设置分组">
      <button type="button" class="settings-nav-btn is-active" role="tab" data-settings-target="scheduler" aria-selected="true">调度与审监策略</button>
      <button type="button" class="settings-nav-btn" role="tab" data-settings-target="pools" aria-selected="false">模型源池与能力</button>
      <button type="button" class="settings-nav-btn" role="tab" data-settings-target="plugins" aria-selected="false">插件与业务规范</button>
      <button type="button" class="settings-nav-btn" role="tab" data-settings-target="import" aria-selected="false">项目接入与互联</button>
      <button type="button" class="settings-nav-btn" role="tab" data-settings-target="diagnostics" aria-selected="false">运行监控与诊断</button>
    </div>
    <div class="settings-content">
      <div id="cc-policy-toolbar" class="cc-policy-toolbar" role="region" aria-label="模型与审监策略保存条">
        <div class="cc-policy-toolbar-row">
          <div class="cc-policy-toolbar-title">
            <strong>模型与审监策略草稿</strong>
            <span class="muted">「调度与审监策略」与「模型源池与能力」共享同一 CAS 草稿</span>
          </div>
          <div class="cfg-actions">
            <button id="btn-run-discovery-scan" type="button">扫描模型</button>
            <label class="auto-probe"><input type="checkbox" id="cc-auto-probe"> 自动探测</label>
            <span id="cc-scan-status" class="badge">ready</span>
            <button id="btn-model-policy-preview" type="button">预览变更</button>
            <button id="btn-model-policy-apply" type="button" disabled>应用 (CAS)</button>
            <button id="btn-model-policy-save" class="btn-save-apply" type="button">保存并应用</button>
          </div>
        </div>
        <p id="cc-model-policy-output" class="cfg-status" hidden></p>
        <div id="cfg-alignment-preview" class="muted"></div>
      </div>
      <div class="settings-pane is-active" data-settings-group="scheduler" role="tabpanel">
        __SCHEDULER_APP_CARD__
        <section class="cfg-card" id="cfg-tier" aria-label="Model tier overrides, cost and audit quorum">
          <header class="cfg-head">
            <div><h2>审监、成本与排序策略</h2><p class="muted">法定人数、成本容忍、排序来源与按档 Credit 倍率 · 经顶部“预览变更 / 应用 (CAS)”统一写入</p></div>
          </header>
          <div class="cfg-body">
            <div class="cfg-form">
              <label><span>评审席人数（quorum_min_reviewers，下限 2）</span><input id="cfg-quorum-reviewers" data-quorum="reviewers" type="number" min="2" step="1"></label>
              <label><span>监督席人数（quorum_min_supervisors，下限 1）</span><input id="cfg-quorum-supervisors" data-quorum="supervisors" type="number" min="1" step="1"></label>
              <label><span>单次派发探测预算（probe_budget_per_dispatch，下限 0）</span><input id="cfg-probe-budget-per-dispatch" type="number" min="0" step="1"></label>
              <label><span>允许审计粒度</span><select id="cfg-allowed-audit-granularities"><option value="slice">slice</option><option value="work_package">work_package</option><option value="slice, work_package">slice, work_package</option></select></label>
              <label><span>0 票权同源顾问席（advisory_seats_enabled）</span><span class="inline"><span class="switch"><input type="checkbox" id="cfg-advisory-seats-enabled" aria-label="启用 0 票权顾问席"><span></span></span></span></label>
              <label><span>顾问席人数（advisory_seat_count，0–4）</span><input id="cfg-advisory-seat-count" type="number" min="0" max="4" step="1"></label>
              <label><span>审监短缺策略（audit_quorum_shortage_strategy）</span><select id="cfg-audit-quorum-shortage-strategy"><option value="strict_hold">strict_hold</option><option value="advisory_plus_1r1s">advisory_plus_1r1s</option><option value="advisory_plus_2r1s_degraded">advisory_plus_2r1s_degraded</option></select></label>
              <label><span>方案跨审模式（plan_cross_review_mode）</span><select id="cfg-plan-cross-review-mode"><option value="on_disagreement">on_disagreement</option><option value="always">always</option></select></label>
              <label><span>成本容忍比例（cost_tolerance_ratio，0–0.5）</span><input id="cfg-cost-tolerance-ratio" data-pmc-scalar="cost_tolerance_ratio" type="number" min="0" max="0.5" step="any"></label>
              <label><span>顾问付费成本上限比例（advisory_paid_cost_cap_ratio，0–1）</span><input id="cfg-advisory-paid-cost-cap-ratio" data-pmc-scalar="advisory_paid_cost_cap_ratio" type="number" min="0" max="1" step="any"></label>
              <label><span>成本平衡模式（cost_balance_mode）</span><select id="cfg-cost-balance-mode"><option value="weighted_then_cost">weighted_then_cost</option><option value="free_first_weighted">free_first_weighted</option><option value="cost_first">cost_first</option></select></label>
              <label><span>排序偏好（ranking_preference）</span><select id="cfg-ranking-preference"><option value="capability_first">capability_first</option><option value="cost_first">cost_first</option></select></label>
              <label><span>允许模型来源（allowed_model_sources）</span><select id="cfg-allowed-sources"><option value="all">all (official + custom)</option><option value="official">official only</option><option value="custom">custom only</option></select></label>
              <label><span>公共定价先验路径（public_prior_path）</span><input id="cfg-public-prior-path" type="text" placeholder="public-benchmark-pricing-prior/1 JSON 路径（可选）"></label>
            </div>
            <span id="cc-quorum-source" class="quorum-source"></span>
            <span id="cc-advisory-source" class="quorum-source"></span>
            <p class="cfg-sub">Credit 消耗倍率（model_credit_multipliers，非负数字；按模型在「模型源池与能力」模型行填写，按档位在此填写；留空即删除当前层覆盖，经 CAS 生效）</p>
            <div class="credit-grid" aria-label="Tier credit multipliers">
              <label><span>S1 · 顶级旗舰 (tier_s1)</span><input data-credit-tier="tier_s1" type="number" min="0" step="any" placeholder="未设置"></label>
              <label><span>S2 · 次级审监 (tier_s2)</span><input data-credit-tier="tier_s2" type="number" min="0" step="any" placeholder="未设置"></label>
              <label><span>S3 · 基础审监 (tier_s3)</span><input data-credit-tier="tier_s3" type="number" min="0" step="any" placeholder="未设置"></label>
              <label><span>E1 · 复杂架构 (tier_e1)</span><input data-credit-tier="tier_e1" type="number" min="0" step="any" placeholder="未设置"></label>
              <label><span>E2 · 标准实现 (tier_e2)</span><input data-credit-tier="tier_e2" type="number" min="0" step="any" placeholder="未设置"></label>
              <label><span>E3 · 轻量高频 (tier_e3)</span><input data-credit-tier="tier_e3" type="number" min="0" step="any" placeholder="未设置"></label>
            </div>
            <p class="muted">模型的执行档/审监档在「模型源池与能力」各源池卡片模型行内选择“自动（探针）”或指定档位覆盖；源池权重展示于源池卡片；变更仅经 CAS 应用生效。</p>
          </div>
        </section>
        <details id="cfg-roles" class="cfg-card cfg-scheduler-card" aria-label="Scheduler and role selection">
          <summary><span class="cfg-head cfg-fold"><span><h2>高级：调度者与单席角色手动锁定 <span class="badge settings-honest-badge">仅配置保存 · 运行时未接入</span></h2><span class="muted">默认全部由调度者按能力与源池权重自动动态分配；点击展开手动覆盖</span></span></span></summary>
          <div class="cfg-body">
            <div class="sched-primary-row">
              <label class="stack">
                <span>总控调度者模型（SCHEDULER · 写入 role_model_bindings） <span class="badge settings-honest-badge">仅配置保存 · 运行时未接入</span></span>
                <select id="cc-role-select-SCHEDULER" data-role-binding="SCHEDULER" aria-label="总控调度者模型">
                  <option value="">自动（由策略与权重动态选定）</option>
                </select>
              </label>
              <div id="cc-auto-dispatch-hint" class="sched-auto-banner" role="status">其余执行与审监席位：由调度者基于客观能力与最新代优先策略自动动态分配</div>
            </div>
            <details class="role-override-drawer">
              <summary>高级：可选单席手动锁定（默认全部自动由调度者分配）</summary>
              <div class="role-override-grid">
                <label class="stack"><span>EXEC-E3（轻量高频执行）</span><select data-role-binding="EXEC-E3" aria-label="EXEC-E3 角色绑定"><option value="">自动（由调度者按能力分配）</option></select></label>
                <label class="stack"><span>EXEC-E2（标准实现执行）</span><select data-role-binding="EXEC-E2" aria-label="EXEC-E2 角色绑定"><option value="">自动（由调度者按能力分配）</option></select></label>
                <label class="stack"><span>EXEC-E1（复杂架构执行）</span><select data-role-binding="EXEC-E1" aria-label="EXEC-E1 角色绑定"><option value="">自动（由调度者按能力分配）</option></select></label>
                <label class="stack"><span>REVIEW-ARCH-QUALITY（架构质量评审）</span><select data-role-binding="REVIEW-ARCH-QUALITY" aria-label="REVIEW-ARCH-QUALITY 角色绑定"><option value="">自动（由调度者按能力分配）</option></select></label>
                <label class="stack"><span>REVIEW-SPEC（规范契约评审）</span><select data-role-binding="REVIEW-SPEC" aria-label="REVIEW-SPEC 角色绑定"><option value="">自动（由调度者按能力分配）</option></select></label>
                <label class="stack"><span>SUP-1（独立监督 1）</span><select data-role-binding="SUP-1" aria-label="SUP-1 角色绑定"><option value="">自动（由调度者按能力分配）</option></select></label>
                <label class="stack"><span>SUP-2（独立监督 2）</span><select data-role-binding="SUP-2" aria-label="SUP-2 角色绑定"><option value="">自动（由调度者按能力分配）</option></select></label>
              </div>
            </details>
          </div>
        </details>
        __SCHEDULER_ROUTING_CARD__
        <details class="cfg-card">
          <summary id="cfg-global-policy-advanced"><span class="cfg-head cfg-fold"><span><h2>全局模型策略（专家视图）</h2><span class="muted">全局名单与策略 JSON 视图 · 与顶部策略保存条共享同一 Control Center 策略草稿（无第二套 CAS）</span></span></span></summary>
          <div class="cfg-body"><div class="cfg-form">
            <label><span>全局允许</span><input id="cfg-include-models" type="text" placeholder="model-a, model-b"></label>
            <label><span>全局拒绝</span><input id="cfg-exclude-models" type="text" placeholder="model-x"></label>
            <label><span>按池优先</span><textarea id="cfg-pool-preferred-models" rows="3" spellcheck="false" aria-label="Per-pool preferred models JSON" placeholder='{"pool-alpha": ["model-a"]}'></textarea></label>
            <label><span>按角色绑定</span><textarea id="cfg-role-model-bindings" rows="3" spellcheck="false" aria-label="Per-role model bindings JSON" placeholder='{"EXEC-E1": "model-a"}'></textarea></label>
            <details data-pool-allowed-roles-advanced="1">
              <summary>高级 JSON 视图：按池允许角色（与「模型源池与能力」勾选框双向同步）</summary>
              <label><span>按池允许角色</span><textarea id="cfg-pool-allowed-roles" rows="3" spellcheck="false" aria-label="Per-pool allowed roles JSON" placeholder='{"pool-alpha": ["EXEC-E3"]}'></textarea></label>
            </details>
          </div></div>
        </details>
        <details class="cfg-card">
          <summary id="cfg-runtime"><span class="cfg-head cfg-fold"><span><h2>运行参数</h2><span class="muted">作用域、超时与运行模式 · 独立运行参数 CAS</span></span></span></summary>
          <div class="cfg-body">
            <div class="cfg-form">
              <label><span>作用域</span><select id="scope"><option value="project">项目层 project</option><option value="global">全局层 global</option></select></label>
              <label><span>模式</span><span class="inline"><select id="mode"><option>observe</option><option>active</option></select><span id="mode-source"></span></span></label>
              <label><span>空闲超时</span><span class="inline"><input id="idle" type="number" min="1" step="any"><span id="idle-source"></span></span></label>
              <label><span>墙钟超时</span><span class="inline"><input id="wall" type="number" min="1" step="any"><span id="wall-source"></span></span></label>
            </div>
            <div class="cfg-actions">
              <button id="preview" type="button">预览差异与选路影响</button>
              <button id="apply" type="button" disabled>应用变更 (CAS)</button>
            </div>
            <div id="impact"></div>
          </div>
        </details>
      </div>
      <div class="settings-pane" data-settings-group="pools" role="tabpanel">
        <section class="cfg-card" id="cfg-models">
          <header class="cfg-head">
            <div><h2>模型源池与能力</h2><p class="muted">Agent Pools · 启停、权重、池角色与模型等级覆盖</p></div>
          </header>
          <div id="cc-pool-tabs" class="pool-tabs" role="tablist" aria-label="模型源池切换"></div>
          <div id="cc-pool-model-matrix" class="pool-grid"></div>
        </section>
      </div>
      <div class="settings-pane" data-settings-group="plugins" role="tabpanel">
        __PLUGINS_UI_CSS__
        __PLUGINS_CARD__
      </div>
      <div class="settings-pane" data-settings-group="import" role="tabpanel">
        <section class="cfg-card" id="cfg-project">
          <h2>项目与调度</h2>
          <p class="cfg-sub">调度路由和模型策略写入当前项目层（project）。运行参数可单独选择全局层（global）。</p>
          <h3 class="cfg-sub">一键挂载项目</h3>
            <div class="cfg-actions">
              <input id="cc-onboard-path" type="text" placeholder="本地 git 仓库路径">
              <select id="cc-onboard-mode"><option value="observe">observe</option></select>
              <button id="btn-cc-onboard" type="button">挂载项目</button>
              <span id="cc-onboard-status" class="muted"></span>
            </div>
        </section>
        __REMOTE_IMPORT_CARD__
        <section class="cfg-card" aria-label="手机扫码配对入口">
          <header class="cfg-head">
            <div><h2>手机扫码配对与隧道控制</h2><p class="muted">手机端扫码配对与隧道控制入口</p></div>
          </header>
          <div class="cfg-body">
            <div class="settings-quick-links">
              <a href="#view-mobile" class="settings-quick-link" data-activate-tab="view-mobile">打开手机扫码配对与隧道控制（#view-mobile）</a>
              <button type="button" class="settings-quick-link" data-settings-jump-target="cfg-project">定位本地项目挂载</button>
              <button type="button" class="settings-quick-link" data-settings-jump-target="cfg-runtime">前往运行参数与安全项</button>
            </div>
          </div>
        </section>
      </div>
      <div class="settings-pane" data-settings-group="diagnostics" role="tabpanel">
        <section id="cfg-kpi-summary" class="cfg-card" aria-label="运行健康与拓扑指标">
          <header class="cfg-head">
            <div><h2>运行健康与拓扑指标</h2><p class="muted">源池开放数、工作流阶段、看门狗退出与跨泳道转换</p></div>
          </header>
          <div class="cfg-body">
            <div class="kpi-grid" aria-label="Collaboration indicators">
              <article class="kpi-card" id="kpi-pools"><span>开放源池</span><strong>0</strong></article>
              <article class="kpi-card" id="kpi-slices"><span>工作流阶段</span><strong>0</strong></article>
              <article class="kpi-card" id="kpi-watchdog" data-expert-only="1" data-panel-id="kpi_watchdog"><span>看门狗退出</span><strong>0</strong></article>
              <article class="kpi-card" id="kpi-quorum" data-expert-only="1" data-panel-id="kpi_cross_lane"><span>跨泳道转换</span><strong>0</strong></article>
            </div>
          </div>
        </section>
        <section class="cfg-card" id="cfg-analytics" aria-label="Model cooldowns and dispatch analytics">
          <header class="cfg-head">
            <div><h2>冷却避让与任务统计分析</h2><p class="muted">活跃模型冷却与派发统计（只读建议，不自动修改配置）</p></div>
            <div class="cfg-actions">
              <button id="btn-cc-refresh-analytics" type="button">刷新统计</button>
            </div>
          </header>
          <div class="analytics-filters" aria-label="统计筛选">
            <label><span>时间窗</span><select id="cc-analytics-days"><option value="7">近 7 天</option><option value="30" selected>近 30 天</option><option value="90">近 90 天</option></select></label>
            <label><span>来源</span><select id="cc-analytics-source-kind"><option value="all" selected>全部来源</option><option value="cli_dispatch">CLI 派发</option><option value="mobile_turn">移动/会话 Turn</option><option value="watched_exec">Watched Exec</option></select></label>
            <label><span>slice_id</span><input id="cc-analytics-slice-id" type="text" placeholder="按 slice_id 筛选（可选）"></label>
          </div>
          <p id="cc-cooldown-status" class="cfg-status" role="status" aria-live="polite" hidden></p>
          <div id="cc-cooldown-list" class="cfg-body"></div>
          <div id="cc-analytics-summary" class="cfg-body"></div>
        </section>
        __GC_AND_COST_CARD__
        __BOOTSTRAP_EVAL_CARD__
        <details class="cfg-card">
          <summary id="cfg-advanced"><span class="cfg-head cfg-fold"><span><h2>高级</h2><span class="muted">发现明细、泳道与文档健康</span></span></span></summary>
          <div class="cfg-body">
            <h3 class="cfg-sub">已发现模型</h3>
            <div class="table-wrap"><table><thead><tr><th>Pool</th><th>Model</th><th>Family</th><th>Tier</th><th>Source</th><th>Gate</th><th>黑白名单</th></tr></thead><tbody id="discovered-models-body"></tbody></table></div>
            <h3 class="cfg-sub">泳道与阶段</h3>
            <span id="swimlanes-source" class="badge"></span>
            <label class="stack"><span>泳道 JSON</span><textarea id="swimlanes-json" rows="4" spellcheck="false" aria-label="Business swimlanes"></textarea></label>
            <label class="stack"><span>阶段 JSON</span><textarea id="stages-json" rows="5" spellcheck="false" aria-label="Workflow stages"></textarea></label>
            <h3 class="cfg-sub">文档健康</h3>
            <div id="audit-result" tabindex="-1"></div>
          </div>
        </details>
      </div>
    </div>
  </div>
</div>
"""


def get_control_center_css() -> str:
    return _CSS.strip("\n")


def render_control_center_panel_html() -> str:
    return (
        _PANEL.strip("\n")
        .replace("__SCHEDULER_APP_CARD__", render_scheduler_app_card_html().strip("\n"))
        .replace("__PLUGINS_UI_CSS__", get_plugins_ui_css().strip("\n"))
        .replace("__PLUGINS_CARD__", render_plugins_card_html().strip("\n"))
        .replace("__REMOTE_IMPORT_CARD__", render_remote_import_card_html().strip("\n"))
        .replace("__GC_AND_COST_CARD__", render_gc_and_cost_card_html().strip("\n"))
        .replace("__BOOTSTRAP_EVAL_CARD__", render_bootstrap_eval_card_html().strip("\n"))
    )


# 运行参数与诊断卡片随布局维护，由主看板脚本注入当前项目和请求上下文。
RUNTIME_CONTROLS_JS = r"""
function matrixSyncSuffix(ms) {
  if (!ms || typeof ms !== "object") return "";
  if (ms.status === "synced") return " · 能力矩阵已同步";
  if (ms.status === "skipped") return " · 能力矩阵未启用同步";
  return " · ⚠️ 配置已保存（请勿重复提交），但能力矩阵同步失败（" + String(ms.error || ms.status || "unknown") + "），请点击配置中心「扫描模型」重试同步";
}
function cell(row, child) { const td = document.createElement("td"); if (child) td.appendChild(child); row.appendChild(td); return td; }
function drawPools(pools) {
  const body = $("pools"); if (!body) return; body.replaceChildren();
  const list = Array.isArray(pools) ? pools : [], maxWeight = Math.max(1, ...list.map((pool) => Number(pool.usage_weight) || 0));
  list.forEach((pool) => {
    const pid = pool.backend_pool_id, srvG = !!(pool.configured_enabled ?? pool.allowed), srvW = Number(pool.usage_weight ?? 1), prev = basePools.get(pid), dp = dirtyPools.get(pid);
    basePools.set(pid, {gate: srvG, weight: srvW});
    if (prev && dp?.gate !== undefined && prev.gate !== srvG) conflictFields.add("pool:" + pid);
    if (prev && dp?.weight !== undefined && prev.weight !== srvW) conflictFields.add("pool:" + pid);
    const curG = dp?.gate !== undefined ? dp.gate : srvG, curW = dp?.weight !== undefined ? dp.weight : pool.usage_weight, off = isRtApplying() || !getBaselineReady || cfgSyncing;
    const row = document.createElement("tr"); row.dataset.pool = pid;
    const name = document.createElement("td"); name.textContent = pid; row.appendChild(name);
    const enabled = document.createElement("input"); enabled.type = "checkbox"; enabled.checked = curG; enabled.disabled = off; cell(row, enabled);
    const weight = document.createElement("input"); weight.type = "number"; weight.min = "0"; weight.step = "any"; weight.value = curW; weight.disabled = off;
    const meter = document.createElement("div"), fill = document.createElement("div");
    meter.className = "weight-meter"; fill.className = "weight-fill"; fill.style.width = Math.min(100, ((Number(curW) || 0) / maxWeight) * 100) + "%"; meter.appendChild(fill); cell(row, weight).appendChild(meter);
    const badge = document.createElement("span"); badge.className = "badge " + (pool.gate_status === "open" ? "badge-ok" : "badge-warn"); badge.textContent = pool.gate_status || ""; cell(row, badge);
    const limit = document.createElement("td"); limit.textContent = String(pool.concurrency_limit ?? ""); row.appendChild(limit); body.appendChild(row);
  });
}
function fillControls(view) {
  const effective = view.effective || {}, source = view.provenance || {};
  const show = (id, val) => { if ($(id)) $(id).textContent = val; };
  const put = (id, val) => {
    const str = String(val ?? ""), had = Object.hasOwn(runtimeBase, id), prev = runtimeBase[id];
    runtimeBase[id] = str;
    if (!runtimeFields.has(id)) {
      if ($(id)) $(id).value = val;
    } else if (had && prev !== str) {
      conflictFields.add(id);
      if ($("impact")) $("impact").textContent = "外部已更新同字段（" + [...conflictFields].join(", ") + "），已保留你的草稿值，请核对后重新预览";
    }
  };
  put("idle", effective.watchdog_idle_timeout_sec ?? ""); put("wall", effective.watchdog_wall_timeout_sec ?? ""); put("mode", effective.mode || "observe");
  show("idle-source", source.watchdog_idle_timeout_sec || ""); show("wall-source", source.watchdog_wall_timeout_sec || ""); show("mode-source", source.mode || "");
  put("swimlanes-json", JSON.stringify(effective.swimlanes || [], null, 2)); put("stages-json", JSON.stringify(effective.workflow_stages || [], null, 2));
  show("swimlanes-source", source.swimlanes || "default");
  restoreRuntimeNotice();
}
function jsonPatch(id, key) {
  const node = $(id); if (!node) return undefined;
  const prior = ((((snapshot || {}).config_view || {}).effective || {})[key]) || [], text = String(node.value || "").trim();
  if (!text) return JSON.stringify(prior) === "[]" ? undefined : [];
  const parsed = JSON.parse(text);
  if (!Array.isArray(parsed)) throw Error(id + " must be a JSON array");
  return JSON.stringify(parsed) !== JSON.stringify(prior) ? parsed : undefined;
}
function patch() {
  const all = !runtimeFields.size && !dirtyPools.size, body = {};
  if ((all || runtimeFields.has("mode")) && String($("mode").value) !== String(runtimeBase.mode ?? "")) body.mode = $("mode").value;
  if ((all || runtimeFields.has("idle")) && Number($("idle").value) !== Number(runtimeBase.idle)) body.watchdog_idle_timeout_sec = Number($("idle").value);
  if ((all || runtimeFields.has("wall")) && Number($("wall").value) !== Number(runtimeBase.wall)) body.watchdog_wall_timeout_sec = Number($("wall").value);
  const pools = $("pools"); if (pools) { const gates = {}, weights = {}; for (const row of pools.rows) { const p = row.dataset.pool, dp = dirtyPools.get(p), bp = basePools.get(p), ins = row.querySelectorAll("input"); if ((all || dp?.gate !== undefined) && (!bp || ins[0].checked !== bp.gate)) gates[p] = ins[0].checked; if ((all || dp?.weight !== undefined) && (!bp || Number(ins[1].value) !== bp.weight)) weights[p] = Number(ins[1].value); } if (Object.keys(gates).length) body.pool_gates = gates; if (Object.keys(weights).length) body.pool_usage_weights = weights; }
  if (all || runtimeFields.has("swimlanes-json")) { const lanes = jsonPatch("swimlanes-json", "swimlanes"); if (lanes !== undefined) body.swimlanes = lanes; }
  if (all || runtimeFields.has("stages-json")) { const stages = jsonPatch("stages-json", "workflow_stages"); if (stages !== undefined) body.workflow_stages = stages; }
  return body;
}
function seatCard(role, cand) {
  const bits = cand && typeof cand === "object"
    ? [cand.profile_id, cand.origin_family, cand.backend_pool_id]
    : [cand];
  return "<article class='seat-card'><h3>" + esc(role) + "</h3><p>"
    + esc(bits.filter(Boolean).join(" · ") || "seat") + "</p></article>";
}
function impactCards(result) {
  const fields = (result.changed_fields || []).map((row) => "<span class='badge'>" + esc(row.field) + "</span>").join(""), alloc = result.allocation_preview;
  let seats = "<p class='muted'>Allocation preview waits for candidate profiles.</p>";
  if (alloc && alloc.ok === false) seats = "<p class='badge badge-warn'>" + esc(alloc.hold_reason || "hold") + "</p>";
  else if (alloc && alloc.allocation) {
    const cards = [];
    Object.entries(alloc.allocation.exec_assignments || {}).forEach(([role, cand]) => cards.push(seatCard(role, cand)));
    Object.entries(alloc.allocation.audit_assignments || {}).forEach(([role, cand]) => cards.push(seatCard(role, cand)));
    seats = "<div class='studio-grid'>" + (cards.join("") || "<p class='muted'>No seats assigned.</p>") + "</div>";
  }
  return "<div class='diff-grid'><article class='diff-card'><h3>Changed Fields</h3><div class='chip-list'>" + (fields || "<span class='chip'>none</span>") + "</div></article><article class='diff-card'><h3>Seat Routing Allocation Preview</h3>" + seats + "</article></div>";
}
function auditFlag(ok) { if (ok === true) return "<span class='badge badge-ok'>pass</span>"; if (ok === false) return "<span class='badge badge-warn'>hold</span>"; return "<span class='badge'>n/a</span>"; }
function auditCards(audit) {
  const rows = [
    ["Architecture Modules", audit.architecture && audit.architecture.aligned],
    ["Links & Assets", audit.links_and_assets && audit.links_and_assets.ok],
    ["CLI Coverage", audit.cli_doc_coverage && audit.cli_doc_coverage.ok],
    ["Code Bindings", audit.code_doc_bindings ? audit.code_doc_bindings.aligned : null],
    ["Doc Hygiene", audit.doc_hygiene ? audit.doc_hygiene.ok : null],
  ];
  const cards = rows.map(([label, ok]) => "<article class='diff-card'><h3>" + label + "</h3>" + auditFlag(ok) + "</article>").join("");
  return "<p><span class='" + (audit.aligned ? "badge badge-ok" : "badge badge-warn") + "'>"
    + (audit.aligned ? "aligned" : "needs review") + "</span></p><div class='diff-grid'>" + cards + "</div>";
}
let runtimeSeq = 0, runtimeDirty = false, cfgSyncing = false, getBaselineReady = false;
const rtApplyNotices = new Map();
function restoreRuntimeNotice() {
  const note = rtApplyNotices.get(activeProject), sha = note?.scope === "global" ? snapshot?.config_view?.global_sha256 : snapshot?.config_view?.project_sha256;
  if (!runtimeDirty && !preview && note && (note.failed || note.sha === sha) && $("impact")) $("impact").textContent = note.msg;
  else if (!cfgSyncing && note && !note.failed && sha && note.sha !== sha) rtApplyNotices.delete(activeProject);
}
window.addEventListener("coop:remote-config-updated", (ev) => { restoreRuntimeNotice(); if (!ev?.detail?._fromSwimlane && (!ev?.detail?.project_id || ev.detail.project_id === activeProject) && !isRtApplying()) refresh().catch(() => {}); });
window.addEventListener("coop:matrix-synced", (ev) => { const d = ev?.detail || {}, p = d.project_id, note = p ? rtApplyNotices.get(p) : null; if (!note?.failed) return;
  const cv = p === activeProject && loadedSnapshotProject === p ? snapshot?.config_view : null, curSha = note.scope === "global" ? cv?.global_sha256 : cv?.project_sha256, curDig = cv?.effective_digest;
  const okDigest = cv ? (curDig && d.config_digest ? curDig === d.config_digest : (note.scope === "global" ? (d.global_sha256 === undefined || d.global_sha256 === curSha) : (d.project_sha256 === undefined || d.project_sha256 === curSha))) : (note.digest && d.config_digest ? note.digest === d.config_digest : (note.scope === "global" ? d.global_sha256 === note.sha : d.project_sha256 === note.sha));
  if (okDigest) { rtApplyNotices.delete(p); if (p === activeProject && !runtimeDirty && !preview && $("impact")) $("impact").textContent = "能力矩阵已通过模型扫描恢复同步"; } });
const runtimeApplyingOps = new Map(), isRtApplying = (p = activeProject) => runtimeApplyingOps.has(p), runtimeFields = new Set(), conflictFields = new Set(), runtimeBase = Object.create(null), dirtyPools = new Map(), basePools = new Map();
const okSha = v => typeof v === "string" && /^[0-9a-f]{64}$/.test(v);
function lockRuntime(locked, wipe) {
  const off = locked || isRtApplying() || !getBaselineReady || cfgSyncing;
  for (const id of ["mode", "idle", "wall", "swimlanes-json", "stages-json", "scope", "preview"]) {
    const node = $(id); if (!node) continue; node.disabled = off;
    if (wipe && id === "scope") node.value = "project"; else if (wipe && id !== "preview") node.value = "";
  }
  for (const inp of $("pools")?.querySelectorAll?.("input") || []) inp.disabled = off;
  if (wipe) { $("pools")?.replaceChildren(); for (const id of ["idle-source", "wall-source", "mode-source", "swimlanes-source"]) if ($(id)) $(id).textContent = ""; }
}
function sameRtBase(id) {
  if (!Object.hasOwn(runtimeBase, id)) return false;
  if (id === "mode") return String($("mode")?.value ?? "") === String(runtimeBase.mode ?? "");
  if (id === "idle" || id === "wall") {
    const raw = String($(id)?.value ?? "").trim();
    return raw !== "" && Number(raw) === Number(runtimeBase[id]);
  }
  if (id === "swimlanes-json" || id === "stages-json") {
    const raw = String($(id)?.value ?? "").trim();
    if (!raw) return runtimeBase[id] === "[]";
    try {
      const p = JSON.parse(raw);
      return Array.isArray(p) && JSON.stringify(p, null, 2) === runtimeBase[id];
    } catch { return false; }
  }
  return false;
}
function markDirty(id, ev) {
  if (isRtApplying() || !getBaselineReady || loadedSnapshotProject !== activeProject) return;
  if (id === "pools") {
    const t = ev?.target, pid = t?.closest?.("tr")?.dataset?.pool;
    if (pid && (t.type === "checkbox" || t.type === "number")) {
      const bp = basePools.get(pid), cur = dirtyPools.get(pid) || {};
      if (t.type === "checkbox") {
        if (bp && !!t.checked === bp.gate) delete cur.gate;
        else cur.gate = !!t.checked;
      } else {
        const w = Number(t.value);
        if (bp && String(t.value ?? "").trim() !== "" && w === bp.weight) delete cur.weight;
        else cur.weight = w;
      }
      if (Object.keys(cur).length) dirtyPools.set(pid, cur);
      else dirtyPools.delete(pid);
      conflictFields.delete("pool:" + pid);
    } else for (const r of $("pools")?.rows || []) {
      const p = r.dataset.pool, ins = r.querySelectorAll("input"), bp = basePools.get(p), cur = dirtyPools.get(p) || {};
      if (bp && ins[0].checked === bp.gate) delete cur.gate;
      else if (!bp || ins[0].checked !== bp.gate) cur.gate = ins[0].checked;
      if (bp && String(ins[1].value ?? "").trim() !== "" && Number(ins[1].value) === bp.weight) delete cur.weight;
      else if (!bp || Number(ins[1].value) !== bp.weight) cur.weight = Number(ins[1].value);
      if (Object.keys(cur).length) dirtyPools.set(p, cur);
      else dirtyPools.delete(p);
    }
  } else if (id) {
    conflictFields.delete(id);
    if (sameRtBase(id)) runtimeFields.delete(id);
    else runtimeFields.add(id);
  } else {
    ["idle", "wall", "mode", "swimlanes-json", "stages-json"].forEach(k => runtimeFields.add(k));
  }
  dirty = runtimeDirty = runtimeFields.size > 0 || dirtyPools.size > 0;
  clearPreview();
}
function clearPreview() { runtimeSeq++; preview = null; if ($("apply")) $("apply").disabled = true; }
async function onPreview() {
  if (isRtApplying() || !getBaselineReady || cfgSyncing || loadedSnapshotProject !== activeProject) { if ((isRtApplying() || cfgSyncing || !getBaselineReady) && $("impact")) $("impact").textContent = "正在同步最新配置基线，请稍候再预览"; return; }
  clearPreview();
  const seq = runtimeSeq, reqAuthEpoch = swimlaneAuthEpoch, project = activeProject, scope = $("scope").value, baseSha = scope === "global" ? snapshot?.config_view?.global_sha256 : snapshot?.config_view?.project_sha256;
  try {
    const reqPatch = patch(); if (!Object.keys(reqPatch).length) { dirty = runtimeDirty = false; runtimeFields.clear(); dirtyPools.clear(); if ($("impact")) $("impact").textContent = "当前无未保存配置变更"; return; }
    const request = {patch: reqPatch, target_scope: scope, project_id: project}, result = await post("/api/v1/config/preview", request);
    if (reqAuthEpoch !== swimlaneAuthEpoch || seq !== runtimeSeq || isRtApplying() || project !== activeProject || loadedSnapshotProject !== project || !getBaselineReady || cfgSyncing) return;
    if (!Object.hasOwn(result, "base_sha256") || (result.base_sha256 !== null && !okSha(result.base_sha256))) throw Error("invalid_preview_response");
    if (result.target_scope !== undefined && result.target_scope !== scope) throw Error("preview_scope_mismatch");
    const nPid = result.next_effective?.project_id; if (typeof nPid === "string" && scope === "project" && project && nPid !== project) throw Error("preview_project_mismatch");
    const fm = {mode: "mode", watchdog_idle_timeout_sec: "idle", watchdog_wall_timeout_sec: "wall"};
    const sameFieldDrift = (result.changed_fields || []).some(r => (fm[r?.field] && runtimeFields.has(fm[r.field]) && String(r.old_value ?? "") !== runtimeBase[fm[r.field]]) || (r?.field === "pool_gates" && Object.keys(reqPatch.pool_gates || {}).some(p => basePools.has(p) && (r.old_value?.[p]?.enabled ?? !!r.old_value?.[p]) !== basePools.get(p).gate)) || (r?.field === "pool_usage_weights" && Object.keys(reqPatch.pool_usage_weights || {}).some(p => basePools.has(p) && Number(r.old_value?.[p] ?? 1) !== basePools.get(p).weight)) || (r?.field === "swimlanes" && runtimeFields.has("swimlanes-json") && JSON.stringify(r.old_value || [], null, 2) !== runtimeBase["swimlanes-json"]) || (r?.field === "workflow_stages" && runtimeFields.has("stages-json") && JSON.stringify(r.old_value || [], null, 2) !== runtimeBase["stages-json"]));
    if (sameFieldDrift || (!runtimeFields.size && !dirtyPools.size && baseSha !== undefined && result.base_sha256 !== baseSha)) { notifyRemoteCfg(true); await refresh(); if (reqAuthEpoch !== swimlaneAuthEpoch || inViewerDomain || project !== activeProject) return; if ($("impact")) $("impact").textContent = "检测到远端配置已更新，已同步合并最新基线，请核对后重新预览"; return; }
    preview = {request: request, sha: result.base_sha256}; $("apply").disabled = false; $("impact").innerHTML = impactCards(result);
  } catch (error) { if (reqAuthEpoch !== swimlaneAuthEpoch) return; if (handlePrivilegedAuthFailure(error?.status)) return; if (seq === runtimeSeq && project === activeProject) $("impact").textContent = String(error); }
}
async function onApply() {
  if (isRtApplying() || !getBaselineReady || cfgSyncing || !preview || preview.request.project_id !== activeProject || loadedSnapshotProject !== activeProject) return;
  const reqAuthEpoch = swimlaneAuthEpoch, project = activeProject, op = {}, req = Object.assign({}, preview.request, {expected_sha256: preview.sha, project_id: project});
  runtimeApplyingOps.set(project, op); $("apply").disabled = true; cfgSyncing = true; lockRuntime(true, false);
  let ok = false, failure = null, msg = "";
  try {
    const res = await post("/api/v1/config/apply", req);
    if (reqAuthEpoch !== swimlaneAuthEpoch) return;
    if (res.applied !== true) throw Error("apply_not_applied");
    if (!okSha(res.applied_sha256)) throw Error("invalid_applied_sha256");
    if (res.target_scope !== undefined && res.target_scope !== req.target_scope) throw Error("apply_scope_mismatch");
    if (res.previous_sha256 !== undefined && res.previous_sha256 !== req.expected_sha256) throw Error("apply_previous_sha_mismatch");
    const rPid = res.effective_config?.effective?.project_id ?? res.effective_config?.project_id;
    if (req.target_scope === "project" && project && typeof rPid === "string" && rPid !== project) throw Error("apply_project_mismatch");
    msg = "已应用" + matrixSyncSuffix(res.matrix_sync);
    rtApplyNotices.set(project, {sha: res.applied_sha256, scope: req.target_scope, digest: res.effective_config?.effective_digest || res.matrix_sync?.config_digest || "", msg, failed: !!(res.matrix_sync && res.matrix_sync.status && res.matrix_sync.status !== "synced")});
    ok = true;
  } catch (error) { failure = error; }
  finally { if (runtimeApplyingOps.get(project) === op) runtimeApplyingOps.delete(project); }
  if (reqAuthEpoch !== swimlaneAuthEpoch) return;
  if (failure && handlePrivilegedAuthFailure(failure?.status)) return;
  if (project !== activeProject) return;
  if (ok) { preview = null; dirty = runtimeDirty = false; getBaselineReady = false; runtimeFields.clear(); dirtyPools.clear(); conflictFields.clear(); reloadArchify(); $("impact").textContent = msg; await refresh(); if (reqAuthEpoch !== swimlaneAuthEpoch || inViewerDomain || project !== activeProject) return; if ($("impact")) $("impact").textContent = msg; }
  else { cfgSyncing = false; lockRuntime(false, false); $("impact").textContent = String(failure); if (!getBaselineReady) refresh().catch(() => {}); }
}
"""
