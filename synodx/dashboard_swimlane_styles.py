"""泳道看板表现层，主题样式与对应的 SVG、节点详情绘制模板。"""

_THEME_CSS = r"""
:root {
  color-scheme: light;
  --bg: #f3f6fc; --panel: #ffffff; --panel-2: #f8fafd; --ink: #0f172a;
  --muted: #52627a; --line: #d6e0ee; --accent: #0369a1;
  --emerald: #166534; --amber: #92400e; --rose: #b91c1c; --violet: #6d28d9;
  --warning-bg: #fff7ed; --warning-text: #7c2d12; --warning-border: #fdba74;
  --danger-bg: #fef2f2; --danger-text: #991b1b; --danger-border: #fca5a5;
  --success-bg: #f0fdf4; --success-text: #166534; --success-border: #86efac;
  --primary-bg: #0369a1; --primary-hover: #075985; --on-primary: #ffffff;
  --shadow: 0 10px 28px rgba(15, 23, 42, 0.08);
  --gutter: 20px;
}
[data-theme="dark"], body.dark {
  color-scheme: dark;
  --bg: #0b1120; --panel: #111a2e; --panel-2: #17233c; --ink: #e7eef8;
  --muted: #adbed6; --line: #314361; --accent: #38bdf8;
  --emerald: #34d399; --amber: #fbbf24; --rose: #fb7185; --violet: #c4b5fd;
  --warning-bg: #2b1d0e; --warning-text: #fde68a; --warning-border: #d97706;
  --danger-bg: #2d1216; --danger-text: #fecaca; --danger-border: #dc2626;
  --success-bg: #0f291e; --success-text: #bbf7d0; --success-border: #16a34a;
  --primary-bg: #38bdf8; --primary-hover: #7dd3fc; --on-primary: #0b1220;
}
"""

_CHROME_CSS = r"""
* { box-sizing: border-box; min-width: 0; }
html, body { margin: 0; min-height: 100%; overflow-x: clip; max-width: 100%; }
body { display: block; overflow-wrap: anywhere; background: var(--bg); color: var(--ink); font: 14px/1.5 "Segoe UI", system-ui, sans-serif; }
button, input, select { font: inherit; color: inherit; }
button { cursor: pointer; }
a { color: var(--accent); }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
header.topbar, .project-summary, #topbar-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
header.topbar { padding: 10px var(--gutter); background: var(--panel); border-bottom: 1px solid var(--line); }
.project-summary { flex: 1 1 22rem; }
.topbar h1 { font-size: 1.05rem; margin: 0; }
#project-switcher, #bound-root { max-width: min(26ch, 100%); }
#bound-root { overflow: hidden; white-space: nowrap; display: inline-block; text-overflow: ellipsis; direction: rtl; }
#sidebar-toggle, #mobile-more-toggle, .mobile-heading { display: none; }
main:has(#view-mobile:not(.hidden)) .mobile-heading { display: block; margin: 14px var(--gutter) 0; font-size: 16px; }
.muted { color: var(--muted); }
.badge {
  display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px;
  border: 1px solid var(--line); border-radius: 999px; background: var(--panel-2); font-size: 12px;
}
.badge-ok { color: var(--emerald); border-color: var(--emerald); }
.badge-warn { color: var(--amber); border-color: var(--amber); }
.kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; padding: 14px var(--gutter) 0; }
.kpi-card {
  background: var(--panel); border: 1px solid var(--line); border-radius: 14px;
  padding: 12px 14px; box-shadow: var(--shadow);
}
.kpi-card span, .kpi-card small { color: var(--muted); font-size: 12px; }
.kpi-card strong { display: block; margin-top: 2px; font-size: 1.3rem; }
.tabs { display: flex; flex-wrap: wrap; gap: 8px; padding: 14px var(--gutter) 0; }
.tab-btn { border: 1px solid var(--line); background: var(--panel); border-radius: 999px; padding: 7px 12px; }
.tab-btn.active { color: var(--accent); border-color: var(--accent); background: var(--panel-2); font-weight: 650; }
.tab-pane { padding: 14px var(--gutter) 28px; }
.tab-pane.hidden { display: none; }
"""

