import type { TraceFlow, TraceSpan } from '../../lib/traceApi';
import {
  cleanDisplayTitle, conciseCanvasBarLabel, formatDuration, formatElapsedTick,
  formatWallClockShort, formatWaveSubtitle, isWallClockEpoch, microCanvasBarLabel,
} from './format';
import {
  BAR_HEIGHT, PLOT_LEFT_PADDING, RULER_HEIGHT, type LayoutBox, type PerfettoLayout,
} from './perfettoLayout';

export interface PerfettoPalette {
  bg: string;
  laneAltBg: string;
  rulerTopBg: string;
  rulerBg: string;
  rulerLine: string;
  rulerSubLine: string;
  rulerText: string;
  rulerClockText: string;
  gridTickLine: string;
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
  breakHatch: string;
  breakPillBg: string;
  breakPillBorder: string;
  breakPillText: string;
  waveBandFill: string;
  waveBandStroke: string;
  crosshair: string;
  crosshairBadgeBg: string;
  crosshairBadgeText: string;
  status: Record<string, { fill: string; border: string; accent: string; text: string }>;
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
  cursorX?: number | null;
}

export function getPalette(dark: boolean): PerfettoPalette {
  if (dark) {
    return {
      bg: '#0f1522',
      laneAltBg: '#131b2b',
      rulerTopBg: '#111827',
      rulerBg: '#161f30',
      rulerLine: '#2d3a52',
      rulerSubLine: '#232e42',
      rulerText: '#94a3b8',
      rulerClockText: '#cbd5e1',
      gridTickLine: 'rgba(148, 163, 184, 0.08)',
      stageBg: '#1a2438',
      stageText: '#e2e8f0',
      laneGrid: '#1e293b',
      pillBg: '#1e293b',
      pillBorder: '#334155',
      text: '#f8fafc',
      textMuted: '#94a3b8',
      flow: '#60a5fa',
      flowHighlight: '#fbbf24',
      selected: '#fbbf24',
      hovered: '#818cf8',
      breakBg: 'rgba(15, 23, 42, 0.65)',
      breakHatch: 'rgba(148, 163, 184, 0.14)',
      breakPillBg: '#1e293b',
      breakPillBorder: '#334155',
      breakPillText: '#94a3b8',
      waveBandFill: 'rgba(129, 140, 248, 0.08)',
      waveBandStroke: 'rgba(129, 140, 248, 0.32)',
      crosshair: '#818cf8',
      crosshairBadgeBg: '#312e81',
      crosshairBadgeText: '#e0e7ff',
      status: {
        success: { fill: '#10372a', border: '#176146', accent: '#34d399', text: '#ecfdf5' },
        danger: { fill: '#3d1a26', border: '#7a283f', accent: '#fb7185', text: '#fff1f2' },
        warning: { fill: '#3c2a12', border: '#785118', accent: '#fbbf24', text: '#fef3c7' },
        active: { fill: '#1c2d52', border: '#33539e', accent: '#60a5fa', text: '#eff6ff' },
        neutral: { fill: '#222b3d', border: '#3b4963', accent: '#94a3b8', text: '#f1f5f9' },
      },
    };
  }
  return {
    bg: '#ffffff',
    laneAltBg: '#f9fbfe',
    rulerTopBg: '#f1f5f9',
    rulerBg: '#f8fafc',
    rulerLine: '#cbd5e1',
    rulerSubLine: '#e2e8f0',
    rulerText: '#64748b',
    rulerClockText: '#334155',
    gridTickLine: 'rgba(100, 116, 139, 0.09)',
    stageBg: '#eef2f7',
    stageText: '#1e293b',
    laneGrid: '#e8eef5',
    pillBg: '#eff6ff',
    pillBorder: '#bfdbfe',
    text: '#0f172a',
    textMuted: '#475569',
    flow: '#4f46e5',
    flowHighlight: '#d97706',
    selected: '#d97706',
    hovered: '#4f46e5',
    breakBg: '#f4f7fb',
    breakHatch: 'rgba(100, 116, 139, 0.14)',
    breakPillBg: '#ffffff',
    breakPillBorder: '#cbd5e1',
    breakPillText: '#64748b',
    waveBandFill: 'rgba(79, 70, 229, 0.055)',
    waveBandStroke: 'rgba(79, 70, 229, 0.25)',
    crosshair: '#4f46e5',
    crosshairBadgeBg: '#4f46e5',
    crosshairBadgeText: '#ffffff',
    status: {
      success: { fill: '#ecfdf5', border: '#86efac', accent: '#10b981', text: '#064e3b' },
      danger: { fill: '#fff1f2', border: '#fda4af', accent: '#e11d48', text: '#881337' },
      warning: { fill: '#fffbeb', border: '#fcd34d', accent: '#d97706', text: '#78350f' },
      active: { fill: '#eef2ff', border: '#a5b4fc', accent: '#4f46e5', text: '#1e1b4b' },
      neutral: { fill: '#f1f5f9', border: '#cbd5e1', accent: '#64748b', text: '#1e293b' },
    },
  };
}

