"""Clean Precision Editorial shell CSS and Chrome Tracing canvas styles.

Pure Layer 6 UI asset module (standard library only, zero internal imports).
"""

_TOKENS_CSS = """:root {
  --bg: #f6f7f9;
  --surface: #ffffff;
  --surface-subtle: #f1f3f6;
  --panel: var(--surface);
  --panel-2: var(--surface-subtle);
  --ink: #111827;
  --ink-secondary: #4b5563;
  --muted: #4b5563;
  --border: #e2e8f0;
  --line: var(--border);
  --hairline: 1px solid #e2e8f0;
  --accent: #0284c7;
  --accent-ink: #0369a1;
  --accent-soft: #e0f2fe;
  --status-ok: #047857;
  --status-ok-bg: #ecfdf5;
  --status-warn: #92400e;
  --status-warn-bg: #fffbeb;
  --status-err: #b91c1c;
  --status-err-bg: #fef2f2;
  --status-info: #0369a1;
  --status-info-bg: #e0f2fe;
  --status-unknown: #475569;
  --status-unknown-bg: #f1f3f6;
  --space-1: 4px;
  --space-2: 8px;
  --space-3: 12px;
  --space-4: 16px;
  --space-5: 24px;
  --text-xs: 0.75rem;
  --text-sm: 0.875rem;
  --text-base: 1rem;
  --text-lg: 1.25rem;
  --radius-sm: 6px;
  --radius-md: 10px;
  --radius-pill: 9999px;
  --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.06);
  --shadow-pop: 0 12px 32px rgba(15, 23, 42, 0.16), 0 2px 6px rgba(15, 23, 42, 0.08);
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", system-ui, sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

[data-theme="dark"],
body.dark {
  --bg: #0b0f17;
  --surface: #121826;
  --surface-subtle: #1a2234;
  --panel: var(--surface);
  --panel-2: var(--surface-subtle);
  --ink: #f1f5f9;
  --ink-secondary: #94a3b8;
  --muted: #94a3b8;
  --border: #263248;
  --line: var(--border);
  --hairline: 1px solid #263248;
  --accent: #0284c7;
  --accent-ink: #38bdf8;
  --accent-soft: rgba(56, 189, 248, 0.16);
  --status-ok: #34d399;
  --status-ok-bg: rgba(16, 185, 129, 0.16);
  --status-warn: #fbbf24;
  --status-warn-bg: rgba(245, 158, 11, 0.16);
  --status-err: #f87171;
  --status-err-bg: rgba(239, 68, 68, 0.16);
  --status-info: #38bdf8;
  --status-info-bg: rgba(56, 189, 248, 0.16);
  --status-unknown: #94a3b8;
  --status-unknown-bg: #1a2234;
  --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35);
  --shadow-pop: 0 16px 40px rgba(0, 0, 0, 0.55), 0 0 0 1px #263248;
}

*,
*::before,
*::after {
  box-sizing: border-box;
}

html,
body {
  max-width: 100%;
  overflow-x: clip;
  background: var(--bg);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-base);
  line-height: 1.45;
}

.kpi-value,
.kpi-card,
.pill-count,
.safety-bubble-count,
.timestamp,
.trace-duration,
.trace-time-axis,
.trace-diag-count,
.trace-timestamp {
  font-variant-numeric: tabular-nums;
}

@media (prefers-reduced-motion: reduce) {
  *,
  *::before,
  *::after,
  .pulse,
  .trace-flow-active,
  .trace-bar {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
}"""