_CANVAS_CSS = r"""
.swimlane-layout { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; }
.canvas-card { min-width: 0; padding: 12px; background: var(--panel); border: 1px solid var(--line); border-radius: 14px; }
.canvas-toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
.canvas-toolbar button, .topbar button {
  border: 1px solid var(--line); background: var(--panel-2); border-radius: 8px; padding: 6px 10px;
}
.svg-viewport { overflow: auto; border-radius: 12px; background: radial-gradient(circle, var(--line) 1px, transparent 1px) 0 0 / 22px 22px, var(--panel-2); min-height: 560px; }
.lane-bg { fill: color-mix(in srgb, var(--panel) 86%, transparent); stroke: var(--line); }
.lane-accent { fill: var(--accent); }
.lane-title { fill: var(--ink); font: 600 11px/1.2 "Segoe UI", system-ui, sans-serif; }
.lane-sep { stroke: var(--line); stroke-dasharray: 3 3; }
.phase-pill { fill: var(--violet); }
.phase-pill, .node-state { font: 600 10px/1 "Segoe UI", system-ui, sans-serif; }
.node-group { cursor: pointer; transition: opacity .18s ease; }
.node-group.dimmed { opacity: 0.22; }
.node-box { fill: var(--panel); stroke: var(--line); }
.node-running .node-box { stroke: var(--accent); stroke-width: 2; }
.node-group:hover .node-box { stroke: var(--accent); }
.node-group.selected .node-box { stroke: var(--accent); stroke-width: 2.4; }
.node-title { fill: var(--ink); font: 700 12px/1.2 "Segoe UI", system-ui, sans-serif; }
.node-sub, .node-status { fill: var(--muted); font: 10px/1.2 "Segoe UI", system-ui, sans-serif; }
.edge-path { fill: none; stroke-width: 1.75; transition: opacity .18s ease, stroke-width .18s ease; }
.edge-path.dimmed { opacity: 0.14; }
.edge-path.highlighted { stroke-width: 2.8; }
.edge-flow { fill: none; stroke-dasharray: 6 10; animation: flowpulse 1.3s linear infinite; pointer-events: none; }
.edge-flow.dimmed { opacity: 0.12; }
.edge-flow.highlighted { stroke-width: 2.8; }
.edge-cross { stroke-width: 2.6; }
@keyframes flowpulse { to { stroke-dashoffset: -32; } }
.node-dot-running { animation: dotpulse 1.4s ease-in-out infinite; }
@keyframes dotpulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
#passport-panel { min-width: 0; max-height: 760px; overflow: auto; }
.passport-card { padding: 14px; background: var(--panel); border: 1px solid var(--line); border-radius: 14px; }
.passport-card h3, .diff-card h3, .seat-card h3 { margin: 0 0 8px; font-size: 1rem; }
.chip-list { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0 10px; }
.chip { padding: 2px 8px; border-radius: 999px; background: var(--panel-2); border: 1px solid var(--line); font-size: 12px; }
.kv-list { display: grid; gap: 6px; margin: 8px 0 0; }
.kv-list div { display: grid; grid-template-columns: 108px minmax(0, 1fr); gap: 8px; }
.kv-list dt { color: var(--muted); }
.kv-list dd { margin: 0; overflow-wrap: anywhere; }
"""

