import * as React from 'react';
import type { TraceSpan, TraceTimelineResponse } from '../../lib/traceApi';
import { Button } from '../ui/button';
import { CanvasSurface, compactPanDeltaMs } from './CanvasSurface';
import {
  computePerfettoLayout, findTimelineIdleGaps, partitionSpans, resolveFullBounds, validDuration,
  type PerfettoLayout,
} from './perfettoLayout';
import { flowCountLabel, renderPerfettoCanvas, type PerfettoRenderOptions } from './perfettoRender';
import { MinimapBar, PerfettoToolbar, TrackTree } from './PerfettoToolbar';
import { SpanHitlist, UntimedStrip } from './SpanStrip';
import { useDarkTheme, usePerfettoViewport, type Viewport } from './usePerfettoViewport';

export interface RangeFocusRequest {
  projectKey?: string;
  startMs: number;
  endMs: number;
  leadSpan?: TraceSpan | null;
  resetFit?: boolean;
  seq: number;
}

export interface PerfettoTimelineCanvasProps {
  timeline: TraceTimelineResponse;
  selectedSpan: TraceSpan | null;
  onSelectSpan: (span: TraceSpan | null) => void;
  focusRequest?: { spanId: string; seq: number } | null;
  onConsumeFocusRequest?: () => void;
  rangeFocusRequest?: RangeFocusRequest | null;
  onConsumeRangeFocus?: () => void;
  collapsedStages: Set<string>;
  onToggleStage: (stageKey: string) => void;
  hasMore?: boolean;
  inspector?: React.ReactNode;
}

interface CompactModeState {
  compact: boolean;
  hasLongIdle: boolean;
  gapCount: number;
  toggle: () => void;
}

function useCompactTimeline(timeline: TraceTimelineResponse): CompactModeState {
  const gapCount = React.useMemo(() => findTimelineIdleGaps(timeline).length, [timeline]);
  const hasLongIdle = gapCount > 0;
  const [compact, setCompact] = React.useState(hasLongIdle);
  React.useEffect(() => {
    setCompact(hasLongIdle);
  }, [timeline, hasLongIdle]);
  const toggle = React.useCallback(() => {
    if (hasLongIdle) setCompact((value) => !value);
  }, [hasLongIdle]);
  return { compact: compact && hasLongIdle, hasLongIdle, gapCount, toggle };
}

interface CompactToggleBarProps {
  hasLongIdle: boolean;
  compact: boolean;
  gapCount: number;
  onToggle: () => void;
}

function CompactToggleBar({ hasLongIdle, compact, gapCount, onToggle }: CompactToggleBarProps) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-subtle bg-surface px-3 py-1">
      <div className="flex flex-wrap items-center gap-2">
        <Button
          variant={compact ? 'secondary' : 'outline'}
          size="sm"
          className="h-6 px-2"
          data-testid="f4-timeline-compact-toggle"
          aria-pressed={compact}
          disabled={!hasLongIdle}
          title={hasLongIdle ? '切换紧凑/线性时间轴' : '当前时间线无长空闲间隔，保持线性时间轴'}
          onClick={onToggle}
        >
          {compact ? '紧凑时间轴' : '线性时间轴'}
        </Button>
        {compact && gapCount > 0 ? (
          <span className="text-[10px] text-muted">
            已自动折叠 {gapCount} 段长空闲（斜纹断轴），点击可切回严格等比例线性时间轴
          </span>
        ) : (
          <span className="text-[10px] text-muted">
            严格等比例线性时间轴 · 全景密度缩略图支持点击或拖拽跳转
          </span>
        )}
      </div>
      <span className="hidden text-[10px] text-muted md:inline">
        框选放大 · 放大后拖拽平移 · 滚轮缩放 · 双击 Span 4× 聚焦 · W/S/A/D/0 快捷键
      </span>
    </div>
  );
}

function useCanvasWidth(
  ref: React.RefObject<HTMLDivElement | null>,
  trackTreeCollapsed: boolean,
): number {
  const [width, setWidth] = React.useState(960);
  React.useLayoutEffect(() => {
    const node = ref.current;
    if (!node) return;
    const update = () => setWidth(Math.max(360, Math.floor(node.clientWidth)));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(node);
    const frame = requestAnimationFrame(update);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
    };
  }, [ref, trackTreeCollapsed]);
  return width;
}