_HEADER_AND_KPI_CSS = """header.topbar {
  min-height: 52px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: nowrap;
  padding: var(--space-2) var(--space-4);
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  max-width: 100%;
  min-width: 0;
  overflow: visible;
}

.project-summary {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: var(--space-2);
  min-width: 0;
  flex: 1 1 auto;
}

#topbar-actions {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: var(--space-2);
  min-width: 0;
}

#project-todo-pill,
.topbar-todo-pill,
.topbar-sched-pill,
#topbar-scheduler-shortcut {
  cursor: pointer;
  font-family: var(--font-sans);
}

#project-todo-pill,
.topbar-todo-pill {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
  color: var(--status-warn);
}

#project-todo-pill[hidden] {
  display: none !important;
}

#topbar-scheduler-shortcut,
.topbar-sched-pill {
  border-color: var(--border);
  background: var(--surface-subtle);
  color: var(--ink);
}

.topbar-expert-menu {
  position: relative;
}

.topbar-expert-trigger {
  list-style: none;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  padding: 2px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface-subtle);
  color: var(--ink-secondary);
  font-size: var(--text-xs);
  font-weight: 600;
  white-space: nowrap;
}

.topbar-expert-trigger::-webkit-details-marker {
  display: none;
}

.topbar-expert-menu[open] .topbar-expert-trigger {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--accent-ink);
}

.topbar-expert-popover {
  position: absolute;
  right: 0;
  top: calc(100% + var(--space-1));
  z-index: 1100;
  min-width: 260px;
  max-width: min(360px, calc(100vw - 32px));
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  background: var(--surface);
  color: var(--ink);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-pop);
}

.topbar-expert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  min-width: 0;
  font-size: var(--text-xs);
}

.topbar-expert-row .badge {
  max-width: 60%;
  overflow: hidden;
  text-overflow: ellipsis;
}

.topbar-expert-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-2);
}

.flow-subtabs {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin: 0 0 var(--space-3);
}

.flow-toolbar-links {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin-left: auto;
}

.flow-link-btn {
  display: inline-flex;
  align-items: center;
  padding: 4px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  font-weight: 600;
  text-decoration: none;
  white-space: nowrap;
  cursor: pointer;
}

.flow-link-btn:hover {
  background: var(--surface-subtle);
  border-color: var(--accent);
  color: var(--accent-ink);
}

.mobile-subtabs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin: 0 0 var(--space-3);
}

.mobile-subtab {
  padding: var(--space-1) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface-subtle);
  color: var(--ink-secondary);
  font-family: var(--font-sans);
  font-size: var(--text-sm);
  font-weight: 600;
  cursor: pointer;
}

.mobile-subtab.is-active {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--accent-ink);
}

.mobile-subview.hidden {
  display: none !important;
}

.workbench-decision-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin: 0 0 var(--space-3);
  padding: var(--space-2) var(--space-3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

#workbench-decision-bar button {
  padding: var(--space-1) var(--space-3);
  border: 1px solid var(--accent);
  border-radius: var(--radius-sm);
  background: var(--accent-soft);
  color: var(--accent-ink);
  font-family: var(--font-sans);
  font-weight: 600;
  cursor: pointer;
}

body.ui-simple #topbar-expert-menu, body.ui-simple #topbar-scheduler-shortcut, body.ui-simple #archify-spec-link, body.ui-simple #btn-trace-open-cost-diagnostics { display: none !important; }

.topbar-brand,
.topbar-actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}

.topbar-pill,
header.topbar .badge {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: 2px var(--space-2);
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: var(--ink-secondary);
  font-size: var(--text-xs);
  font-weight: 600;
  white-space: nowrap;
}

/* Hide redundant quick bar visually while keeping #project-quick-bar in DOM for JS compatibility */
.project-quick-bar { display: none; }

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: var(--space-2);
  margin-bottom: var(--space-3);
  min-width: 0;
}

.kpi-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: var(--space-2) var(--space-3);
  min-width: 0;
  box-shadow: var(--shadow-sm);
}

.kpi-label {
  color: var(--muted);
  font-size: var(--text-xs);
  font-weight: 500;
}

.kpi-value {
  color: var(--ink);
  font-size: var(--text-lg);
  font-weight: 700;
  line-height: 1.25;
}

@media (min-width: 768px) {
  header.topbar {
    max-height: 60px;
  }
}

@media (max-width: 767px) {
  header.topbar.more-open {
    max-height: none;
  }

  header.topbar {
    flex-wrap: wrap;
    padding: var(--space-2) var(--space-3);
    gap: var(--space-2);
  }

  .kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (min-width: 768px) and (max-width: 1023px) {
  header.topbar {
    gap: var(--space-2);
    padding: var(--space-2) var(--space-3);
  }

  .topbar h1 {
    max-width: 140px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  #project-switcher {
    max-width: 120px;
  }

  #project-todo-pill,
  #topbar-scheduler-shortcut {
    max-width: 140px;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  #topbar-actions {
    gap: var(--space-1);
  }

  #topbar-actions button {
    padding: 4px var(--space-2);
  }
}"""

_SAFETY_BUBBLE_CSS = """#simple-safety-alerts {
  position: fixed;
  right: 16px;
  bottom: calc(16px + env(safe-area-inset-bottom, 0px));
  z-index: 1200;
  max-width: min(420px, calc(100vw - 32px));
  margin: 0;
  padding: 0;
  border: 0;
  background: transparent;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: var(--space-2);
  pointer-events: none;
}

#simple-safety-alerts > * {
  pointer-events: auto;
}

#simple-safety-alerts[data-empty="1"] {
  display: none !important;
}

.safety-bubble-trigger {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  min-height: 36px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  font-weight: 600;
  line-height: 1.2;
  box-shadow: var(--shadow-pop);
  cursor: pointer;
  max-width: 100%;
}

.safety-bubble-trigger:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.safety-bubble-dot {
  width: 8px;
  height: 8px;
  border-radius: var(--radius-pill);
  background: var(--status-warn);
  flex-shrink: 0;
}

.safety-bubble-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: var(--radius-pill);
  background: var(--surface-subtle);
  color: var(--ink);
  font-size: var(--text-xs);
}

#simple-safety-alerts[data-alert-state="error"] .safety-bubble-trigger {
  border-color: var(--status-err);
  background: var(--status-err-bg);
  color: var(--status-err);
}

#simple-safety-alerts[data-alert-state="error"] .safety-bubble-dot {
  background: var(--status-err);
}

#simple-safety-alerts[data-alert-state="error"] .safety-bubble-trigger:empty::after {
  content: "\u5b89\u5168\u72b6\u6001\u6682\u4e0d\u53ef\u6838\u9a8c";
}

#simple-safety-alerts[data-alert-state="warn"] .safety-bubble-trigger {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
  color: var(--status-warn);
}

#simple-safety-alerts[data-alert-state="ok"] .safety-bubble-dot {
  background: var(--status-ok);
}

#simple-safety-alerts .safety-bubble-popover,
#simple-safety-alerts[data-expanded="0"] .safety-bubble-popover {
  display: none;
}

#simple-safety-alerts[data-expanded="1"] .safety-bubble-popover {
  display: block;
  width: min(420px, calc(100vw - 32px));
  max-height: min(60vh, 420px);
  overflow-y: auto;
  background: var(--surface);
  color: var(--ink);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-pop);
  padding: var(--space-3) var(--space-4);
  font-size: var(--text-sm);
}

@media (max-width: 767px) {
  #simple-safety-alerts {
    right: 12px;
    bottom: calc(74px + env(safe-area-inset-bottom, 0px));
    max-width: calc(100vw - 24px);
  }

  #simple-safety-alerts[data-expanded="1"] .safety-bubble-popover {
    width: calc(100vw - 24px);
  }
}"""