function statusKey(span: TraceSpan): string {
  const tone = span.status_badge?.tone ?? '';
  if (tone === 'success' || span.status === 'ok' || span.status === 'succeeded') return 'success';
  if (tone === 'danger' || span.status === 'failed' || span.status === 'error' || span.status === 'timed_out') {
    return 'danger';
  }
  if (tone === 'warning' || span.status === 'blocked') return 'warning';
  if (span.status === 'in_progress' || span.status === 'running') return 'active';
  return 'neutral';
}

export function chooseTickStep(viewSpanMs: number, width: number): number {
  const steps = [
    1, 5, 10, 25, 50, 100, 250, 500, 1000, 2000, 5000, 10_000,
    15_000, 30_000, 60_000, 120_000, 300_000, 600_000, 1_800_000, 3_600_000,
    7_200_000, 14_400_000, 28_800_000, 86_400_000,
  ];
  for (const step of steps) {
    if ((step / Math.max(1, viewSpanMs)) * width >= 92) return step;
  }
  return steps[steps.length - 1];
}

export function formatTickLabel(offsetMs: number, stepMs: number): string {
  return formatElapsedTick(offsetMs, stepMs);
}

function claimLabelSlot(
  occupied: Array<[number, number]>,
  left: number,
  right: number,
  gap = 6,
): boolean {
  for (const [usedLeft, usedRight] of occupied) {
    if (left - gap < usedRight && right + gap > usedLeft) return false;
  }
  occupied.push([left, right]);
  return true;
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

function collectPieceTicks(
  layout: PerfettoLayout,
): Array<{ tickMs: number; x: number; step: number }> {
  const ticks: Array<{ tickMs: number; x: number; step: number }> = [];
  let lastAnchorX = -Infinity;
  const fallbackStep = Math.max(1_000, (layout.viewEndMs - layout.viewStartMs) / 10);

  for (const piece of layout.axis.pieces) {
    if (piece.kind !== 'linear') continue;
    const pieceLen = piece.realEndMs - piece.realStartMs;
    const piecePx = piece.xEnd - piece.xStart;
    if (pieceLen <= 0 || piecePx < 16) continue;
    let addedInPiece = 0;
    if (piecePx >= 72) {
      const step = chooseTickStep(pieceLen, piecePx);
      const firstTick = Math.ceil(piece.realStartMs / step - 1e-9) * step;
      for (let tick = firstTick; tick <= piece.realEndMs + 1e-6; tick += step) {
        const x = layout.axis.xForMs(tick);
        ticks.push({ tickMs: tick, x, step });
        lastAnchorX = x;
        addedInPiece += 1;
      }
    }
    // In compact broken-axis mode, emit well-spaced piece start anchors so the ruler never goes blank
    if (addedInPiece === 0 && piece.xStart - lastAnchorX >= 96) {
      ticks.push({
        tickMs: piece.realStartMs,
        x: piece.xStart,
        step: Math.max(60_000, pieceLen),
      });
      lastAnchorX = piece.xStart;
    }
  }
  if (ticks.length === 0) {
    ticks.push({
      tickMs: layout.viewStartMs,
      x: PLOT_LEFT_PADDING,
      step: fallbackStep,
    });
  }
  return ticks;
}

function drawVerticalTickGrid(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  ticks: Array<{ tickMs: number; x: number; step: number }>,
): void {
  if (layout.totalHeight <= RULER_HEIGHT) return;
  ctx.save();
  ctx.strokeStyle = palette.gridTickLine;
  ctx.lineWidth = 1;
  for (const item of ticks) {
    const x = Math.round(item.x) + 0.5;
    ctx.beginPath();
    ctx.moveTo(x, RULER_HEIGHT);
    ctx.lineTo(x, layout.totalHeight);
    ctx.stroke();
  }
  ctx.restore();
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
    ctx.beginPath();
    ctx.rect(br.x, bodyTop, br.width, bodyHeight);
    ctx.clip();
    ctx.strokeStyle = palette.breakHatch;
    ctx.lineWidth = 1;
    const step = 8;
    for (let y = bodyTop - br.width; y < layout.totalHeight + br.width; y += step) {
      ctx.beginPath();
      ctx.moveTo(br.x, y);
      ctx.lineTo(br.x + br.width, y + br.width);
      ctx.stroke();
    }
    ctx.restore();

    ctx.save();
    ctx.strokeStyle = palette.rulerLine;
    ctx.globalAlpha = 0.55;
    ctx.setLineDash([2, 3]);
    for (const edgeX of [br.x + 0.5, br.x + br.width - 0.5]) {
      ctx.beginPath();
      ctx.moveTo(edgeX, RULER_HEIGHT - 22);
      ctx.lineTo(edgeX, layout.totalHeight);
      ctx.stroke();
    }
    ctx.restore();
  }
}

