import * as React from 'react';
import { isValidSpanTs, type TraceSpan, type TraceTimelineResponse } from '../../lib/traceApi';
import {
  badgeLabel, badgeTone, cleanDisplayTitle, formatDuration, formatWallClockShort,
  formatWaveSubtitle,
} from './format';
import type { PerfettoLayout, TimeAxis } from './perfettoLayout';
import { hitTestSpan } from './perfettoRender';
import { Badge } from '../ui/badge';

type DragMode = 'pan' | 'zoom';

interface DragState {
  startX: number;
  lastX: number;
  moved: boolean;
  mode: DragMode;
}

interface ZoomBand {
  x1: number;
  x2: number;
}

interface DragInteraction {
  isDragging: boolean;
  dragMode: DragMode | null;
  dragZoomBand: ZoomBand | null;
  onPointerDown: (event: React.PointerEvent<HTMLCanvasElement>) => void;
  onPointerMove: (event: React.PointerEvent<HTMLCanvasElement>) => boolean;
  onPointerUp: (event: React.PointerEvent<HTMLCanvasElement>) => void;
}

function eventCoords(event: React.MouseEvent<HTMLCanvasElement>): { x: number; y: number } {
  const rect = event.currentTarget.getBoundingClientRect();
  return { x: event.clientX - rect.left, y: event.clientY - rect.top };
}

export function compactPanDeltaMs(axis: TimeAxis, deltaPx: number): number {
  if (!Number.isFinite(deltaPx) || deltaPx === 0) return 0;
  if (!axis.compact) {
    const spanMs = Math.max(1, axis.viewEndMs - axis.viewStartMs);
    return -(deltaPx / Math.max(1, axis.plotWidth)) * spanMs;
  }
  let activeMs = 0;
  let activePx = 0;
  for (const piece of axis.pieces) {
    if (piece.kind !== 'linear') continue;
    activeMs += Math.max(0, piece.realEndMs - piece.realStartMs);
    activePx += Math.max(0, piece.xEnd - piece.xStart);
  }
  const rate = activePx > 0 && activeMs > 0
    ? activeMs / activePx
    : Math.max(1, axis.viewEndMs - axis.viewStartMs) / Math.max(1, axis.plotWidth);
  return -deltaPx * rate;
}

function resolveDragMode(layout: PerfettoLayout, shiftKey: boolean): DragMode {
  const viewSpan = layout.viewEndMs - layout.viewStartMs;
  const fullSpan = layout.fullEndMs - layout.fullStartMs;
  const isZoomed = viewSpan < fullSpan * 0.999;
  return isZoomed && !shiftKey ? 'pan' : 'zoom';
}

function cursorClassFor(dragMode: DragMode | null, isDragging: boolean): string {
  if (dragMode === 'zoom') return 'cursor-col-resize';
  return isDragging ? 'cursor-grabbing' : 'cursor-grab';
}

function useDragInteraction(
  layout: PerfettoLayout,
  panByMs: (deltaMs: number) => void,
  setRange: ((startMs: number, endMs: number) => void) | undefined,
  onSelectSpan: (span: TraceSpan | null) => void,
): DragInteraction {
  const dragRef = React.useRef<DragState | null>(null);
  const [isDragging, setIsDragging] = React.useState(false);
  const [dragMode, setDragMode] = React.useState<DragMode | null>(null);
  const [dragZoomBand, setDragZoomBand] = React.useState<ZoomBand | null>(null);

  const onPointerDown = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const point = eventCoords(event);
    const mode = resolveDragMode(layout, event.shiftKey);
    dragRef.current = { startX: point.x, lastX: point.x, moved: false, mode };
    setDragMode(mode);
    setIsDragging(true);
    setDragZoomBand(null);
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const onPointerMove = (event: React.PointerEvent<HTMLCanvasElement>): boolean => {
    const drag = dragRef.current;
    if (!drag) return false;
    const point = eventCoords(event);
    if (drag.mode === 'pan') {
      const deltaPx = point.x - drag.lastX;
      drag.lastX = point.x;
      if (Math.abs(point.x - drag.startX) > 3) drag.moved = true;
      panByMs(compactPanDeltaMs(layout.axis, deltaPx));
      return true;
    }
    if (Math.abs(point.x - drag.startX) > 6) {
      drag.moved = true;
      setDragZoomBand({
        x1: Math.min(drag.startX, point.x),
        x2: Math.max(drag.startX, point.x),
      });
    }
    return true;
  };

  const onPointerUp = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const drag = dragRef.current;
    const band = dragZoomBand;
    dragRef.current = null;
    setIsDragging(false);
    setDragMode(null);
    setDragZoomBand(null);
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    if (!drag) return;
    if (!drag.moved) {
      const point = eventCoords(event);
      onSelectSpan(hitTestSpan(layout, point.x, point.y));
      return;
    }
    if (drag.mode === 'zoom' && band && band.x2 - band.x1 >= 8) {
      setRange?.(layout.axis.msForX(band.x1), layout.axis.msForX(band.x2));
    }
  };

  return { isDragging, dragMode, dragZoomBand, onPointerDown, onPointerMove, onPointerUp };
}