_LAYOUT_SHELL_CSS = """/* Master-detail split layout */
.master-detail-grid {
  display: grid;
  grid-template-columns: 300px minmax(0, 1fr);
  gap: var(--space-4);
  align-items: start;
  min-width: 0;
  max-width: 100%;
}

.master-detail-list {
  min-width: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.master-detail-pane {
  min-width: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: var(--space-4);
}

/* 5-group settings secondary sidebar (all 5 panes remain mounted to preserve drafts) */
.settings-shell {
  display: grid;
  grid-template-columns: 220px minmax(0, 1fr);
  gap: var(--space-4);
  align-items: start;
  min-width: 0;
  max-width: 100%;
}

.settings-sidebar {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: var(--space-2);
}

.settings-nav-btn {
  display: flex;
  align-items: center;
  width: 100%;
  padding: var(--space-2) var(--space-3);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--ink-secondary);
  font-family: var(--font-sans);
  font-size: var(--text-sm);
  font-weight: 500;
  text-align: left;
  cursor: pointer;
  white-space: nowrap;
}

.settings-nav-btn:hover {
  background: var(--surface-subtle);
  color: var(--ink);
}

.settings-nav-btn.is-active {
  background: var(--accent-soft);
  color: var(--accent-ink);
  font-weight: 600;
}

[data-theme="dark"] .settings-nav-btn.is-active,
body.dark .settings-nav-btn.is-active {
  background: var(--accent-soft);
  color: var(--accent-ink);
  border-color: var(--accent);
}

.settings-content {
  min-width: 0;
}

.settings-pane {
  display: none;
  min-width: 0;
}

.settings-pane.is-active {
  display: grid;
  gap: var(--space-4);
}

@media (max-width: 900px) {
  .master-detail-grid,
  .settings-shell {
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-3);
  }

  .settings-sidebar {
    flex-direction: row;
    overflow-x: auto;
    max-width: 100%;
  }

  .settings-nav-btn {
    width: auto;
    flex-shrink: 0;
  }
}"""

