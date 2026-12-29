import { isValidSpanTs, type TraceSpan, type TraceStageTrack, type TraceTimelineResponse } from '../../lib/traceApi';
import { cleanDisplayTitle, formatIdleSpan, formatLaneLabel } from './format';
import { buildSpanWaveIdMap, spanRawWaveKey, type SpanWaveMeta } from './telemetryWaves';

export const RULER_HEIGHT = 44;
export const STAGE_HEADER_HEIGHT = 28;
export const LANE_BASE_HEIGHT = 34;
export const SUBROW_HEIGHT = 26;
export const SUBROW_PADDING = 10;
export const BAR_HEIGHT = 22;
export const MIN_PILL_WIDTH = 8;
export const DEFAULT_STAGE_KEY = '__default__';
export const COMPACT_MIN_TOTAL_SPAN_MS = 15 * 60_000;
export const COMPACT_LONG_GAP_MS = 60_000;
export const COMPACT_GAP_PX = 20;
export const PLOT_LEFT_PADDING = 10;
export const PLOT_RIGHT_PADDING = 18;

export interface IdleGap {
  startMs: number;
  endMs: number;
  durationMs: number;
}

export interface LayoutBreak {
  x: number;
  width: number;
  gapStartMs: number;
  gapEndMs: number;
  durationMs: number;
  label: string;
}

export interface TimeAxisPiece {
  kind: 'linear' | 'gap';
  realStartMs: number;
  realEndMs: number;
  xStart: number;
  xEnd: number;
}

export interface TimeAxis {
  compact: boolean;
  viewStartMs: number;
  viewEndMs: number;
  plotWidth: number;
  gapPx: number;
  pieces: TimeAxisPiece[];
  breaks: LayoutBreak[];
  xForMs: (ms: number) => number;
  msForX: (x: number) => number;
}

export interface LayoutRow {
  key: string;
  stageKey: string;
  stageLabel: string;
  laneId: string;
  laneLabel: string;
  kind: 'stage' | 'lane';
  spanCount: number;
  height: number;
  y: number;
}

export interface LayoutBox {
  span: TraceSpan;
  rowKey: string;
  x: number;
  y: number;
  width: number;
  height: number;
  depth: number;
  instant: boolean;
  trailingSpacePx: number;
  waveKey: string | null;
  waveTitle: string;
}

export interface PerfettoLayout {
  rows: LayoutRow[];
  boxes: LayoutBox[];
  boxBySpanId: Map<string, LayoutBox>;
  timedSpans: TraceSpan[];
  untimedSpans: TraceSpan[];
  totalHeight: number;
  rulerHeight: number;
  viewStartMs: number;
  viewEndMs: number;
  fullStartMs: number;
  fullEndMs: number;
  axis: TimeAxis;
  breaks: LayoutBreak[];
  plotWidth: number;
  compact: boolean;
  hiddenEmptyLaneCount: number;
}

export function spanStageKey(span: TraceSpan): string {
  return typeof span.stage_id === 'string' && span.stage_id ? span.stage_id : DEFAULT_STAGE_KEY;
}

export function spanLaneId(span: TraceSpan): string {
  return typeof span.lane_id === 'string' && span.lane_id ? span.lane_id : DEFAULT_STAGE_KEY;
}

export function compositeRowKey(stageKey: string, laneId: string): string {
  return `${stageKey}::${laneId}`;
}

export function validDuration(span: TraceSpan): number {
  const dur = span.duration_ms;
  return typeof dur === 'number' && Number.isFinite(dur) && dur >= 0 ? dur : 0;
}

export function partitionSpans(spans: TraceSpan[]): { timedSpans: TraceSpan[]; untimedSpans: TraceSpan[] } {
  const timedSpans: TraceSpan[] = [];
  const untimedSpans: TraceSpan[] = [];
  for (const span of spans) {
    if (isValidSpanTs(span)) timedSpans.push(span);
    else untimedSpans.push(span);
  }
  return { timedSpans, untimedSpans };
}