function drawRulerTopTier(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  ticks: Array<{ tickMs: number; x: number; step: number }>,
): void {
  const topOccupied: Array<[number, number]> = [];
  const hasWallClock = isWallClockEpoch(layout.viewStartMs);
  const multiDay = hasWallClock && (layout.fullEndMs - layout.fullStartMs) >= 12 * 3_600_000;

  if (hasWallClock) {
    ctx.font = '600 10px ui-monospace, SFMono-Regular, Menlo, monospace';
    const startClock = formatWallClockShort(layout.viewStartMs, true);
    if (startClock) {
      const w = ctx.measureText(startClock).width;
      if (claimLabelSlot(topOccupied, PLOT_LEFT_PADDING, PLOT_LEFT_PADDING + w, 8)) {
        ctx.fillStyle = palette.rulerClockText;
        ctx.fillText(startClock, PLOT_LEFT_PADDING, 14);
      }
    }
  }

  // Draw idle break pills in upper tier when space allows, isolated from lower elapsed ticks
  ctx.font = '9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
  for (const br of layout.breaks) {
    const cleanText = br.label.replace(/^⋮\s*/, '⏸ ');
    const pillW = ctx.measureText(cleanText).width + 10;
    const pillX = Math.max(
      PLOT_LEFT_PADDING,
      Math.min(br.x + (br.width - pillW) / 2, PLOT_LEFT_PADDING + layout.plotWidth - pillW - 2),
    );
    if (!claimLabelSlot(topOccupied, pillX, pillX + pillW, 4)) continue;
    drawRoundedRect(ctx, pillX, 3, pillW, 14, 7);
    ctx.fillStyle = palette.breakPillBg;
    ctx.fill();
    ctx.strokeStyle = palette.breakPillBorder;
    ctx.lineWidth = 0.8;
    ctx.stroke();
    ctx.fillStyle = palette.breakPillText;
    ctx.fillText(cleanText, pillX + 5, 13);
  }

  if (hasWallClock) {
    ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
    for (const item of ticks) {
      const clock = formatWallClockShort(item.tickMs, multiDay);
      if (!clock) continue;
      const w = ctx.measureText(clock).width;
      const x = Math.max(
        PLOT_LEFT_PADDING,
        Math.min(item.x + 3, PLOT_LEFT_PADDING + layout.plotWidth - w - 2),
      );
      if (!claimLabelSlot(topOccupied, x, x + w, 12)) continue;
      ctx.fillStyle = palette.rulerText;
      ctx.fillText(clock, x, 14);
    }
  }
}

function drawRulerBottomTier(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  ticks: Array<{ tickMs: number; x: number; step: number }>,
): void {
  const bottomOccupied: Array<[number, number]> = [];
  ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
  for (const item of ticks) {
    const x = Math.round(item.x) + 0.5;
    ctx.strokeStyle = palette.rulerLine;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, RULER_HEIGHT - 9);
    ctx.lineTo(x, RULER_HEIGHT);
    ctx.stroke();

    const label = formatTickLabel(item.tickMs - layout.fullStartMs, item.step);
    const w = ctx.measureText(label).width;
    const lx = Math.max(
      PLOT_LEFT_PADDING,
      Math.min(item.x + 4, PLOT_LEFT_PADDING + layout.plotWidth - w - 2),
    );
    if (!claimLabelSlot(bottomOccupied, lx, lx + w, 6)) continue;
    ctx.fillStyle = palette.rulerClockText;
    ctx.fillText(label, lx, 34);
  }
}