_TRACE_CANVAS_CSS = """.trace-shell {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: var(--space-3);
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
}

.trace-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
  padding-bottom: var(--space-2);
  border-bottom: 1px solid var(--border);
  min-width: 0;
}

.trace-filter-group,
.trace-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  min-width: 0;
}

.trace-filter-chip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: 3px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface-subtle);
  color: var(--ink);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  cursor: pointer;
  max-width: 100%;
}

.trace-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 30px;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}

.trace-btn:hover:not(:disabled) {
  background: var(--surface-subtle);
}

.trace-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.trace-btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.trace-btn-primary {
  border-color: var(--accent-ink);
  background: var(--accent-ink);
  color: var(--surface);
}

.trace-select {
  min-height: 30px;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
}

.trace-select:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.trace-btn-primary:hover:not(:disabled) {
  opacity: 0.92;
  background: var(--accent-ink);
}

.trace-diagnostics {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  background: var(--surface-subtle);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  font-size: var(--text-xs);
  min-width: 0;
}

.trace-diag-pill {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: 2px var(--space-2);
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--ink-secondary);
}

.trace-diag-pill.trace-diag-warn {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
  color: var(--status-warn);
  font-weight: 600;
}

.trace-status-text {
  margin-left: auto;
  color: var(--muted);
  font-size: var(--text-xs);
}

.trace-drift-banner {
  display: none;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
  width: 100%;
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--status-warn);
  border-radius: var(--radius-sm);
  background: var(--status-warn-bg);
  color: var(--status-warn);
  font-size: var(--text-xs);
  font-weight: 600;
}

.trace-drift-banner[hidden] {
  display: none;
}

.trace-drift-banner.is-visible {
  display: flex;
}

#trace-completion-stats {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  min-width: 0;
}

.trace-stats-chip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: 2px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface);
  color: var(--ink-secondary);
  font-size: var(--text-xs);
  max-width: 100%;
}

.trace-stats-chip strong {
  color: var(--ink);
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}

.trace-stats-chip.is-unknown strong {
  color: var(--muted);
  font-style: italic;
}

.trace-stats-chip.is-redacted {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
  color: var(--status-warn);
}

.trace-stats-chip.is-error {
  border-color: var(--status-err);
  background: var(--status-err-bg);
  color: var(--status-err);
}

.trace-stats-group,
[data-stats-group] {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1);
  min-width: 0;
  max-width: 100%;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink-secondary);
  box-sizing: border-box;
}

[data-stats-group="slice_task"] {
  border-left: 3px solid var(--accent);
  background: var(--accent-soft);
  color: var(--accent-ink);
}

[data-stats-group="dispatch_group"] {
  border-left: 3px solid var(--status-info);
  background: var(--status-info-bg);
  color: var(--ink-secondary);
}

[data-stats-group] > .trace-stats-group-title,
[data-stats-group] > .trace-stats-label,
.trace-stats-group-title {
  flex: 1 1 100%;
  min-width: 0;
  font-size: 10px;
  font-weight: 700;
  color: var(--ink-secondary);
  overflow-wrap: anywhere;
}

[data-stats-group] .trace-stats-chip {
  flex: 0 1 auto;
  min-width: 0;
}

.trace-canvas-column {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
  max-width: 100%;
}

.trace-untimed-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1);
  padding: var(--space-2);
  border: 1px dashed var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  min-width: 0;
}

.trace-untimed-strip[hidden] {
  display: none;
}

.trace-untimed-strip-title {
  color: var(--muted);
  font-size: var(--text-xs);
  font-weight: 600;
}

.trace-untimed-chip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  max-width: 100%;
  padding: 3px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  cursor: pointer;
}

.trace-untimed-chip.is-selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft);
}

.trace-untimed-chip.is-flow-linked {
  border-color: var(--accent);
}

.trace-untimed-chip.is-dimmed {
  opacity: 0.45;
}

.trace-untimed-chip-meta {
  color: var(--muted);
}

.trace-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 340px;
  gap: var(--space-3);
  align-items: start;
  min-width: 0;
  max-width: 100%;
}

.trace-tracks {
  position: relative;
  min-width: 0;
  max-width: 100%;
  overflow-x: auto;
  overflow-y: hidden;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg);
  -webkit-overflow-scrolling: touch;
}

.trace-tracks-inner {
  position: relative;
  min-width: 100%;
}

.trace-time-axis {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  padding: var(--space-1) var(--space-2);
  margin-left: 148px;
  border-bottom: 1px solid var(--border);
  background: var(--surface-subtle);
  color: var(--muted);
  font-family: var(--font-mono);
  font-size: var(--text-xs);
}

.trace-axis-ticks {
  display: flex;
  flex: 1 1 auto;
  justify-content: space-between;
  gap: var(--space-2);
}

.trace-axis-summary {
  color: var(--muted);
  white-space: nowrap;
}

.trace-rows-wrap {
  position: relative;
}

.trace-flow-svg {
  position: absolute;
  top: 0;
  left: 148px;
  width: calc(100% - 148px);
  height: 100%;
  pointer-events: none;
  z-index: 2;
}

.trace-flow-path {
  fill: none;
  stroke: var(--accent);
}

.trace-track-row {
  display: grid;
  grid-template-columns: 148px minmax(0, 1fr);
  align-items: stretch;
  min-height: 38px;
  border-bottom: 1px solid var(--border);
}

.trace-track-row:last-child {
  border-bottom: 0;
}

.trace-track-label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-1);
  padding: var(--space-1) var(--space-2);
  background: var(--surface);
  border-right: 1px solid var(--border);
  color: var(--ink);
  font-family: var(--font-mono);
  font-size: 11px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trace-track-label > span:first-child {
  flex: 1 1 auto;
  min-width: 0;
  font-size: 11px;
  line-height: 1.25;
  max-height: 36px;
  overflow: hidden;
  white-space: normal;
  overflow-wrap: anywhere;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.trace-track-lane {
  position: relative;
  min-height: 38px;
  min-width: 0;
  background: var(--bg);
}

.trace-bar,
.trace-span-bar {
  position: absolute;
  top: 8px;
  height: 22px;
  box-sizing: border-box;
  min-width: 12px;
  padding: 0 3px;
  border: 1px solid transparent;
  border-radius: 4px;
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-1);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  font-family: var(--font-sans);
  font-size: 11px;
  font-weight: 600;
  color: var(--surface);
  background: var(--status-unknown);
  cursor: pointer;
  z-index: 1;
  transition: opacity 0.12s ease, box-shadow 0.12s ease;
}

.trace-bar[data-status="ok"] { background: var(--status-ok); }
.trace-bar[data-status="error"] { background: var(--status-err); }
.trace-bar[data-status="running"] { background: var(--status-info); }
.trace-bar[data-status="warn"] { background: var(--status-warn); }
.trace-bar[data-status="unknown"] { background: var(--status-unknown); }

.trace-bar.is-selected {
  box-shadow: 0 0 0 2px var(--surface), 0 0 0 4px var(--accent);
  z-index: 4;
}

.trace-bar.is-flow-linked {
  box-shadow: 0 0 0 2px var(--accent);
  z-index: 3;
}

.trace-bar.is-dimmed {
  opacity: 0.35;
}

.trace-bar-label {
  overflow: hidden;
  text-overflow: ellipsis;
}

.trace-bar-dur {
  opacity: 0.92;
  font-family: var(--font-mono);
  flex-shrink: 0;
}

.trace-inspector {
  min-width: 0;
  max-width: 100%;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: var(--space-3);
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  font-size: var(--text-xs);
}

.trace-inspector-header {
  border-bottom: 1px solid var(--border);
  padding-bottom: var(--space-2);
}

.trace-inspector-title {
  margin: 0;
  font-size: var(--text-sm);
  font-weight: 700;
  color: var(--ink);
  word-break: break-word;
}

.trace-inspector-section {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.trace-section-heading {
  margin: 0;
  color: var(--muted);
  font-size: var(--text-xs);
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.03em;
}

.trace-kv-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.trace-kv-row {
  display: grid;
  grid-template-columns: 132px minmax(0, 1fr);
  gap: var(--space-2);
  align-items: start;
  padding: 2px 0;
  border-bottom: 1px dashed var(--border);
}

.trace-kv-key {
  color: var(--muted);
  font-family: var(--font-mono);
  word-break: break-word;
}

.trace-kv-val {
  color: var(--ink);
  font-family: var(--font-mono);
  word-break: break-word;
}

.trace-unknown-val {
  color: var(--muted);
  font-style: italic;
}

.trace-evidence-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-1);
}

.trace-evidence-badge {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--status-unknown-bg);
  color: var(--status-unknown);
  min-width: 0;
}

.trace-evidence-badge.is-present {
  border-color: var(--status-ok);
  background: var(--status-ok-bg);
  color: var(--status-ok);
}

.trace-evidence-badge.is-missing {
  border-color: var(--status-err);
  background: var(--status-err-bg);
  color: var(--status-err);
}

.trace-evidence-badge.is-unknown {
  border-color: var(--border);
  background: var(--status-unknown-bg);
  color: var(--status-unknown);
}

.trace-evidence-key {
  font-family: var(--font-mono);
  font-size: 10px;
  word-break: break-word;
}

.trace-evidence-val {
  font-weight: 700;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trace-flow-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.trace-flow-item {
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  word-break: break-word;
}

.trace-flow-rel {
  font-weight: 700;
  color: var(--accent-ink);
  font-family: var(--font-mono);
}

.trace-empty-state {
  padding: var(--space-4);
  color: var(--muted);
  font-size: var(--text-sm);
  text-align: center;
}

#plan-review-diagnostic-banner {
  border: 1px solid var(--status-warn);
  border-radius: var(--radius-sm);
  background: var(--status-warn-bg);
  color: var(--status-warn);
  padding: var(--space-2) var(--space-3);
  font-size: var(--text-xs);
  font-weight: 600;
}

#plan-review-diagnostic-banner[hidden] {
  display: none;
}

#plan-review-load-more {
  padding: var(--space-1) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface-subtle);
  color: var(--ink);
  font-size: var(--text-xs);
  cursor: pointer;
}

#plan-review-load-more[hidden] {
  display: none;
}

#plan-review-pagination-info {
  color: var(--muted);
  font-size: var(--text-xs);
}

@media (max-width: 960px) {
  .trace-workspace {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 767px) {
  .trace-shell {
    padding: var(--space-2);
  }

  .trace-time-axis {
    margin-left: 0;
  }

  .trace-flow-svg {
    display: none;
  }

  .trace-track-row {
    grid-template-columns: minmax(0, 1fr);
  }

  .trace-track-label {
    border-right: 0;
    border-bottom: 1px dashed var(--border);
  }

  .trace-track-label > span:first-child {
    font-size: 11px;
    line-height: 1.25;
    max-height: 36px;
    overflow: hidden;
  }

  .trace-kv-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 2px;
  }

  .trace-evidence-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .trace-status-text {
    margin-left: 0;
    width: 100%;
  }
}"""


