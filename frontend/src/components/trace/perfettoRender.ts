import type { TraceFlow, TraceSpan } from '../../lib/traceApi';
import { cleanDisplayTitle } from './format';
import {
  BAR_HEIGHT, PLOT_LEFT_PADDING, RULER_HEIGHT, type LayoutBox, type PerfettoLayout,
} from './perfettoLayout';

export interface PerfettoPalette {
  bg: string;
  rulerBg: string;
  rulerLine: string;
  rulerText: string;
  stageBg: string;
  stageText: string;
  laneGrid: string;
  pillBg: string;
  pillBorder: string;
  text: string;
  textMuted: string;
  flow: string;
  flowHighlight: string;
  selected: string;
  hovered: string;
  breakBg: string;
  breakLine: string;
  status: Record<string, { fill: string; accent: string }>;
}

export interface PerfettoRenderOptions {
  width: number;
  height: number;
  dark: boolean;
  showFlows: boolean;
  flows: TraceFlow[];
  selectedSpanId?: string | null;
  hoveredSpanId?: string | null;
  showInlineStageLabels?: boolean;
}

export function getPalette(dark: boolean): PerfettoPalette {
  if (dark) {
    return {
      bg: '#111318', rulerBg: '#181b22', rulerLine: '#3f4654', rulerText: '#a1a8b6',
      stageBg: '#1c2029', stageText: '#d4d9e3', laneGrid: '#292e39',
      pillBg: '#242a36', pillBorder: '#3a4252', text: '#f4f6fa', textMuted: '#98a1b2',
      flow: '#60a5fa', flowHighlight: '#fbbf24', selected: '#fbbf24', hovered: '#93c5fd',
      breakBg: '#151820', breakLine: '#4b5565',
      status: {
        success: { fill: '#143629', accent: '#34d399' },
        danger: { fill: '#3c1f26', accent: '#fb7185' },
        warning: { fill: '#3b2c18', accent: '#fbbf24' },
        active: { fill: '#1b2e4a', accent: '#60a5fa' },
        neutral: { fill: '#242a36', accent: '#94a3b8' },
      },
    };
  }
  return {
    bg: '#ffffff', rulerBg: '#f8fafc', rulerLine: '#cbd5e1', rulerText: '#64748b',
    stageBg: '#f1f5f9', stageText: '#334155', laneGrid: '#e2e8f0',
    pillBg: '#eff6ff', pillBorder: '#bfdbfe', text: '#0f172a', textMuted: '#64748b',
    flow: '#2563eb', flowHighlight: '#d97706', selected: '#d97706', hovered: '#2563eb',
    breakBg: '#f8fafc', breakLine: '#94a3b8',
    status: {
      success: { fill: '#dcfce7', accent: '#15803d' },
      danger: { fill: '#ffe4e6', accent: '#be123c' },
      warning: { fill: '#fef3c7', accent: '#b45309' },
      active: { fill: '#dbeafe', accent: '#1d4ed8' },
      neutral: { fill: '#e2e8f0', accent: '#64748b' },
    },
  };
}

function statusKey(span: TraceSpan): string {
  const tone = span.status_badge?.tone ?? '';
  if (tone === 'success' || span.status === 'ok' || span.status === 'succeeded') return 'success';
  if (tone === 'danger' || span.status === 'failed' || span.status === 'error') return 'danger';
  if (tone === 'warning' || span.status === 'blocked') return 'warning';
  if (span.status === 'in_progress' || span.status === 'running') return 'active';
  return 'neutral';
}

export function chooseTickStep(viewSpanMs: number, width: number): number {
  const steps = [
    1, 5, 10, 25, 50, 100, 250, 500, 1000, 2000, 5000, 10_000,
    15_000, 30_000, 60_000, 120_000, 300_000, 600_000, 1_800_000, 3_600_000,
  ];
  for (const step of steps) {
    if ((step / Math.max(1, viewSpanMs)) * width >= 88) return step;
  }
  return steps[steps.length - 1];
}

export function formatTickLabel(offsetMs: number, stepMs: number): string {
  if (stepMs >= 60_000) return `${(offsetMs / 60_000).toFixed(stepMs >= 3_600_000 ? 0 : 1)}m`;
  if (stepMs >= 1000) return `${(offsetMs / 1000).toFixed(stepMs >= 10_000 ? 0 : 1)}s`;
  return `${Math.round(offsetMs)}ms`;
}