function drawRuler(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  width: number,
  ticks: Array<{ tickMs: number; x: number; step: number }>,
): void {
  const splitY = 21;
  ctx.fillStyle = palette.rulerTopBg;
  ctx.fillRect(0, 0, width, splitY);
  ctx.fillStyle = palette.rulerBg;
  ctx.fillRect(0, splitY, width, RULER_HEIGHT - splitY);

  ctx.strokeStyle = palette.rulerSubLine;
  ctx.beginPath();
  ctx.moveTo(0, splitY + 0.5);
  ctx.lineTo(width, splitY + 0.5);
  ctx.stroke();

  ctx.strokeStyle = palette.rulerLine;
  ctx.beginPath();
  ctx.moveTo(0, RULER_HEIGHT - 0.5);
  ctx.lineTo(width, RULER_HEIGHT - 0.5);
  ctx.stroke();

  drawRulerTopTier(ctx, layout, palette, ticks);
  drawRulerBottomTier(ctx, layout, palette, ticks);
}

function drawStageBandsAndGrid(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  width: number,
  showInlineStageLabels = false,
): void {
  ctx.font = '600 11px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
  let laneIndex = 0;
  for (const row of layout.rows) {
    if (row.kind === 'stage') {
      laneIndex = 0;
      ctx.fillStyle = palette.stageBg;
      ctx.fillRect(0, row.y, width, row.height);
      ctx.strokeStyle = palette.laneGrid;
      ctx.beginPath();
      ctx.moveTo(0, row.y + row.height - 0.5);
      ctx.lineTo(width, row.y + row.height - 0.5);
      ctx.stroke();
      if (showInlineStageLabels) {
        ctx.fillStyle = palette.stageText;
        ctx.fillText(`${row.stageLabel} (${row.spanCount})`, PLOT_LEFT_PADDING, row.y + 18);
      }
    } else {
      if (laneIndex % 2 === 1) {
        ctx.fillStyle = palette.laneAltBg;
        ctx.fillRect(0, row.y, width, row.height);
      }
      laneIndex += 1;
      ctx.strokeStyle = palette.laneGrid;
      ctx.beginPath();
      ctx.moveTo(0, row.y + row.height - 0.5);
      ctx.lineTo(width, row.y + row.height - 0.5);
      ctx.stroke();
    }
  }
}

function drawActiveWaveBand(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  activeSpanId?: string | null,
): Set<string> {
  const siblings = new Set<string>();
  if (!activeSpanId) return siblings;
  const activeBox = layout.boxBySpanId.get(activeSpanId);
  if (!activeBox || !activeBox.waveKey) return siblings;
  const matching = layout.boxes.filter((b) => b.waveKey === activeBox.waveKey);
  if (matching.length < 2) return siblings;
  let minX = Infinity;
  let maxX = -Infinity;
  for (const box of matching) {
    if (box.span.span_id) siblings.add(box.span.span_id);
    if (box.x < minX) minX = box.x;
    if (box.x + box.width > maxX) maxX = box.x + box.width;
  }
  if (!Number.isFinite(minX) || !Number.isFinite(maxX)) return siblings;
  const bandX = Math.max(0, minX - 4);
  const bandW = Math.max(8, maxX - minX + 8);
  const bodyTop = RULER_HEIGHT;
  const bodyHeight = Math.max(0, layout.totalHeight - RULER_HEIGHT);
  ctx.save();
  ctx.fillStyle = palette.waveBandFill;
  ctx.fillRect(bandX, bodyTop, bandW, bodyHeight);
  ctx.strokeStyle = palette.waveBandStroke;
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 3]);
  ctx.strokeRect(bandX + 0.5, bodyTop + 0.5, Math.max(1, bandW - 1), Math.max(1, bodyHeight - 1));
  const waveTitle = activeBox.waveTitle || formatWaveSubtitle(activeBox.span.subtitle);
  if (waveTitle && bandW >= 72) {
    ctx.font = '600 9.5px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    const label = truncateLabel(ctx, `${waveTitle}（同波次 ${matching.length} 席）`, Math.min(260, bandW - 8));
    if (label) {
      ctx.fillStyle = palette.hovered;
      ctx.fillText(label, bandX + 4, bodyTop + 12);
    }
  }
  ctx.restore();
  return siblings;
}