_TRACE_SEMANTIC_CSS = """.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.trace-bar[data-density="compact"] .trace-bar-label,
.trace-bar[data-density="compact"] .trace-bar-dur,
.trace-bar[data-density="label"] .trace-bar-dur {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.trace-bar[data-density="label"] .trace-bar-label,
.trace-bar[data-density="full"] .trace-bar-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trace-bar[data-density="full"] .trace-bar-dur {
  display: inline-flex;
  flex-shrink: 0;
}

/* External adjacent semantic labels: non-focusable, clickable, same row as the bar. */
.trace-ext-label {
  position: absolute;
  top: 8px;
  height: 22px;
  box-sizing: border-box;
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: 0 var(--space-2);
  border: 1px dashed var(--border);
  border-radius: 4px;
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 11px;
  font-weight: 600;
  overflow: hidden;
  white-space: nowrap;
  cursor: pointer;
  z-index: 2;
}

.trace-ext-label.is-left {
  justify-content: flex-end;
  text-align: right;
}

.trace-ext-text {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ink);
}

.trace-ext-dur {
  flex-shrink: 0;
  color: var(--muted);
  font-family: var(--font-mono);
  font-size: 10px;
}

.trace-ext-label.is-selected {
  border-style: solid;
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent);
  z-index: 4;
}

.trace-ext-label.is-flow-linked {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px var(--accent);
  z-index: 3;
}

.trace-ext-label.is-dimmed {
  opacity: 0.35;
}

.trace-bar[data-has-ext-label="1"] .trace-bar-label,
.trace-bar[data-has-ext-label="1"] .trace-bar-dur {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.trace-compact-gap {
  position: absolute;
  top: 0;
  height: 100%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--muted);
  font-family: var(--font-mono);
  font-size: 10px;
  background: var(--surface-subtle);
  border-left: 1px dashed var(--border);
  border-right: 1px dashed var(--border);
  pointer-events: none;
}

#trace-layout-mode {
  max-width: 120px;
}

#trace-span-table-wrap {
  overflow-x: auto;
  max-width: 100%;
  min-width: 0;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  -webkit-overflow-scrolling: touch;
}

#trace-span-table-wrap[hidden] {
  display: none;
}

.trace-span-table {
  width: 100%;
  min-width: 0;
  table-layout: fixed;
  border-collapse: collapse;
  font-size: var(--text-xs);
  font-variant-numeric: tabular-nums;
}

.trace-span-table th:nth-child(1) { width: 22%; }
.trace-span-table th:nth-child(2) { width: 13%; }
.trace-span-table th:nth-child(3) { width: 10%; }
.trace-span-table th:nth-child(4) { width: 12%; }
.trace-span-table th:nth-child(5) { width: 14%; }
.trace-span-table th:nth-child(6) { width: 13%; }
.trace-span-table th:nth-child(7) { width: 16%; }

.trace-role-cell {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 6px;
  align-items: center;
  min-width: 0;
}

.trace-span-table th,
.trace-span-table td {
  padding: 5px 6px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: top;
  white-space: normal;
  overflow-wrap: anywhere;
}

.trace-span-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: var(--surface-subtle);
  color: var(--muted);
  font-weight: 700;
}

.trace-span-row {
  cursor: pointer;
}

.trace-span-row:hover {
  background: var(--surface-subtle);
}

.trace-span-row.is-selected {
  background: var(--accent-soft);
  box-shadow: inset 3px 0 0 var(--accent);
}

.trace-span-title {
  display: block;
  font-weight: 600;
  color: var(--ink);
}

.trace-span-subtitle {
  display: block;
  color: var(--muted);
  font-size: 10px;
}

.trace-span-title,
.trace-span-subtitle,
.trace-span-pool,
.trace-span-model,
.trace-span-time {
  white-space: normal;
  overflow-wrap: anywhere;
}

.trace-span-time {
  display: block;
  font-family: var(--font-mono);
  color: var(--ink-secondary);
}

.trace-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--status-unknown-bg);
  color: var(--status-unknown);
  font-size: 10px;
  font-weight: 600;
  white-space: nowrap;
}

.trace-badge.is-ok {
  border-color: var(--status-ok);
  background: var(--status-ok-bg);
  color: var(--status-ok);
}

.trace-badge.is-info {
  border-color: var(--status-info);
  background: var(--status-info-bg);
  color: var(--status-info);
}

.trace-badge.is-warn {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
  color: var(--status-warn);
}

.trace-badge.is-err {
  border-color: var(--status-err);
  background: var(--status-err-bg);
  color: var(--status-err);
}

.trace-verdict-badge,
.trace-verdict-chip {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
  max-width: 100%;
  padding: 1px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--status-unknown-bg);
  color: var(--status-unknown);
  font-size: 10px;
  font-weight: 600;
  line-height: 1.25;
  white-space: nowrap;
}

.trace-verdict-badge.is-pass,
.trace-verdict-badge.is-ok,
.trace-verdict-chip.is-pass,
.trace-verdict-chip.is-ok {
  border-color: var(--status-ok);
  background: var(--status-ok-bg);
  color: var(--status-ok);
}

.trace-verdict-badge.is-block,
.trace-verdict-badge.is-err,
.trace-verdict-chip.is-block,
.trace-verdict-chip.is-err {
  border-color: var(--status-err);
  background: var(--status-err-bg);
  color: var(--status-err);
}

.trace-verdict-badge.is-warn,
.trace-verdict-badge.is-changes,
.trace-verdict-chip.is-warn,
.trace-verdict-chip.is-changes {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
  color: var(--status-warn);
}

.trace-inspector-subtitle {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1);
  margin-top: var(--space-1);
  color: var(--muted);
  font-size: var(--text-xs);
}

.trace-task-context {
  gap: var(--space-1);
  padding: var(--space-2);
  border: 1px solid var(--accent-soft);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
}

.trace-task-context[hidden] {
  display: none;
}

.trace-task-context-title {
  font-size: var(--text-sm);
  font-weight: 700;
  color: var(--ink);
  word-break: break-word;
}

.trace-task-context-subtitle {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1);
  color: var(--ink-secondary);
}

.trace-task-context .trace-kv-row {
  grid-template-columns: 108px minmax(0, 1fr);
}

.trace-jump-btn {
  align-self: flex-start;
  padding: var(--space-1) var(--space-3);
  border: 1px solid var(--accent);
  border-radius: var(--radius-sm);
  background: var(--accent-soft);
  color: var(--accent-ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  font-weight: 700;
  cursor: pointer;
}

.trace-jump-btn:hover {
  background: var(--accent);
  color: var(--surface);
}

.trace-jump-notice,
#trace-jump-notice {
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--status-warn);
  border-radius: var(--radius-sm);
  background: var(--status-warn-bg);
  color: var(--status-warn);
  font-size: 10px;
  word-break: break-word;
}

.trace-jump-notice[hidden],
#trace-jump-notice[hidden] {
  display: none;
}
"""