function claimLabelSlot(
  occupied: Array<[number, number]>,
  left: number,
  right: number,
): boolean {
  for (const [usedLeft, usedRight] of occupied) {
    if (left - 4 < usedRight && right + 4 > usedLeft) return false;
  }
  occupied.push([left, right]);
  return true;
}

function drawLinearPieceTicks(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  piece: { realStartMs: number; realEndMs: number; xStart: number; xEnd: number },
  occupied: Array<[number, number]>,
): void {
  const pieceLen = piece.realEndMs - piece.realStartMs;
  const piecePx = piece.xEnd - piece.xStart;
  if (pieceLen <= 0 || piecePx < 24) return;
  const step = chooseTickStep(pieceLen, piecePx);
  const firstTick = Math.ceil(piece.realStartMs / step - 1e-9) * step;
  const axis = layout.axis;
  for (let tick = firstTick; tick <= piece.realEndMs + 1e-6; tick += step) {
    const x = axis.xForMs(tick);
    ctx.strokeStyle = palette.rulerLine;
    ctx.beginPath();
    ctx.moveTo(x + 0.5, RULER_HEIGHT - 8);
    ctx.lineTo(x + 0.5, RULER_HEIGHT);
    ctx.stroke();
    const label = formatTickLabel(tick - layout.fullStartMs, step);
    const labelWidth = ctx.measureText(label).width;
    const labelX = Math.max(
      PLOT_LEFT_PADDING,
      Math.min(x + 4, PLOT_LEFT_PADDING + layout.plotWidth - labelWidth - 2),
    );
    if (!claimLabelSlot(occupied, labelX, labelX + labelWidth)) continue;
    ctx.fillStyle = palette.rulerText;
    ctx.fillText(label, labelX, 14);
  }
}

function drawBreakLabels(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  occupied: Array<[number, number]>,
): void {
  if (layout.breaks.length === 0) return;
  ctx.font = '9px ui-monospace, SFMono-Regular, Menlo, monospace';
  ctx.fillStyle = palette.rulerText;
  for (const br of layout.breaks) {
    const textWidth = ctx.measureText(br.label).width;
    const rawX = br.x + (br.width - textWidth) / 2;
    const x = Math.max(
      PLOT_LEFT_PADDING,
      Math.min(rawX, PLOT_LEFT_PADDING + layout.plotWidth - textWidth - 2),
    );
    if (!claimLabelSlot(occupied, x, x + textWidth)) continue;
    ctx.fillText(br.label, x, 14);
  }
}

function drawRuler(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  width: number,
): void {
  ctx.fillStyle = palette.rulerBg;
  ctx.fillRect(0, 0, width, RULER_HEIGHT);
  ctx.strokeStyle = palette.rulerLine;
  ctx.beginPath();
  ctx.moveTo(0, RULER_HEIGHT - 0.5);
  ctx.lineTo(width, RULER_HEIGHT - 0.5);
  ctx.stroke();
  ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
  const occupied: Array<[number, number]> = [];
  for (const piece of layout.axis.pieces) {
    if (piece.kind !== 'linear') continue;
    drawLinearPieceTicks(ctx, layout, palette, piece, occupied);
  }
  drawBreakLabels(ctx, layout, palette, occupied);
}

function drawBreakMarkers(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
): void {
  const bodyTop = RULER_HEIGHT;
  const bodyHeight = Math.max(0, layout.totalHeight - RULER_HEIGHT);
  for (const br of layout.breaks) {
    if (br.width <= 0) continue;
    ctx.save();
    ctx.fillStyle = palette.breakBg;
    ctx.fillRect(br.x, bodyTop, br.width, bodyHeight);
    const centerX = br.x + br.width / 2;
    ctx.strokeStyle = palette.breakLine;
    ctx.globalAlpha = 0.5;
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(centerX, bodyTop);
    ctx.lineTo(centerX, layout.totalHeight);
    ctx.stroke();
    ctx.restore();
  }
}