function truncateLabel(ctx: CanvasRenderingContext2D, text: string, maxWidth: number): string {
  if (maxWidth <= 10) return '';
  if (ctx.measureText(text).width <= maxWidth) return text;
  let low = 0;
  let high = text.length;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    const candidate = `${text.slice(0, mid)}…`;
    if (ctx.measureText(candidate).width <= maxWidth) low = mid;
    else high = mid - 1;
  }
  return low > 0 ? `${text.slice(0, low)}…` : '';
}

function drawBarLabel(
  ctx: CanvasRenderingContext2D,
  box: LayoutBox,
  palette: PerfettoPalette,
  styleText: string,
  emphasized: boolean,
): void {
  const concise = conciseCanvasBarLabel(box.span.semantic_title);
  const micro = microCanvasBarLabel(box.span.semantic_title);
  const dur = typeof box.span.duration_ms === 'number' && box.span.duration_ms > 0
    ? formatDuration(box.span.duration_ms)
    : '';
  const textBaselineY = box.y + Math.round(box.height / 2) + 3.5;

  // Case 1: Wide bar (>= 68px) — full concise label inside bar + right-aligned duration when >= 136px
  if (box.width >= 68) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(box.x + 6, box.y, Math.max(0, box.width - 10), box.height);
    ctx.clip();
    ctx.font = '500 10.5px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    const textX = box.x + 8;
    let rightLimit = box.x + box.width - 6;
    if (dur && box.width >= 136) {
      ctx.font = '10px ui-monospace, SFMono-Regular, Menlo, monospace';
      const durW = ctx.measureText(dur).width;
      ctx.fillStyle = palette.textMuted;
      ctx.fillText(dur, rightLimit - durW, textBaselineY);
      rightLimit -= durW + 8;
      ctx.font = '500 10.5px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    }
    const avail = rightLimit - textX;
    if (avail >= 14) {
      ctx.fillStyle = styleText;
      const clipped = truncateLabel(ctx, concise, avail);
      if (clipped) ctx.fillText(clipped, textX, textBaselineY);
    }
    ctx.restore();
    return;
  }

  // Case 2: Narrow/medium bar with ample empty space to its right — Tempo/Jaeger out-of-bar label
  if (box.trailingSpacePx >= 42) {
    const outLabel = dur ? `${concise} · ${dur}` : concise;
    ctx.save();
    ctx.font = emphasized
      ? '600 10px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif'
      : '10px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    const clipped = truncateLabel(ctx, outLabel, Math.min(220, box.trailingSpacePx));
    if (clipped) {
      ctx.fillStyle = emphasized ? palette.text : palette.textMuted;
      ctx.fillText(clipped, box.x + box.width + 5, textBaselineY);
    }
    ctx.restore();
    return;
  }

  // Case 3: Packed medium/compact bar (22px..67px) without trailing space — crisp micro model/seat token inside bar
  if (box.width >= 22) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(box.x + 4, box.y, Math.max(0, box.width - 6), box.height);
    ctx.clip();
    ctx.font = '600 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.fillStyle = styleText;
    const avail = box.width - 8;
    const candidate = box.width >= 38 && ctx.measureText(micro.medium).width <= avail + 6
      ? truncateLabel(ctx, micro.medium, avail)
      : (ctx.measureText(micro.tiny).width <= avail ? micro.tiny : '');
    if (candidate) ctx.fillText(candidate, box.x + 5.5, textBaselineY);
    ctx.restore();
  }
}

function drawSpanBar(
  ctx: CanvasRenderingContext2D,
  box: LayoutBox,
  palette: PerfettoPalette,
  selectedSpanId?: string | null,
  hoveredSpanId?: string | null,
  waveSiblings?: Set<string>,
): void {
  const id = box.span.span_id ?? '';
  const style = palette.status[statusKey(box.span)];
  const isSelected = Boolean(id && id === selectedSpanId);
  const isHovered = Boolean(id && id === hoveredSpanId);
  const isSibling = Boolean(id && waveSiblings?.has(id));
  const radius = Math.min(5, box.width / 2, box.height / 2);

  if (box.instant) {
    const cx = box.x + box.width / 2;
    const cy = box.y + box.height / 2;
    const r = 6;
    ctx.save();
    ctx.beginPath();
    ctx.moveTo(cx, cy - r);
    ctx.lineTo(cx + r, cy);
    ctx.lineTo(cx, cy + r);
    ctx.lineTo(cx - r, cy);
    ctx.closePath();
    ctx.fillStyle = style.accent;
    ctx.fill();
    ctx.strokeStyle = isSelected ? palette.selected : isHovered ? palette.hovered : style.border;
    ctx.lineWidth = isSelected ? 2 : 1.2;
    ctx.stroke();
    ctx.restore();
    drawBarLabel(ctx, box, palette, style.text, isSelected || isHovered);
    return;
  }

  ctx.save();
  drawRoundedRect(ctx, box.x, box.y, box.width, box.height, radius);
  ctx.fillStyle = style.fill;
  ctx.fill();

  // Clipped flush left accent stripe (eliminates deformed inner floating gap)
  ctx.save();
  ctx.clip();
  ctx.fillStyle = style.accent;
  ctx.fillRect(box.x, box.y, Math.min(3.5, Math.max(2.5, box.width * 0.3)), box.height);
  ctx.restore();

  drawRoundedRect(ctx, box.x, box.y, box.width, box.height, radius);
  ctx.strokeStyle = isSelected
    ? palette.selected
    : isHovered
      ? palette.hovered
      : isSibling
        ? palette.hovered
        : style.border;
  ctx.lineWidth = isSelected ? 2 : (isHovered || isSibling ? 1.5 : 1);
  ctx.stroke();
  ctx.restore();

  drawBarLabel(ctx, box, palette, style.text, isSelected || isHovered || isSibling);
}