export function resolveFullBounds(
  timeline: TraceTimelineResponse,
  timedSpans: TraceSpan[],
): { fullStartMs: number; fullEndMs: number } {
  const bounds = timeline.time_bounds;
  let start = typeof bounds?.start_ms === 'number' && Number.isFinite(bounds.start_ms) ? bounds.start_ms : null;
  let end = typeof bounds?.end_ms === 'number' && Number.isFinite(bounds.end_ms) ? bounds.end_ms : null;
  for (const span of timedSpans) {
    const ts = span.ts_ms as number;
    const finish = ts + validDuration(span);
    if (start === null || ts < start) start = ts;
    if (end === null || finish > end) end = finish;
  }
  if (start === null || end === null || end <= start) {
    start = start ?? 0;
    end = start + 1000;
  }
  return { fullStartMs: start, fullEndMs: end };
}

function mergeActiveIntervals(timedSpans: TraceSpan[]): Array<{ startMs: number; endMs: number }> {
  const intervals = timedSpans
    .map((span) => {
      const startMs = span.ts_ms as number;
      return { startMs, endMs: startMs + validDuration(span) };
    })
    .sort((a, b) => a.startMs - b.startMs || a.endMs - b.endMs);
  const merged: Array<{ startMs: number; endMs: number }> = [];
  for (const item of intervals) {
    const last = merged[merged.length - 1];
    if (last && item.startMs <= last.endMs) {
      if (item.endMs > last.endMs) last.endMs = item.endMs;
    } else {
      merged.push({ ...item });
    }
  }
  return merged;
}

export function findLongIdleGaps(
  timedSpans: TraceSpan[],
  fullStartMs: number,
  fullEndMs: number,
): IdleGap[] {
  const merged = mergeActiveIntervals(timedSpans);
  if (merged.length === 0) return [];
  const gaps: IdleGap[] = [];
  const pushGap = (startMs: number, endMs: number) => {
    if (endMs - startMs > COMPACT_LONG_GAP_MS) {
      gaps.push({ startMs, endMs, durationMs: endMs - startMs });
    }
  };
  pushGap(fullStartMs, merged[0].startMs);
  for (let index = 1; index < merged.length; index += 1) {
    pushGap(merged[index - 1].endMs, merged[index].startMs);
  }
  pushGap(merged[merged.length - 1].endMs, fullEndMs);
  return gaps;
}

export function findTimelineIdleGaps(timeline: TraceTimelineResponse): IdleGap[] {
  const { timedSpans } = partitionSpans(timeline.spans ?? []);
  if (timedSpans.length === 0) return [];
  const { fullStartMs, fullEndMs } = resolveFullBounds(timeline, timedSpans);
  if (fullEndMs - fullStartMs <= COMPACT_MIN_TOTAL_SPAN_MS) return [];
  return findLongIdleGaps(timedSpans, fullStartMs, fullEndMs);
}

export function timelineHasLongIdleGaps(timeline: TraceTimelineResponse): boolean {
  return findTimelineIdleGaps(timeline).length > 0;
}

interface RawPiece {
  kind: 'linear' | 'gap';
  realStartMs: number;
  realEndMs: number;
  gap?: IdleGap;
}

function visibleGapSpans(gaps: IdleGap[], viewStartMs: number, viewEndMs: number): RawPiece[] {
  const pieces: RawPiece[] = [];
  let cursor = viewStartMs;
  for (const gap of gaps) {
    const startMs = Math.max(gap.startMs, viewStartMs);
    const endMs = Math.min(gap.endMs, viewEndMs);
    if (endMs <= startMs) continue;
    if (startMs > cursor) {
      pieces.push({ kind: 'linear', realStartMs: cursor, realEndMs: startMs });
    }
    pieces.push({ kind: 'gap', realStartMs: startMs, realEndMs: endMs, gap });
    cursor = endMs;
  }
  if (cursor < viewEndMs) pieces.push({ kind: 'linear', realStartMs: cursor, realEndMs: viewEndMs });
  return pieces;
}

const COMPACT_WEIGHT_OFFSET_MS = 1000;
const COMPACT_WEIGHT_ZERO = Math.pow(COMPACT_WEIGHT_OFFSET_MS, 0.45);

function compactLinearWeight(realLength: number): number {
  if (realLength <= 0) return 0;
  return Math.pow(realLength + COMPACT_WEIGHT_OFFSET_MS, 0.45) - COMPACT_WEIGHT_ZERO;
}