function drawStageBandsAndGrid(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  width: number,
  showInlineStageLabels = false,
): void {
  ctx.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
  for (const row of layout.rows) {
    if (row.kind === 'stage') {
      ctx.fillStyle = palette.stageBg;
      ctx.fillRect(0, row.y, width, row.height);
      ctx.strokeStyle = palette.laneGrid;
      ctx.beginPath();
      ctx.moveTo(0, row.y + row.height - 0.5);
      ctx.lineTo(width, row.y + row.height - 0.5);
      ctx.stroke();
      if (showInlineStageLabels) {
        ctx.fillStyle = palette.stageText;
        ctx.fillText(`${row.stageLabel} (${row.spanCount})`, PLOT_LEFT_PADDING, row.y + 17);
      }
    } else {
      ctx.strokeStyle = palette.laneGrid;
      ctx.beginPath();
      ctx.moveTo(0, row.y + row.height - 0.5);
      ctx.lineTo(width, row.y + row.height - 0.5);
      ctx.stroke();
    }
  }
}

function drawRoundedRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  radius: number,
): void {
  const r = Math.min(radius, width / 2, height / 2);
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + width - r, y);
  ctx.quadraticCurveTo(x + width, y, x + width, y + r);
  ctx.lineTo(x + width, y + height - r);
  ctx.quadraticCurveTo(x + width, y + height, x + width - r, y + height);
  ctx.lineTo(x + r, y + height);
  ctx.quadraticCurveTo(x, y + height, x, y + height - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

function truncateLabel(ctx: CanvasRenderingContext2D, text: string, maxWidth: number): string {
  if (maxWidth <= 8) return '';
  if (ctx.measureText(text).width <= maxWidth) return text;
  let low = 0;
  let high = text.length;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    const candidate = `${text.slice(0, mid)}…`;
    if (ctx.measureText(candidate).width <= maxWidth) low = mid;
    else high = mid - 1;
  }
  return low > 0 ? `${text.slice(0, low)}…` : '…';
}

function drawBarLabel(
  ctx: CanvasRenderingContext2D,
  box: LayoutBox,
  palette: PerfettoPalette,
): void {
  const rawTitle = box.span.semantic_title || '未命名 Span';
  const title = cleanDisplayTitle(rawTitle) || '未命名 Span';
  ctx.save();
  ctx.beginPath();
  ctx.rect(box.x + 4, box.y, Math.max(0, box.width - 6), box.height);
  ctx.clip();
  ctx.font = '10px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
  ctx.fillStyle = palette.text;
  const textX = box.x + (box.instant ? 12 : 9);
  const maxWidth = box.x + box.width - 4 - textX;
  if (maxWidth >= 8) ctx.fillText(truncateLabel(ctx, title, maxWidth), textX, box.y + 12);
  ctx.restore();
}

function drawSpanBar(
  ctx: CanvasRenderingContext2D,
  box: LayoutBox,
  palette: PerfettoPalette,
  selectedSpanId?: string | null,
  hoveredSpanId?: string | null,
): void {
  const id = box.span.span_id;
  const style = palette.status[statusKey(box.span)];
  const isSelected = Boolean(id && id === selectedSpanId);
  const isHovered = Boolean(id && id === hoveredSpanId);
  drawRoundedRect(ctx, box.x, box.y, box.width, box.height, 4);
  ctx.fillStyle = style.fill;
  ctx.fill();
  ctx.strokeStyle = isSelected ? palette.selected : isHovered ? palette.hovered : style.accent;
  ctx.lineWidth = isSelected ? 2 : 1;
  ctx.stroke();
  ctx.fillStyle = style.accent;
  ctx.fillRect(box.x + 1, box.y + 2, 3, box.height - 4);
  if (box.instant) {
    const cx = box.x + Math.min(6, box.width / 2);
    const cy = box.y + box.height / 2;
    ctx.beginPath();
    ctx.moveTo(cx, cy - 4);
    ctx.lineTo(cx + 4, cy);
    ctx.lineTo(cx, cy + 4);
    ctx.lineTo(cx - 4, cy);
    ctx.closePath();
    ctx.fillStyle = style.accent;
    ctx.fill();
  }
  drawBarLabel(ctx, box, palette);
}

function drawSpanBars(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  options: PerfettoRenderOptions,
): void {
  for (const box of layout.boxes) {
    if (box.x + box.width < 0 || box.x > options.width) continue;
    drawSpanBar(ctx, box, palette, options.selectedSpanId, options.hoveredSpanId);
  }
}