function useCanvasDraw(
  canvasRef: React.RefObject<HTMLCanvasElement | null>,
  layout: PerfettoLayout,
  options: PerfettoRenderOptions,
): void {
  React.useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.floor(options.width * dpr));
    canvas.height = Math.max(1, Math.floor(options.height * dpr));
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    renderPerfettoCanvas(ctx, layout, options);
  }, [canvasRef, layout, options]);
}

function useWheelZoom(
  canvasRef: React.RefObject<HTMLCanvasElement | null>,
  layout: PerfettoLayout,
  zoom: (factor: number, anchorRatio?: number) => void,
  panByMs: (deltaMs: number) => void,
): void {
  React.useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const localX = Math.max(0, Math.min(layout.plotWidth, event.clientX - rect.left));
      const horizontal = event.shiftKey || Math.abs(event.deltaX) > Math.abs(event.deltaY);
      if (horizontal) {
        const delta = Math.abs(event.deltaX) > Math.abs(event.deltaY)
          ? event.deltaX
          : event.deltaY;
        panByMs(compactPanDeltaMs(layout.axis, -delta));
        return;
      }
      const anchorMs = layout.axis.msForX(localX);
      const spanMs = Math.max(1, layout.viewEndMs - layout.viewStartMs);
      const ratio = Math.max(0, Math.min(1, (anchorMs - layout.viewStartMs) / spanMs));
      zoom(event.deltaY < 0 ? 0.8 : 1.25, ratio);
    };
    canvas.addEventListener('wheel', onWheel, { passive: false });
    return () => canvas.removeEventListener('wheel', onWheel);
  }, [canvasRef, layout, zoom, panByMs]);
}

function useFocusRequest(
  focusRequest: { spanId: string; seq: number } | null | undefined,
  spans: TraceSpan[],
  centerAtMs: (ms: number) => void,
  onSelectSpan: (span: TraceSpan | null) => void,
  onConsumeFocusRequest?: () => void,
): void {
  const seqRef = React.useRef<number>(0);
  React.useEffect(() => {
    if (!focusRequest || focusRequest.seq === seqRef.current) return;
    seqRef.current = focusRequest.seq;
    onConsumeFocusRequest?.();
    const span = spans.find((item) => item.span_id === focusRequest.spanId);
    if (!span) return;
    onSelectSpan(span);
    if (typeof span.ts_ms === 'number' && Number.isFinite(span.ts_ms)) {
      centerAtMs(span.ts_ms);
    }
  }, [focusRequest, spans, centerAtMs, onSelectSpan, onConsumeFocusRequest]);
}

function useRangeFocusRequest(
  rangeFocusRequest: RangeFocusRequest | null | undefined,
  fullStartMs: number,
  fullEndMs: number,
  setRange: (startMs: number, endMs: number) => void,
  fit: () => void,
  onSelectSpan: (span: TraceSpan | null) => void,
  onConsumeRangeFocus?: () => void,
): void {
  const seqRef = React.useRef<number>(0);
  React.useEffect(() => {
    if (!rangeFocusRequest || rangeFocusRequest.seq === seqRef.current) return;
    seqRef.current = rangeFocusRequest.seq;
    onConsumeRangeFocus?.();
    if (rangeFocusRequest.resetFit) {
      fit();
      return;
    }
    const rawSpan = Math.max(1_000, rangeFocusRequest.endMs - rangeFocusRequest.startMs);
    const fullSpan = Math.max(1, fullEndMs - fullStartMs);
    const padded = Math.max(rawSpan * 1.4, Math.min(fullSpan * 0.12, 60_000));
    const center = (rangeFocusRequest.startMs + rangeFocusRequest.endMs) / 2;
    setRange(center - padded / 2, center + padded / 2);
    if (rangeFocusRequest.leadSpan !== undefined) {
      onSelectSpan(rangeFocusRequest.leadSpan ?? null);
    }
  }, [rangeFocusRequest, fullStartMs, fullEndMs, setRange, fit, onSelectSpan, onConsumeRangeFocus]);
}