function drawSpanBars(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  options: PerfettoRenderOptions,
  waveSiblings: Set<string>,
): void {
  for (const box of layout.boxes) {
    if (box.x + box.width < 0 || box.x > options.width) continue;
    drawSpanBar(ctx, box, palette, options.selectedSpanId, options.hoveredSpanId, waveSiblings);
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
    ctx.globalAlpha = chain ? (highlighted ? 0.95 : 0.18) : 0.62;
    ctx.strokeStyle = color;
    ctx.lineWidth = highlighted ? 2.2 : 1.35;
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

function drawHoverCrosshair(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  palette: PerfettoPalette,
  cursorX?: number | null,
): void {
  if (typeof cursorX !== 'number' || !Number.isFinite(cursorX)) return;
  const minX = PLOT_LEFT_PADDING;
  const maxX = PLOT_LEFT_PADDING + layout.plotWidth;
  if (cursorX < minX || cursorX > maxX) return;
  const x = Math.round(cursorX) + 0.5;
  ctx.save();
  ctx.strokeStyle = palette.crosshair;
  ctx.globalAlpha = 0.55;
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 3]);
  ctx.beginPath();
  ctx.moveTo(x, RULER_HEIGHT);
  ctx.lineTo(x, layout.totalHeight);
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.globalAlpha = 1;

  const hoverMs = layout.axis.msForX(cursorX);
  const rel = formatElapsedTick(
    hoverMs - layout.fullStartMs,
    Math.max(1, (layout.viewEndMs - layout.viewStartMs) / 10),
  );
  const clock = formatWallClockShort(hoverMs, false);
  const label = clock ? `${clock} · ${rel}` : rel;
  ctx.font = '600 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
  const w = ctx.measureText(label).width + 10;
  const bx = Math.max(minX, Math.min(cursorX - w / 2, maxX - w));
  drawRoundedRect(ctx, bx, RULER_HEIGHT - 18, w, 15, 4);
  ctx.fillStyle = palette.crosshairBadgeBg;
  ctx.fill();
  ctx.fillStyle = palette.crosshairBadgeText;
  ctx.fillText(label, bx + 5, RULER_HEIGHT - 7);
  ctx.restore();
}

export function renderPerfettoCanvas(
  ctx: CanvasRenderingContext2D,
  layout: PerfettoLayout,
  options: PerfettoRenderOptions,
): void {
  const palette = getPalette(options.dark);
  const ticks = collectPieceTicks(layout);
  ctx.clearRect(0, 0, options.width, options.height);
  ctx.fillStyle = palette.bg;
  ctx.fillRect(0, 0, options.width, options.height);
  drawStageBandsAndGrid(ctx, layout, palette, options.width, options.showInlineStageLabels === true);
  drawVerticalTickGrid(ctx, layout, palette, ticks);
  drawBreakMarkers(ctx, layout, palette);
  const activeId = options.hoveredSpanId ?? options.selectedSpanId ?? null;
  const waveSiblings = drawActiveWaveBand(ctx, layout, palette, activeId);
  if (options.showFlows) drawFlows(ctx, layout, palette, options);
  drawSpanBars(ctx, layout, palette, options, waveSiblings);
  drawRuler(ctx, layout, palette, options.width, ticks);
  drawHoverCrosshair(ctx, layout, palette, options.cursorX);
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
export { cleanDisplayTitle };