_STUDIO_CSS = r"""
.studio-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
.weight-meter { height: 8px; margin-top: 6px; border-radius: 999px; background: var(--line); overflow: hidden; }
.weight-fill { height: 100%; width: 0; border-radius: inherit; background: linear-gradient(90deg, var(--accent), var(--emerald)); }
.diff-grid { display: grid; gap: 10px; }
.diff-card, .seat-card { padding: 12px 14px; background: var(--panel); border: 1px solid var(--line); border-radius: 14px; }
.seat-card p, .diff-card p { margin: 0; color: var(--muted); }
.controls { display: grid; gap: 8px; }
.controls label { display: flex; gap: 12px; justify-content: space-between; align-items: center; }
input, select { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 6px 8px; }
textarea { width: 100%; font: 12px/1.4 ui-monospace, monospace; background: var(--panel-2); color: var(--ink); border: 1px solid var(--line); border-radius: 8px; padding: 8px; }
input[type="number"] { width: 96px; }
.table-wrap { overflow: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 8px; border-bottom: 1px solid var(--line); vertical-align: middle; }
#impact, #audit-result { display: grid; gap: 10px; }
.project-quick-bar { display: flex; gap: 8px; overflow-x: auto; align-items: center; padding: 8px var(--gutter); }
.project-quick-bar { background: var(--panel); border-bottom: 1px solid var(--line); scrollbar-width: none; }
.project-quick-bar::-webkit-scrollbar { display: none; }
.proj-chip { flex: none; display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.proj-chip { background: var(--panel-2); border: 1px solid var(--line); border-radius: 24px; padding: 6px 14px; }
.proj-chip.active { background: var(--primary-bg); color: var(--on-primary); border-color: transparent; }
.proj-chip.active:hover { background: var(--primary-hover); }
.proj-chip:not(.active):hover, .tab-btn:hover { border-color: var(--accent); }
.proj-badge:empty { display: none; }
.proj-badge { border-radius: 12px; padding: 1px 6px; color: white; background: #b91c1c; font-size: 12px; }
.global-toast { position: sticky; top: 0; z-index: 10; padding: 10px var(--gutter); background: var(--panel); border-bottom: 1px solid var(--line); }
.global-toast.ok { background: var(--success-bg); color: var(--success-text); border-color: var(--success-border); }
.global-toast.err { background: var(--danger-bg); color: var(--danger-text); border-color: var(--danger-border); }
.global-toast button { margin-left: 10px; background: transparent; border: 1px solid; border-radius: 6px; }
.global-toast:empty, .project-quick-bar:empty, .passport-collapsed #passport-panel { display: none; }
.mob-compact-bar { display: flex; min-width: 0; align-items: center; flex-wrap: wrap; gap: 8px; }
#mob-route-project { flex: 1; }
#mob-route-project, .mob-compact-bar select {
  min-width: 0; max-width: 100%; height: 44px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
@media (min-width: 821px) {
  .hero-fold[open] > summary { display: none; }
}
.mob-compact-bar > textarea { flex: 1 1 12rem; }
.mob-advanced-drawer, .mob-approval-card { padding: 12px; background: var(--panel); border-radius: 12px; border: 1px solid var(--line); }
.mob-advanced-drawer summary { cursor: pointer; }
.mob-approval-card { background: var(--warning-bg); border-color: var(--warning-border); color: var(--warning-text); display: grid; gap: 6px; }
.mob-approval-actions { display: grid; grid-template-columns: 1.35fr 1fr; gap: 10px; margin-top: 4px; }
.mob-approval-actions button { width: 100%; justify-self: stretch; text-align: center; }
.mob-approval-card button, .mob-compact-bar button, .mob-advanced-drawer summary { min-height: 44px; }
.app-sidebar .tab-btn[data-tab]::after { content: none; }
.app-sidebar .tab-btn[data-tab] { font-size: 14px; }
@media (min-width: 1200px) {
  .app-shell { display: grid; grid-template-columns: 204px minmax(0, 1fr); }
  .app-sidebar { flex-direction: column; align-self: start; position: sticky; top: 12px; padding: 14px 0 14px var(--gutter); }
  .app-sidebar .tab-btn { text-align: left; padding: 12px 16px; border-radius: 10px; }
  .nav-collapsed .app-shell, .swimlane-layout.passport-collapsed { grid-template-columns: minmax(0, 1fr); }
  .nav-collapsed .app-sidebar { display: none; }
  #sidebar-toggle { display: inline-block; }
  .swimlane-layout { grid-template-columns: minmax(0, 1fr) 320px; }
}
@media (min-width: 768px) and (max-width: 1199px) {
  .tabs.app-sidebar { position: static; margin: 0; padding: 10px var(--gutter); background: var(--panel); }
  header.topbar #project-switcher, header.topbar #dev-exec-status, header.topbar #bound-root { display: inline-block !important; }
  header.topbar #topbar-actions { display: flex !important; }
  .topbar #theme-toggle { display: inline-block !important; }
}
@media (max-width: 767px) {
  :root { --gutter: 10px; }
  body { padding-bottom: calc(66px + env(safe-area-inset-bottom)); }
  header.topbar { flex-wrap: nowrap; }
  header.topbar .project-summary { flex: 1; min-width: 0; overflow: hidden; }
  .topbar h1 { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #mobile-more-toggle { display: block; flex: none; }
  header.topbar #topbar-actions { display: none; }
  header.topbar.more-open { flex-wrap: wrap; }
  header.topbar.more-open #topbar-actions { display: flex !important; flex-basis: 100%; }
  .topbar #theme-toggle { display: inline-block !important; }
  #project-switcher { display: inline-block; min-width: 0; max-width: 96px; flex: 0 1 96px; }
  #project-todo-pill, #topbar-scheduler-shortcut { display: none; }
  .tabs.app-sidebar {
    position: fixed; inset: auto 0 0; background: var(--panel); z-index: 9; gap: 3px;
    padding: 6px; padding-bottom: max(8px, env(safe-area-inset-bottom)); border-top: 1px solid var(--line);
  }
  .app-sidebar .tab-btn[data-tab] { flex: 1 1 0; font-size: clamp(11px, 3.2vw, 14px); padding: 4px 0; border-radius: 10px; }
  button, .canvas-toolbar a, .canvas-toolbar label, select { min-height: 44px; }
  .canvas-toolbar a { display: inline-flex; align-items: center; }
  .workspace .simple-columns, .studio-grid { grid-template-columns: minmax(0, 1fr); }
  .svg-viewport { min-height: 240px; max-height: 65vh; }
  .canvas-card { padding: 6px; }
}
@media (prefers-reduced-motion: reduce) {
  .edge-flow, .node-dot-running { animation: none; }
}
"""