function handleCanvasKeyDown(
  event: React.KeyboardEvent<HTMLDivElement>,
  viewport: Viewport,
  actions: { zoom: (factor: number) => void; panByMs: (delta: number) => void; fit: () => void },
): void {
  const target = event.target as HTMLElement | null;
  if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA')) return;
  const span = viewport.endMs - viewport.startMs;
  const key = event.key.toLowerCase();
  if (key === 'w') { event.preventDefault(); actions.zoom(0.75); }
  else if (key === 's') { event.preventDefault(); actions.zoom(1.33); }
  else if (key === 'a') { event.preventDefault(); actions.panByMs(-span * 0.15); }
  else if (key === 'd') { event.preventDefault(); actions.panByMs(span * 0.15); }
  else if (key === '0') { event.preventDefault(); actions.fit(); }
}

interface TrackAreaProps {
  wrapRef: React.RefObject<HTMLDivElement | null>;
  canvasRef: React.RefObject<HTMLCanvasElement | null>;
  layout: PerfettoLayout;
  timeline: TraceTimelineResponse;
  collapsedStages: Set<string>;
  onToggleStage: (stageKey: string) => void;
  trackTreeCollapsed: boolean;
  onExpandTrackTree: () => void;
  selectedSpan: TraceSpan | null;
  onSelectSpan: (span: TraceSpan | null) => void;
  onHoverChange: (spanId: string | null) => void;
  onCursorMove: (cursorX: number | null) => void;
  viewportControls: ReturnType<typeof usePerfettoViewport>;
  setRange?: (startMs: number, endMs: number) => void;
  zoomToSpan?: (span: TraceSpan) => void;
  width: number;
  hasMore?: boolean;
}

function TrackArea({
  wrapRef, canvasRef, layout, timeline, collapsedStages, onToggleStage,
  trackTreeCollapsed, onExpandTrackTree,
  selectedSpan, onSelectSpan, onHoverChange, onCursorMove, viewportControls, setRange, zoomToSpan,
  width, hasMore,
}: TrackAreaProps) {
  return (
    <div
      className="flex overflow-hidden outline-none"
      tabIndex={0}
      aria-label="统一 Chrome Tracing 时间线画布"
      onKeyDown={(event) => handleCanvasKeyDown(event, viewportControls.viewport, viewportControls)}
    >
      <TrackTree
        rows={layout.rows}
        rulerHeight={layout.rulerHeight}
        collapsedStages={collapsedStages}
        onToggleStage={onToggleStage}
        collapsed={trackTreeCollapsed}
        onExpand={onExpandTrackTree}
      />
      <div ref={wrapRef} className="min-w-0 flex-1 overflow-hidden">
        <CanvasSurface
          canvasRef={canvasRef}
          width={width}
          height={layout.totalHeight}
          layout={layout}
          timeline={timeline}
          selectedSpan={selectedSpan}
          onSelectSpan={onSelectSpan}
          onHoverChange={onHoverChange}
          onCursorMove={onCursorMove}
          panByMs={viewportControls.panByMs}
          setRange={setRange}
          zoomToSpan={zoomToSpan}
          hasMore={hasMore}
        />
      </div>
    </div>
  );
}