function gapVisibleFraction(item: RawPiece): number {
  if (!item.gap || item.gap.durationMs <= 0) return 1;
  const visibleMs = item.realEndMs - item.realStartMs;
  return Math.max(0, Math.min(1, visibleMs / item.gap.durationMs));
}

function allocateCompactPieces(
  raw: RawPiece[],
  plotWidth: number,
): { pieces: TimeAxisPiece[]; breaks: LayoutBreak[]; gapPx: number } | null {
  const linearPieces = raw.filter((piece) => piece.kind === 'linear');
  const activeRealMs = linearPieces
    .reduce((sum, piece) => sum + (piece.realEndMs - piece.realStartMs), 0);
  const gapPieces = raw.filter((piece) => piece.kind === 'gap');
  const totalGapUnits = gapPieces.reduce((sum, piece) => sum + gapVisibleFraction(piece), 0);
  if (activeRealMs <= 0 || totalGapUnits <= 0 || linearPieces.length === 0) return null;
  let gapPx = Math.min(COMPACT_GAP_PX, Math.max(12, plotWidth * 0.18));
  if (gapPx * totalGapUnits > plotWidth * 0.22) gapPx = (plotWidth * 0.22) / totalGapUnits;
  const activeWidthPx = plotWidth - gapPx * totalGapUnits;
  if (!Number.isFinite(activeWidthPx) || activeWidthPx <= 0) return null;
  const totalWeight = linearPieces.reduce(
    (sum, piece) => sum + compactLinearWeight(piece.realEndMs - piece.realStartMs),
    0,
  );
  if (!Number.isFinite(totalWeight) || totalWeight <= 0) return null;
  const pieces: TimeAxisPiece[] = [];
  const breaks: LayoutBreak[] = [];
  let x = PLOT_LEFT_PADDING;
  for (let index = 0; index < raw.length; index += 1) {
    const item = raw[index];
    const realLength = item.realEndMs - item.realStartMs;
    const widthPx = item.kind === 'gap'
      ? gapPx * gapVisibleFraction(item)
      : activeWidthPx * (compactLinearWeight(realLength) / totalWeight);
    const xEnd = index === raw.length - 1 ? PLOT_LEFT_PADDING + plotWidth : x + widthPx;
    const piece: TimeAxisPiece = {
      kind: item.kind,
      realStartMs: item.realStartMs,
      realEndMs: item.realEndMs,
      xStart: x,
      xEnd,
    };
    pieces.push(piece);
    if (item.kind === 'gap' && item.gap) {
      breaks.push({
        x,
        width: xEnd - x,
        gapStartMs: item.gap.startMs,
        gapEndMs: item.gap.endMs,
        durationMs: item.gap.durationMs,
        label: `⋮ ${formatIdleSpan(item.gap.durationMs)}`,
      });
    }
    x = xEnd;
  }
  return { pieces, breaks, gapPx };
}

function buildLinearAxis(viewStartMs: number, viewEndMs: number, plotWidth: number): TimeAxis {
  const left = PLOT_LEFT_PADDING;
  const right = PLOT_LEFT_PADDING + plotWidth;
  const pieces: TimeAxisPiece[] = [{
    kind: 'linear', realStartMs: viewStartMs, realEndMs: viewEndMs, xStart: left, xEnd: right,
  }];
  const xForMs = (ms: number): number => {
    if (ms <= viewStartMs) return left;
    if (ms >= viewEndMs) return right;
    return left + ((ms - viewStartMs) / Math.max(1, viewEndMs - viewStartMs)) * plotWidth;
  };
  const msForX = (x: number): number => {
    const ratio = Math.max(0, Math.min(1, (x - left) / Math.max(1, plotWidth)));
    return viewStartMs + ratio * (viewEndMs - viewStartMs);
  };
  return {
    compact: false, viewStartMs, viewEndMs, plotWidth, gapPx: 0,
    pieces, breaks: [], xForMs, msForX,
  };
}