def get_dashboard_css() -> str:
    """Return light and dark CSS for the swimlane studio."""
    parts = (_THEME_CSS, _CHROME_CSS, _CANVAS_CSS, _STUDIO_CSS)
    return "\n".join(part.strip("\n") for part in parts)


SWIMLANE_DRAW_JS = r"""
function clip(value, size) { const text = String(value ?? ""); const unit = (ch) => ch.codePointAt(0) > 127 ? 185 : 100; let total = 0; for (const ch of text) total += unit(ch); if (total <= size * 100) return text; let used = 0, out = ""; for (const ch of text) { const w = unit(ch); if (used + w > (size - 1) * 100) break; out += ch; used += w; } return out + "…"; }
function svgEl(name, attrs) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", name);
  Object.entries(attrs || {}).forEach(([key, val]) => node.setAttribute(key, String(val)));
  return node;
}
function shown(value) { return esc(value && typeof value === "object" ? JSON.stringify(value) : value); }
function edgeStroke(edge) { if (edge.dashed) return ["var(--rose)", "var(--rose)"]; if (edge.cross_lane) return ["var(--accent)", "var(--violet)"]; return ["var(--emerald)", "var(--emerald)"]; }
function paintEdge(svg, edge) {
  const from = graph.nodes.find((item) => item.id === edge.from), to = graph.nodes.find((item) => item.id === edge.to);
  if (!from || !to) return;
  const d = edgePath(from, to, edge), tone = edgeStroke(edge), mark = edge.cross_lane ? " edge-cross" : "";
  const attrs = {d: d, "data-from": edge.from, "data-to": edge.to, "data-cross": edge.cross_lane ? "1" : "0"};
  const path = svgEl("path", Object.assign({class: "edge-path" + mark, stroke: tone[0], "marker-end": "url(#arrowhead)"}, attrs));
  if (edge.dashed) path.setAttribute("stroke-dasharray", "5 4"); if (edge.label) path.setAttribute("data-label", edge.label);
  svg.appendChild(path);
  if (graph.activeTasks > 0 && (from.isRunning || to.isRunning)) svg.appendChild(svgEl("path", Object.assign({class: "edge-flow" + mark, stroke: tone[1]}, attrs)));
}
function paintNode(svg, item) {
  const group = svgEl("g", {class: "node-group node-" + item.stateKind, "data-id": item.id, transform: "translate(" + item.x + " " + item.y + ")"});
  group.appendChild(svgEl("rect", {class: "node-box", width: item.w, height: item.h, rx: 10}));
  group.appendChild(svgEl("circle", {cx: item.w - 14, cy: 14, r: 4, fill: item.stateTone || "var(--muted)", class: item.isRunning ? "node-dot-running" : "node-dot"}));
  [["node-title", 16, clip(item.title, 23)], ["node-sub", 30, clip(item.sub, 27)]].forEach(([cls, y, text]) => { const label = svgEl("text", {class: cls, x: 10, y: y}); label.textContent = text; group.appendChild(label); });
  group.appendChild(svgEl("rect", {x: 10, y: 38, width: 102, height: 16, rx: 8, fill: "var(--panel-2)", stroke: "var(--line)"}));
  const pill = svgEl("text", {class: "node-state", fill: item.stateTone, x: 16, y: 49}); pill.textContent = clip(item.stateLabel, 16); group.appendChild(pill);
  const tip = svgEl("title"); tip.textContent = item.title + (item.sub ? " — " + item.sub : ""); group.appendChild(tip); group.addEventListener("click", () => focusNode(item.id)); svg.appendChild(group);
}
function drawLaneTitle(svg, lane) {
  const lines = wrapLaneLabel(lane.title), startY = lane.y + (lane.h - (lines.length - 1) * 13) / 2 + 4;
  const title = svgEl("text", {class: "lane-title", x: 18, y: startY});
  const tip = svgEl("title"); tip.textContent = lane.title; title.appendChild(tip);
  lines.forEach((line, idx) => { const span = svgEl("tspan", {x: 18, dy: idx === 0 ? 0 : 13}); span.textContent = line; title.appendChild(span); });
  svg.appendChild(title);
}
function drawSwimlanes(data) {
  const svg = $("swimlane-svg"); if (!svg) return;
  graph = buildGraph(data || {});
  svg.setAttribute("viewBox", "0 0 " + graph.width + " " + graph.height); svg.replaceChildren();
  const defs = svgEl("defs"), marker = svgEl("marker", {id: "arrowhead", markerUnits: "userSpaceOnUse", markerWidth: 9, markerHeight: 7, refX: 8.5, refY: 3.5, orient: "auto"});
  marker.appendChild(svgEl("path", {d: "M0,0.5 L8.5,3.5 L0,6.5 Z", fill: "context-stroke"})); defs.appendChild(marker); svg.appendChild(defs);
  for (let col = 0; col <= graph.maxCol; col += 1) {
    const phase = graph.phases[col] || {}, label = svgEl("text", {class: "phase-pill", x: 148 + col * 272, y: 18});
    label.textContent = phase.label || phase.id || ("Wave " + col); svg.appendChild(label);
  }
  graph.lanes.forEach((lane) => {
    svg.appendChild(svgEl("rect", {class: "lane-bg", x: 8, y: lane.y, width: graph.width - 16, height: lane.h, rx: 12}));
    svg.appendChild(svgEl("rect", {class: "lane-accent", x: 8, y: lane.y, width: 5, height: lane.h}));
    drawLaneTitle(svg, lane);
    svg.appendChild(svgEl("line", {class: "lane-sep", x1: 140, y1: lane.y, x2: 140, y2: lane.y + lane.h}));
  });
  graph.edges.forEach((edge) => paintEdge(svg, edge)); graph.nodes.forEach((item) => paintNode(svg, item)); applyZoom();
  if (selectedNodeId && graph.nodes.some((item) => item.id === selectedNodeId)) focusNode(selectedNodeId); else { paintPassport(null); syncEdges(null); }
}
function applyZoom() { const svg = $("swimlane-svg"); if (!svg || !graph.width) return; svg.setAttribute("width", String(Math.round(graph.width * zoom))); svg.setAttribute("height", String(Math.round(graph.height * zoom))); }
function chips(values) { const list = values.filter(Boolean); return list.length ? list.map((item) => "<span class='chip'>" + esc(item) + "</span>").join("") : "<span class='chip'>none</span>"; }
function paintPassport(item) {
  const panel = $("passport-panel"); if (!panel) return;
  if (!item) { panel.innerHTML = "<div class='passport-card'><h3>节点详情</h3><p class='muted'>选择节点，查看所属泳道、状态与依赖。</p></div>"; return; }
  const down = graph.edges.filter((edge) => edge.from === item.id).map((edge) => edge.to);
  const up = item.depends && item.depends.length ? item.depends : graph.edges.filter((edge) => edge.to === item.id).map((edge) => edge.from);
  const rows = Object.entries(item.meta || {}).map(([key, val]) => "<div><dt>" + esc(key) + "</dt><dd>" + shown(val) + "</dd></div>").join("");
  const tone = /open|aligned|clear|accepted|active|ready/i.test(item.status) ? "badge-ok" : "badge-warn";
  const source = (item.meta && item.meta.topology_source) || graph.source || "";
  panel.innerHTML = "<div class='passport-card'><h3>" + esc(item.title) + "</h3><p>Swimlane</p><p>" + esc(item.laneTitle) + "</p><p>Status <span class='badge " + tone + "'>" + esc(item.status) + "</span></p><p>effective_state</p><p>" + esc(item.stateLabel || "") + "</p><p>topology_source</p><p>" + esc(source) + "</p><p>Sublabel</p><p>" + esc(item.sub || "") + "</p><p>Upstream depends_on</p><div class='chip-list'>" + chips(up.map(String)) + "</div><p>Downstream</p><div class='chip-list'>" + chips(down) + "</div><dl class='kv-list'>" + rows + "</dl></div>";
}
"""