function useTimelineCanvasController(
  timeline: TraceTimelineResponse,
  collapsedStages: Set<string>,
  selectedSpan: TraceSpan | null,
  wrapRef: React.RefObject<HTMLDivElement | null>,
  canvasRef: React.RefObject<HTMLCanvasElement | null>,
) {
  const dark = useDarkTheme();
  const [showFlows, setShowFlows] = React.useState(true);
  const [hoveredId, setHoveredId] = React.useState<string | null>(null);
  const [cursorX, setCursorX] = React.useState<number | null>(null);
  const [trackTreeCollapsed, setTrackTreeCollapsed] = React.useState(false);
  const width = useCanvasWidth(wrapRef, trackTreeCollapsed);
  const [hideEmptyLanes, setHideEmptyLanes] = React.useState(true);
  const compactMode = useCompactTimeline(timeline);
  const toggleTrackTree = React.useCallback(() => setTrackTreeCollapsed((v) => !v), []);
  const expandTrackTree = React.useCallback(() => setTrackTreeCollapsed(false), []);
  const toggleEmptyLanes = React.useCallback(() => setHideEmptyLanes((v) => !v), []);

  const { timedSpans, untimedSpans } = React.useMemo(
    () => partitionSpans(timeline.spans ?? []), [timeline.spans],
  );
  const bounds = React.useMemo(
    () => resolveFullBounds(timeline, timedSpans), [timeline, timedSpans],
  );
  const vp = usePerfettoViewport(bounds.fullStartMs, bounds.fullEndMs, compactMode.compact);
  const layout = React.useMemo(
    () => computePerfettoLayout(
      timeline, collapsedStages, vp.viewport, width, compactMode.compact, hideEmptyLanes,
    ),
    [timeline, collapsedStages, vp.viewport, width, compactMode.compact, hideEmptyLanes],
  );
  const renderOptions: PerfettoRenderOptions = React.useMemo(() => ({
    width, height: layout.totalHeight, dark, showFlows,
    flows: timeline.flows ?? [],
    selectedSpanId: selectedSpan?.span_id ?? null,
    hoveredSpanId: hoveredId,
    showInlineStageLabels: trackTreeCollapsed,
    cursorX,
  }), [
    width, layout.totalHeight, dark, showFlows, timeline.flows,
    selectedSpan?.span_id, hoveredId, trackTreeCollapsed, cursorX,
  ]);
  useCanvasDraw(canvasRef, layout, renderOptions);
  useWheelZoom(canvasRef, layout, vp.zoom, vp.panByMs);

  const viewSpan = vp.viewport.endMs - vp.viewport.startMs;
  const panLeft = React.useCallback(() => vp.panByMs(-(viewSpan * 0.2)), [vp.panByMs, viewSpan]);
  const panRight = React.useCallback(() => vp.panByMs(viewSpan * 0.2), [vp.panByMs, viewSpan]);
  const zoomToSpan = React.useCallback((span: TraceSpan) => {
    if (typeof span.ts_ms !== 'number' || !Number.isFinite(span.ts_ms)) return;
    const fullSpan = Math.max(1, bounds.fullEndMs - bounds.fullStartMs);
    const duration = validDuration(span);
    const targetSpan = Math.min(fullSpan * 0.25, Math.max(duration * 4, fullSpan * 0.08));
    const center = span.ts_ms + duration / 2;
    vp.setRange(center - targetSpan / 2, center + targetSpan / 2);
  }, [bounds.fullEndMs, bounds.fullStartMs, vp.setRange]);

  return {
    showFlows, setShowFlows, setHoveredId, setCursorX,
    trackTreeCollapsed, hideEmptyLanes,
    toggleTrackTree, expandTrackTree, toggleEmptyLanes,
    compactMode, timedSpans, untimedSpans, bounds, vp, layout, width,
    panLeft, panRight, zoomToSpan,
  };
}

interface TimelineDetailsSectionProps {
  inspector?: React.ReactNode;
  untimedSpans: TraceSpan[];
  timedSpans: TraceSpan[];
  fullStartMs: number;
  fullEndMs: number;
  selectedSpan: TraceSpan | null;
  onSelectSpan: (span: TraceSpan | null) => void;
}

function TimelineDetailsSection({
  inspector, untimedSpans, timedSpans, fullStartMs, fullEndMs, selectedSpan, onSelectSpan,
}: TimelineDetailsSectionProps) {
  return (
    <>
      {inspector && (
        <div className="border-t border-border-subtle bg-surface-muted/35 p-3" data-testid="f1-inspector-slot">
          {inspector}
        </div>
      )}
      <UntimedStrip
        spans={untimedSpans}
        selectedSpanId={selectedSpan?.span_id ?? null}
        onSelectSpan={onSelectSpan}
      />
      <SpanHitlist
        spans={timedSpans}
        fullStartMs={fullStartMs}
        fullEndMs={fullEndMs}
        selectedSpanId={selectedSpan?.span_id ?? null}
        onSelectSpan={onSelectSpan}
      />
    </>
  );
}