function buildPiecewiseAxis(
  pieces: TimeAxisPiece[],
  breaks: LayoutBreak[],
  viewStartMs: number,
  viewEndMs: number,
  plotWidth: number,
  gapPx: number,
): TimeAxis {
  const left = PLOT_LEFT_PADDING;
  const right = PLOT_LEFT_PADDING + plotWidth;
  const xForMs = (ms: number): number => {
    if (ms <= viewStartMs) return left;
    if (ms >= viewEndMs) return right;
    for (const piece of pieces) {
      if (ms > piece.realEndMs) continue;
      const realLength = piece.realEndMs - piece.realStartMs;
      if (realLength <= 0) return piece.xStart;
      const ratio = Math.max(0, Math.min(1, (ms - piece.realStartMs) / realLength));
      return piece.xStart + ratio * (piece.xEnd - piece.xStart);
    }
    return right;
  };
  const msForX = (x: number): number => {
    const clamped = Math.max(left, Math.min(right, x));
    for (const piece of pieces) {
      if (clamped > piece.xEnd) continue;
      const pxLength = piece.xEnd - piece.xStart;
      if (pxLength <= 0) return piece.realStartMs;
      const ratio = Math.max(0, Math.min(1, (clamped - piece.xStart) / pxLength));
      return piece.realStartMs + ratio * (piece.realEndMs - piece.realStartMs);
    }
    return viewEndMs;
  };
  return {
    compact: true, viewStartMs, viewEndMs, plotWidth, gapPx,
    pieces, breaks, xForMs, msForX,
  };
}

export function buildTimeAxis(
  gaps: IdleGap[],
  viewStartMs: number,
  viewEndMs: number,
  width: number,
  compact: boolean,
): TimeAxis {
  const plotWidth = Math.max(1, width - PLOT_LEFT_PADDING - PLOT_RIGHT_PADDING);
  const safeEndMs = viewEndMs > viewStartMs ? viewEndMs : viewStartMs + 1;
  if (compact && gaps.length > 0) {
    const raw = visibleGapSpans(gaps, viewStartMs, safeEndMs);
    const allocated = allocateCompactPieces(raw, plotWidth);
    if (allocated) {
      return buildPiecewiseAxis(
        allocated.pieces, allocated.breaks, viewStartMs, safeEndMs, plotWidth, allocated.gapPx,
      );
    }
  }
  return buildLinearAxis(viewStartMs, safeEndMs, plotWidth);
}

function collectStageLanes(
  stage: TraceStageTrack,
  stageKey: string,
  timedSpans: TraceSpan[],
): Map<string, string> {
  const lanes = new Map<string, string>();
  for (const lane of stage.lanes ?? []) {
    lanes.set(lane?.lane_id ?? DEFAULT_STAGE_KEY, formatLaneLabel(lane?.lane_label));
  }
  for (const span of timedSpans) {
    if (spanStageKey(span) !== stageKey) continue;
    const laneId = spanLaneId(span);
    if (!lanes.has(laneId)) lanes.set(laneId, '执行泳道');
  }
  return lanes;
}

function buildRowSkeleton(
  stages: TraceStageTrack[],
  collapsedStages: Set<string>,
  timedSpans: TraceSpan[],
): LayoutRow[] {
  const rows: LayoutRow[] = [];
  const seenKeys = new Set<string>();
  for (const stage of stages) {
    if (!stage) continue;
    const stageKey = stage.stage_id ?? DEFAULT_STAGE_KEY;
    const stageLabel = cleanDisplayTitle(stage.stage_label || '执行时间线') || '执行时间线';
    rows.push({
      key: `stage::${stageKey}`, stageKey, stageLabel, laneId: '', laneLabel: '',
      kind: 'stage', spanCount: 0, height: 0, y: 0,
    });
    if (collapsedStages.has(stageKey)) continue;
    for (const [laneId, laneLabel] of collectStageLanes(stage, stageKey, timedSpans)) {
      const key = compositeRowKey(stageKey, laneId);
      if (seenKeys.has(key)) continue;
      seenKeys.add(key);
      rows.push({
        key, stageKey, stageLabel, laneId, laneLabel,
        kind: 'lane', spanCount: 0, height: 0, y: 0,
      });
    }
  }
  return rows;
}

interface DepthAssignment {
  depthBySpan: Map<string, number>;
  laneDepthMax: Map<string, number>;
}