export function collectFlowChain(flows: TraceFlow[], rootId: string): Set<string> {
  const chain = new Set<string>([rootId]);
  let changed = true;
  while (changed) {
    changed = false;
    for (const flow of flows) {
      if (flow.unresolved_endpoint || !flow.from_span_id || !flow.to_span_id) continue;
      const from = flow.from_span_id;
      const to = flow.to_span_id;
      if (chain.has(from) && !chain.has(to)) { chain.add(to); changed = true; }
      if (chain.has(to) && !chain.has(from)) { chain.add(from); changed = true; }
    }
  }
  return chain;
}

function drawArrowHead(
  ctx: CanvasRenderingContext2D,
  tipX: number,
  tipY: number,
  fromX: number,
  fromY: number,
  color: string,
): void {
  const angle = Math.atan2(tipY - fromY, tipX - fromX);
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.moveTo(tipX, tipY);
  ctx.lineTo(tipX - 7 * Math.cos(angle - 0.42), tipY - 7 * Math.sin(angle - 0.42));
  ctx.lineTo(tipX - 7 * Math.cos(angle + 0.42), tipY - 7 * Math.sin(angle + 0.42));
  ctx.closePath();
  ctx.fill();
}

function isDashedFlow(flow: TraceFlow): boolean {
  return flow.state === 'pending' || flow.state === 'unknown';
}

function drawFlows(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  options: PerfettoRenderOptions,
): void {
  const activeId = options.hoveredSpanId ?? options.selectedSpanId;
  const chain = activeId ? collectFlowChain(options.flows, activeId) : null;
  for (const flow of options.flows) {
    if (flow.unresolved_endpoint || !flow.from_span_id || !flow.to_span_id) continue;
    const from = layout.boxBySpanId.get(flow.from_span_id);
    const to = layout.boxBySpanId.get(flow.to_span_id);
    if (!from || !to) continue;
    const highlighted = Boolean(chain && chain.has(from.span.span_id ?? '') && chain.has(to.span.span_id ?? ''));
    const sx = from.x + from.width;
    const sy = from.y + from.height / 2;
    const tx = to.x;
    const ty = to.y + to.height / 2;
    const offset = Math.max(24, Math.abs(tx - sx) * 0.45);
    const color = highlighted ? palette.flowHighlight : palette.flow;
    ctx.save();
    ctx.globalAlpha = chain ? (highlighted ? 0.95 : 0.16) : 0.55;
    ctx.strokeStyle = color;
    ctx.lineWidth = highlighted ? 2.2 : 1.2;
    ctx.setLineDash(isDashedFlow(flow) ? [5, 4] : []);
    ctx.beginPath();
    ctx.moveTo(sx, sy);
    ctx.bezierCurveTo(sx + offset, sy, tx - offset, ty, tx, ty);
    ctx.stroke();
    ctx.setLineDash([]);
    drawArrowHead(ctx, tx, ty, tx - offset, ty, color);
    ctx.restore();
  }
}

export function renderPerfettoCanvas(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  options: PerfettoRenderOptions,
): void {
  const palette = getPalette(options.dark);
  ctx.clearRect(0, 0, options.width, options.height);
  ctx.fillStyle = palette.bg;
  ctx.fillRect(0, 0, options.width, options.height);
  drawBreakMarkers(ctx, layout, palette);
  drawStageBandsAndGrid(ctx, layout, palette, options.width, options.showInlineStageLabels === true);
  drawRuler(ctx, layout, palette, options.width);
  if (options.showFlows) drawFlows(ctx, layout, palette, options);
  drawSpanBars(ctx, layout, palette, options);
}

export function hitTestBox(layout: PerfettoLayout, x: number, y: number): LayoutBox | null {
  for (let index = layout.boxes.length - 1; index >= 0; index -= 1) {
    const box = layout.boxes[index];
    if (x >= box.x && x <= box.x + box.width && y >= box.y && y <= box.y + box.height) {
      return box;
    }
  }
  return null;
}

export function hitTestSpan(layout: PerfettoLayout, x: number, y: number): TraceSpan | null {
  return hitTestBox(layout, x, y)?.span ?? null;
}

export function flowCountLabel(flows: TraceFlow[], crossPageFlows: TraceFlow[]): string {
  const resolved = flows.filter((flow) => !flow.unresolved_endpoint).length;
  const pending = crossPageFlows.filter((flow) => flow.unresolved_endpoint).length;
  return `${resolved} 条流向${pending > 0 ? ` · ${pending} 条待解析` : ''}`;
}

export const CANVAS_BAR_HEIGHT = BAR_HEIGHT;