_TRACE_TASK_DAG_CSS = """/* WP-U1 Task-Granularity Trace Bar, DAG Canvas, Banners & Mobile Stepper */
.trace-task-bar {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  min-width: 0;
  max-width: 100%;
}

.trace-task-bar-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
  min-width: 0;
}

.trace-mode-tabs {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-1);
}

.trace-mode-btn {
  min-height: 32px;
  padding: var(--space-1) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface);
  color: var(--ink-secondary);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}

.trace-mode-btn.is-active {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--accent-ink);
}

.trace-mode-btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.trace-task-header-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  min-width: 0;
  font-size: var(--text-xs);
  color: var(--ink-secondary);
}

.trace-task-header-title {
  font-size: var(--text-sm);
  font-weight: 700;
  color: var(--ink);
  word-break: break-word;
}

.trace-task-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  font-size: var(--text-xs);
  min-width: 0;
}

.trace-task-summary[hidden] {
  display: none;
}

.trace-task-summary-chip,
.trace-task-usage-chip,
.trace-usage-chip {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  min-width: 0;
  max-width: 100%;
  padding: 2px var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  background: var(--surface-subtle);
  color: var(--ink-secondary);
  font-size: 10px;
  line-height: 1.25;
  overflow-wrap: anywhere;
}

.trace-task-summary-chip strong,
.trace-task-usage-chip strong,
.trace-usage-chip strong {
  color: var(--ink);
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}

.trace-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--status-info);
  border-radius: var(--radius-sm);
  background: var(--status-info-bg);
  color: var(--status-info);
  font-size: var(--text-xs);
  font-weight: 600;
}

.trace-banner[hidden] {
  display: none;
}

.trace-banner.is-warn {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
  color: var(--status-warn);
}

.trace-banner.is-err {
  border-color: var(--status-err);
  background: var(--status-err-bg);
  color: var(--status-err);
}

.trace-banner-actions {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-1);
}

.trace-sensitive-mask {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
  padding: var(--space-3);
  border: 1px solid var(--status-warn);
  border-radius: var(--radius-sm);
  background: var(--status-warn-bg);
  color: var(--status-warn);
  font-size: var(--text-sm);
  font-weight: 600;
}

.trace-sensitive-mask[hidden] {
  display: none;
}

.trace-shell.is-masked > :not(#trace-sensitive-mask) {
  display: none !important;
}

.trace-shell.is-masked #trace-sensitive-mask,
.trace-shell.is-masked #trace-sensitive-mask #trace-mask-recheck-btn {
  display: inline-flex !important;
  visibility: visible !important;
}

.trace-history-drawer {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  min-width: 0;
}

.trace-history-drawer[hidden] {
  display: none;
}

.trace-history-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}

.trace-input {
  min-height: 30px;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  min-width: 0;
}

.trace-history-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  max-height: 260px;
  overflow-y: auto;
}

.trace-history-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
  width: 100%;
  padding: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  text-align: left;
  cursor: pointer;
}

.trace-history-item.is-selected {
  border-color: var(--accent);
  background: var(--accent-soft);
}

.trace-project-7d-stats {
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
  padding: var(--space-1) var(--space-2);
  min-width: 0;
}

.trace-project-7d-summary {
  cursor: pointer;
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ink-secondary);
  padding: var(--space-1);
}

.trace-diag-sources {
  width: 100%;
  font-size: var(--text-xs);
  color: var(--ink-secondary);
}

.trace-diag-sources summary {
  cursor: pointer;
  font-weight: 600;
}

.trace-diag-source-list {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1);
  margin-top: var(--space-1);
}

.trace-dag-section {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  padding: var(--space-2) var(--space-3);
  min-width: 0;
  max-width: 100%;
}

.trace-dag-section[hidden] {
  display: none;
}

.trace-dag-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.trace-dag-title {
  margin: 0;
  font-size: var(--text-sm);
  font-weight: 700;
  color: var(--ink);
}

.trace-dag-legend {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-2);
  font-size: 11px;
  color: var(--ink-secondary);
}

.trace-dag-controls {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--space-1);
}

.trace-dag-body[hidden] {
  display: none;
}

.trace-dag-graph-wrap {
  position: relative;
  overflow-x: auto;
  overflow-y: hidden;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg);
  padding: var(--space-2);
  min-width: 0;
  max-width: 100%;
  -webkit-overflow-scrolling: touch;
}

.trace-dag-graph-wrap[hidden] {
  display: none;
}

.trace-dag-stage {
  position: relative;
}

.trace-dag-svg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  overflow: visible;
  pointer-events: none;
  z-index: 1;
}

.trace-dag-edge-hit {
  fill: none;
  stroke: transparent;
  stroke-width: 14;
  cursor: pointer;
  pointer-events: stroke;
}

.trace-dag-edge {
  fill: none;
  stroke: var(--accent);
  stroke-width: 2;
  transition: opacity 0.12s ease;
}

.trace-dag-edge[data-edge-state="pending"] {
  stroke: var(--status-warn);
  stroke-dasharray: 6 4;
}

.trace-dag-edge[data-edge-state="unknown"] {
  stroke: var(--status-unknown);
  stroke-dasharray: 2 3;
}

.trace-dag-edge[data-edge-rel="triggers"] {
  stroke: var(--status-err);
}

.trace-dag-edge.is-selected {
  stroke: var(--accent-ink);
  stroke-width: 3;
}

.trace-dag-edge.is-dimmed {
  opacity: 0.25;
}

.trace-dag-edge-label {
  fill: var(--ink-secondary);
  font-family: var(--font-sans);
  font-size: 10px;
  font-weight: 600;
  pointer-events: none;
}

.trace-dag-node {
  position: absolute;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 2px;
  width: 232px;
  height: 76px;
  min-height: 76px;
  box-sizing: border-box;
  padding: 6px 8px;
  border: 1px solid var(--border);
  border-left: 4px solid var(--status-unknown);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 11px;
  text-align: left;
  cursor: pointer;
  z-index: 2;
  overflow: hidden;
  box-shadow: var(--shadow-sm);
  transition: opacity 0.12s ease, box-shadow 0.12s ease;
}

.trace-dag-node[data-status="ok"] { border-left-color: var(--status-ok); }
.trace-dag-node[data-status="error"] { border-left-color: var(--status-err); }
.trace-dag-node[data-status="running"] { border-left-color: var(--status-info); }
.trace-dag-node[data-status="warn"] { border-left-color: var(--status-warn); }

.trace-dag-node.is-selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft), 0 0 0 3px var(--accent);
  z-index: 4;
}

.trace-dag-node.is-linked {
  border-color: var(--accent);
  z-index: 3;
}

.trace-dag-node.is-dimmed {
  opacity: 0.32;
}

.trace-dag-node:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.trace-dag-node-title {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  font-weight: 700;
  color: var(--ink);
  line-height: 1.25;
  white-space: normal;
  overflow: hidden;
  overflow-wrap: anywhere;
}

.trace-dag-node-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-1);
  min-width: 0;
  font-size: 10px;
  color: var(--ink-secondary);
}

.trace-dag-node-meta > span:first-child {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trace-dag-node .trace-badge,
.trace-dag-node .trace-verdict-badge,
.trace-dag-node .trace-verdict-chip,
.trace-dag-node-meta > .trace-badge,
.trace-dag-node-meta > .trace-verdict-badge {
  flex-shrink: 0;
  white-space: nowrap;
}

.trace-dag-mobile-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.trace-dag-mobile-list[hidden] {
  display: none;
}

.trace-dep-bucket {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-subtle);
}

.trace-dep-bucket-title {
  font-size: var(--text-xs);
  font-weight: 700;
  color: var(--ink-secondary);
}

.trace-dep-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--space-1);
  width: 100%;
  min-height: 36px;
  padding: var(--space-1) var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: var(--text-xs);
  text-align: left;
  cursor: pointer;
}

.trace-dep-card.is-selected {
  border-color: var(--accent);
  background: var(--accent-soft);
}

.trace-dep-card.is-unmet {
  border-color: var(--status-warn);
  background: var(--status-warn-bg);
}

.trace-track-group-toggle {
  background: transparent;
  border: 0;
  color: inherit;
  font: inherit;
  padding: 0;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.trace-track-row.is-collapsed .trace-track-lane {
  display: none;
}

@media (max-width: 767px) {
  .trace-task-bar {
    padding: var(--space-2);
  }

  .trace-mode-btn {
    min-height: 36px;
    padding: var(--space-1) var(--space-2);
  }

  .trace-history-filters > * {
    flex: 1 1 100%;
  }

  .trace-dag-section {
    padding: var(--space-2);
  }

  .trace-dag-node {
    font-size: 11px;
    min-height: 76px;
  }

  [data-stats-group],
  .trace-stats-group {
    flex: 1 1 100%;
    width: 100%;
  }

  .trace-task-summary-chip,
  .trace-task-usage-chip,
  .trace-usage-chip {
    flex: 1 1 auto;
  }
}
"""


def get_editorial_shell_css() -> str:
    """Return the Clean Precision Editorial shell and Chrome Tracing CSS."""
    return "\n\n".join(
        (
            _TOKENS_CSS,
            _HEADER_AND_KPI_CSS,
            _SAFETY_BUBBLE_CSS,
            _LAYOUT_SHELL_CSS,
            _TRACE_CANVAS_CSS,
            _TRACE_SEMANTIC_CSS,
            _TRACE_TASK_DAG_CSS,
        )
    )