export function PerfettoTimelineCanvas({
  timeline, selectedSpan, onSelectSpan, focusRequest, onConsumeFocusRequest,
  rangeFocusRequest, onConsumeRangeFocus, collapsedStages, onToggleStage, hasMore, inspector,
}: PerfettoTimelineCanvasProps) {
  const wrapRef = React.useRef<HTMLDivElement>(null);
  const canvasRef = React.useRef<HTMLCanvasElement>(null);
  const controller = useTimelineCanvasController(
    timeline, collapsedStages, selectedSpan, wrapRef, canvasRef,
  );
  const {
    showFlows, setShowFlows, setHoveredId, setCursorX, trackTreeCollapsed, hideEmptyLanes,
    toggleTrackTree, expandTrackTree, toggleEmptyLanes,
    compactMode, timedSpans, untimedSpans, bounds, vp, layout, width,
    panLeft, panRight, zoomToSpan,
  } = controller;
  useFocusRequest(
    focusRequest, timeline.spans ?? [], vp.centerAtMs, onSelectSpan, onConsumeFocusRequest,
  );
  useRangeFocusRequest(
    rangeFocusRequest, bounds.fullStartMs, bounds.fullEndMs, vp.setRange, vp.fit,
    onSelectSpan, onConsumeRangeFocus,
  );

  return (
    <div className="overflow-hidden rounded-xl border border-border-subtle bg-surface shadow-[var(--synodx-shadow)]">
      <PerfettoToolbar
        spanCount={timeline.spans?.length ?? 0}
        flowSummary={flowCountLabel(timeline.flows ?? [], timeline.cross_page_flows ?? [])}
        showFlows={showFlows}
        onToggleFlows={() => setShowFlows((prev) => !prev)}
        onZoomIn={() => vp.zoom(0.75)}
        onZoomOut={() => vp.zoom(1.33)}
        onZoomFit={vp.fit}
        onPanLeft={panLeft}
        onPanRight={panRight}
        zoomPercent={vp.zoomPercent}
        trackTreeCollapsed={trackTreeCollapsed}
        onToggleTrackTree={toggleTrackTree}
        hideEmptyLanes={hideEmptyLanes}
        hiddenEmptyLaneCount={layout.hiddenEmptyLaneCount}
        onToggleEmptyLanes={toggleEmptyLanes}
        fullStartMs={bounds.fullStartMs}
        fullEndMs={bounds.fullEndMs}
      />
      <CompactToggleBar
        hasLongIdle={compactMode.hasLongIdle}
        compact={compactMode.compact}
        gapCount={compactMode.gapCount}
        onToggle={compactMode.toggle}
      />
      <MinimapBar
        fullStartMs={bounds.fullStartMs}
        fullEndMs={bounds.fullEndMs}
        viewStartMs={vp.viewport.startMs}
        viewEndMs={vp.viewport.endMs}
        timedSpans={timedSpans}
        onCenterAtMs={vp.centerAtMs}
      />
      <TrackArea
        wrapRef={wrapRef}
        canvasRef={canvasRef}
        layout={layout}
        timeline={timeline}
        collapsedStages={collapsedStages}
        onToggleStage={onToggleStage}
        trackTreeCollapsed={trackTreeCollapsed}
        onExpandTrackTree={expandTrackTree}
        selectedSpan={selectedSpan}
        onSelectSpan={onSelectSpan}
        onHoverChange={setHoveredId}
        onCursorMove={setCursorX}
        viewportControls={vp}
        setRange={vp.setRange}
        zoomToSpan={zoomToSpan}
        width={width}
        hasMore={hasMore}
      />
      <TimelineDetailsSection
        inspector={inspector}
        untimedSpans={untimedSpans}
        timedSpans={timedSpans}
        fullStartMs={bounds.fullStartMs}
        fullEndMs={bounds.fullEndMs}
        selectedSpan={selectedSpan}
        onSelectSpan={onSelectSpan}
      />
    </div>
  );
}