function assignSubrowDepths(timedSpans: TraceSpan[]): DepthAssignment {
  const sorted = [...timedSpans].sort((a, b) => (a.ts_ms as number) - (b.ts_ms as number));
  const endsByRow = new Map<string, number[]>();
  const depthBySpan = new Map<string, number>();
  for (const span of sorted) {
    const key = compositeRowKey(spanStageKey(span), spanLaneId(span));
    const ends = endsByRow.get(key) ?? [];
    const ts = span.ts_ms as number;
    let depth = ends.findIndex((end) => end <= ts);
    if (depth === -1) {
      depth = ends.length;
      ends.push(ts + validDuration(span));
    } else {
      ends[depth] = ts + validDuration(span);
    }
    endsByRow.set(key, ends);
    if (span.span_id) depthBySpan.set(span.span_id, depth);
  }
  const laneDepthMax = new Map<string, number>();
  for (const [key, ends] of endsByRow) laneDepthMax.set(key, ends.length - 1);
  return { depthBySpan, laneDepthMax };
}

interface FinalizedRows {
  rows: LayoutRow[];
  totalHeight: number;
  hiddenEmptyLaneCount: number;
}

function appendSpanCounts(
  stageCounts: Map<string, number>,
  laneCounts: Map<string, number>,
  allSpans: TraceSpan[],
): void {
  for (const span of allSpans) {
    const stageKey = spanStageKey(span);
    const laneKey = compositeRowKey(stageKey, spanLaneId(span));
    stageCounts.set(stageKey, (stageCounts.get(stageKey) ?? 0) + 1);
    laneCounts.set(laneKey, (laneCounts.get(laneKey) ?? 0) + 1);
  }
}

function measureRows(
  rows: LayoutRow[],
  laneDepthMax: Map<string, number>,
  stageCounts: Map<string, number>,
  laneCounts: Map<string, number>,
): void {
  for (const row of rows) {
    row.height = row.kind === 'stage'
      ? STAGE_HEADER_HEIGHT
      : Math.max(LANE_BASE_HEIGHT, (laneDepthMax.get(row.key) ?? 0) * SUBROW_HEIGHT + SUBROW_HEIGHT + SUBROW_PADDING);
    row.spanCount = row.kind === 'stage'
      ? (stageCounts.get(row.stageKey) ?? 0)
      : (laneCounts.get(row.key) ?? 0);
  }
}

function finalizeRows(
  rows: LayoutRow[],
  laneDepthMax: Map<string, number>,
  allSpans: TraceSpan[],
  timedSpans: TraceSpan[],
  hideEmptyLanes: boolean,
): FinalizedRows {
  const stageCounts = new Map<string, number>();
  const laneCounts = new Map<string, number>();
  appendSpanCounts(stageCounts, laneCounts, allSpans);
  const timedStageCounts = new Map<string, number>();
  const timedLaneCounts = new Map<string, number>();
  appendSpanCounts(timedStageCounts, timedLaneCounts, timedSpans);
  measureRows(rows, laneDepthMax, stageCounts, laneCounts);
  let hiddenEmptyLaneCount = 0;
  let visibleRows = rows;
  if (hideEmptyLanes && timedSpans.length > 0) {
    visibleRows = rows.filter((row) => {
      const hasTimedSpans = row.kind === 'stage'
        ? (timedStageCounts.get(row.stageKey) ?? 0) > 0
        : (timedLaneCounts.get(row.key) ?? 0) > 0;
      if (hasTimedSpans) return true;
      if (row.kind === 'lane') hiddenEmptyLaneCount += 1;
      return false;
    });
  }
  let y = RULER_HEIGHT;
  for (const row of visibleRows) {
    row.y = y;
    y += row.height;
  }
  return { rows: visibleRows, totalHeight: y, hiddenEmptyLaneCount };
}

export function spanWaveKey(span: TraceSpan): string | null {
  return spanRawWaveKey(span);
}