export interface CanvasTooltipProps {
  span: TraceSpan;
  x: number;
  y: number;
  width: number;
  hasMore?: boolean;
}

export function CanvasTooltip({ span, x, y, width, hasMore }: CanvasTooltipProps) {
  const wave = formatWaveSubtitle(span.subtitle);
  const startClock = formatWallClockShort(span.ts_ms, true);
  return (
    <div
      className="pointer-events-none absolute z-20 max-w-[320px] rounded-lg border border-border-strong bg-surface/96 px-3 py-2 text-[11px] shadow-lg backdrop-blur-sm"
      style={{ left: Math.min(x + 12, Math.max(0, width - 320)), top: Math.max(4, y + 14) }}
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <Badge variant={badgeTone(span.status_badge)} className="px-1.5 py-0 text-[10px]">
          {badgeLabel(span.status_badge, span.status)}
        </Badge>
        {span.role_label && (
          <span className="rounded bg-surface-muted px-1.5 py-0.5 text-[10px] text-muted">
            {span.role_label}
          </span>
        )}
        <span className="ml-auto font-mono text-[10px] font-medium text-foreground">
          {formatDuration(span.duration_ms)}
        </span>
      </div>
      <div className="mt-1.5 font-semibold leading-4 text-foreground">
        {cleanDisplayTitle(span.semantic_title) || span.semantic_title || '未命名 Span'}
      </div>
      {wave && <div className="mt-0.5 truncate text-[10px] text-accent">{wave}</div>}
      {startClock && (
        <div className="mt-1 font-mono text-[10px] text-muted">开始时刻：{startClock}</div>
      )}
      {hasMore && <div className="mt-0.5 text-[10px] text-muted">可点击顶部按钮加载更多历史轨迹</div>}
    </div>
  );
}

export interface CanvasSurfaceProps {
  canvasRef: React.RefObject<HTMLCanvasElement | null>;
  width: number;
  height: number;
  layout: PerfettoLayout;
  timeline: TraceTimelineResponse;
  selectedSpan: TraceSpan | null;
  onSelectSpan: (span: TraceSpan | null) => void;
  onHoverChange?: (spanId: string | null) => void;
  onCursorMove?: (cursorX: number | null) => void;
  panByMs: (deltaMs: number) => void;
  setRange?: (startMs: number, endMs: number) => void;
  zoomToSpan?: (span: TraceSpan) => void;
  hasMore?: boolean;
}

export function CanvasSurface({
  canvasRef, width, height, layout, timeline, selectedSpan,
  onSelectSpan, onHoverChange, onCursorMove, panByMs, setRange, zoomToSpan, hasMore,
}: CanvasSurfaceProps) {
  const drag = useDragInteraction(layout, panByMs, setRange, onSelectSpan);
  const [hoveredId, setHoveredId] = React.useState<string | null>(null);
  const [tooltipPos, setTooltipPos] = React.useState<{ x: number; y: number } | null>(null);

  const reportHover = (spanId: string | null) => {
    setHoveredId(spanId);
    onHoverChange?.(spanId);
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const point = eventCoords(event);
    onCursorMove?.(point.x);
    if (drag.onPointerMove(event)) return;
    const span = hitTestSpan(layout, point.x, point.y);
    reportHover(span?.span_id ?? null);
    setTooltipPos(span ? point : null);
  };

  const handlePointerLeave = () => {
    reportHover(null);
    onCursorMove?.(null);
    setTooltipPos(null);
  };

  const handleDoubleClick = (event: React.MouseEvent<HTMLCanvasElement>) => {
    const point = eventCoords(event);
    const span = hitTestSpan(layout, point.x, point.y);
    if (span && isValidSpanTs(span)) zoomToSpan?.(span);
  };

  const hoveredSpan = hoveredId
    ? (timeline.spans ?? []).find((span) => span.span_id === hoveredId) ?? null
    : null;
  const cursor = cursorClassFor(drag.dragMode, drag.isDragging);

  return (
    <div className="relative min-w-0 flex-1">
      <canvas
        ref={canvasRef}
        data-testid="f1-trace-canvas"
        className={`block select-none ${cursor}`}
        style={{ width: `${width}px`, height: `${height}px` }}
        onPointerDown={drag.onPointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={drag.onPointerUp}
        onPointerLeave={handlePointerLeave}
        onDoubleClick={handleDoubleClick}
      />
      {drag.dragZoomBand && (
        <div
          data-testid="f6-drag-zoom-overlay"
          className="pointer-events-none absolute inset-y-0 border-x border-accent bg-accent/15"
          style={{
            left: drag.dragZoomBand.x1,
            width: drag.dragZoomBand.x2 - drag.dragZoomBand.x1,
          }}
        />
      )}
      {hoveredSpan && tooltipPos && (
        <CanvasTooltip span={hoveredSpan} x={tooltipPos.x} y={tooltipPos.y} width={width} hasMore={hasMore} />
      )}
      {selectedSpan?.span_id && (
        <span className="sr-only" aria-live="polite">已选中 {selectedSpan.semantic_title || '未命名 Span'}</span>
      )}
    </div>
  );
}