function buildLayoutBoxes(
  timedSpans: TraceSpan[],
  rows: LayoutRow[],
  depthBySpan: Map<string, number>,
  axis: TimeAxis,
  waveMap: Map<string, SpanWaveMeta>,
): LayoutBox[] {
  const rowByKey = new Map(rows.filter((row) => row.kind === 'lane').map((row) => [row.key, row]));
  const boxes: LayoutBox[] = [];
  for (const span of timedSpans) {
    const key = compositeRowKey(spanStageKey(span), spanLaneId(span));
    const row = rowByKey.get(key);
    if (!row) continue;
    const ts = span.ts_ms as number;
    const duration = validDuration(span);
    const finish = ts + duration;
    if (finish < axis.viewStartMs || ts > axis.viewEndMs) continue;
    const startX = axis.xForMs(ts);
    const endX = axis.xForMs(finish);
    const scaledWidth = Math.max(0, endX - startX);
    const depth = depthBySpan.get(span.span_id ?? '') ?? 0;
    const waveInfo = span.span_id ? waveMap.get(span.span_id) : undefined;
    boxes.push({
      span,
      rowKey: key,
      x: startX,
      y: row.y + SUBROW_PADDING / 2 + depth * SUBROW_HEIGHT,
      width: Math.max(MIN_PILL_WIDTH, scaledWidth),
      height: BAR_HEIGHT,
      depth,
      instant: duration === 0,
      trailingSpacePx: 0,
      waveKey: waveInfo?.waveId ?? null,
      waveTitle: waveInfo?.title ?? '',
    });
  }
  const bySubrow = new Map<string, LayoutBox[]>();
  for (const box of boxes) {
    const subKey = `${box.rowKey}::${box.depth}`;
    const list = bySubrow.get(subKey);
    if (list) list.push(box);
    else bySubrow.set(subKey, [box]);
  }
  const rightEdge = PLOT_LEFT_PADDING + axis.plotWidth;
  for (const list of bySubrow.values()) {
    list.sort((a, b) => a.x - b.x);
    for (let index = 0; index < list.length; index += 1) {
      const current = list[index];
      const nextX = index + 1 < list.length ? list[index + 1].x : rightEdge;
      current.trailingSpacePx = Math.max(0, nextX - (current.x + current.width) - 6);
    }
  }
  return boxes;
}

export function computePerfettoLayout(
  timeline: TraceTimelineResponse,
  collapsedStages: Set<string>,
  viewport: { startMs: number; endMs: number },
  width: number,
  compact = false,
  hideEmptyLanes = false,
): PerfettoLayout {
  const allSpans = timeline.spans ?? [];
  const { timedSpans, untimedSpans } = partitionSpans(allSpans);
  const { fullStartMs, fullEndMs } = resolveFullBounds(timeline, timedSpans);
  const skeleton = buildRowSkeleton(timeline.stage_tracks ?? [], collapsedStages, timedSpans);
  const { depthBySpan, laneDepthMax } = assignSubrowDepths(timedSpans);
  const finalized = finalizeRows(skeleton, laneDepthMax, allSpans, timedSpans, hideEmptyLanes);
  const rows = finalized.rows;
  const viewStartMs = viewport.startMs;
  const viewEndMs = viewport.endMs > viewStartMs ? viewport.endMs : viewStartMs + 1;
  const gaps = compact && fullEndMs - fullStartMs > COMPACT_MIN_TOTAL_SPAN_MS
    ? findLongIdleGaps(timedSpans, fullStartMs, fullEndMs)
    : [];
  const axis = buildTimeAxis(gaps, viewStartMs, viewEndMs, width, compact && gaps.length > 0);
  const waveMap = buildSpanWaveIdMap(timedSpans);
  const boxes = buildLayoutBoxes(timedSpans, rows, depthBySpan, axis, waveMap);
  const boxBySpanId = new Map<string, LayoutBox>();
  for (const box of boxes) {
    if (box.span.span_id) boxBySpanId.set(box.span.span_id, box);
  }
  return {
    rows, boxes, boxBySpanId, timedSpans, untimedSpans,
    totalHeight: finalized.totalHeight, rulerHeight: RULER_HEIGHT,
    viewStartMs, viewEndMs: axis.viewEndMs, fullStartMs, fullEndMs,
    axis, breaks: axis.breaks, plotWidth: axis.plotWidth, compact: axis.compact,
    hiddenEmptyLaneCount: finalized.hiddenEmptyLaneCount,
  };
}
