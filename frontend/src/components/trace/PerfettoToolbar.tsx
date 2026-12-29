import { useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import {
  ChevronDown, ChevronLeft, ChevronRight, Clock, GitFork, Maximize2, PanelLeftClose,
  PanelLeftOpen, ZoomIn, ZoomOut,
} from 'lucide-react';
import type { TraceSpan } from '../../lib/traceApi';
import { Button } from '../ui/button';
import { formatTimelineWindowSummary } from './format';
import { classifyCanonicalSpanStatus } from './telemetryWaves';
import { validDuration, type LayoutRow } from './perfettoLayout';

export interface PerfettoToolbarProps {
  spanCount: number;
  flowSummary: string;
  showFlows: boolean;
  onToggleFlows: () => void;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onZoomFit: () => void;
  onPanLeft?: () => void;
  onPanRight?: () => void;
  zoomPercent: number;
  trackTreeCollapsed: boolean;
  onToggleTrackTree: () => void;
  hideEmptyLanes: boolean;
  hiddenEmptyLaneCount: number;
  onToggleEmptyLanes: () => void;
  fullStartMs?: number;
  fullEndMs?: number;
}

export function PerfettoToolbar({
  spanCount, flowSummary, showFlows, onToggleFlows, onZoomIn, onZoomOut, onZoomFit,
  onPanLeft, onPanRight, zoomPercent, trackTreeCollapsed, onToggleTrackTree,
  hideEmptyLanes, hiddenEmptyLaneCount, onToggleEmptyLanes,
  fullStartMs, fullEndMs,
}: PerfettoToolbarProps) {
  const windowSummary = useMemo(
    () => formatTimelineWindowSummary(fullStartMs, fullEndMs),
    [fullStartMs, fullEndMs],
  );
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-subtle bg-surface-muted/70 px-3 py-2">
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          variant={trackTreeCollapsed ? 'secondary' : 'outline'}
          size="sm"
          className="h-6.5 px-2"
          data-testid="f5-track-tree-toggle"
          aria-pressed={trackTreeCollapsed}
          title={trackTreeCollapsed ? '展开泳道' : '收起泳道'}
          onClick={onToggleTrackTree}
        >
          {trackTreeCollapsed
            ? <PanelLeftOpen className="h-3.5 w-3.5" />
            : <PanelLeftClose className="h-3.5 w-3.5" />}
          {trackTreeCollapsed ? '展开泳道' : '收起泳道'}
        </Button>
        <div className="inline-flex items-center rounded-md border border-border-subtle bg-surface p-0.5 shadow-2xs">
          <Button variant="ghost" size="icon" className="h-5.5 w-5.5 rounded-sm" title="放大 (W)" data-testid="f1-zoom-in" onClick={onZoomIn}>
            <ZoomIn className="h-3.5 w-3.5" />
          </Button>
          <Button variant="ghost" size="icon" className="h-5.5 w-5.5 rounded-sm" title="缩小 (S)" data-testid="f1-zoom-out" onClick={onZoomOut}>
            <ZoomOut className="h-3.5 w-3.5" />
          </Button>
          <Button variant="ghost" size="icon" className="h-5.5 w-5.5 rounded-sm" title="适应全览 (0)" data-testid="f1-zoom-fit" onClick={onZoomFit}>
            <Maximize2 className="h-3 w-3" />
          </Button>
          <span className="mx-0.5 h-3.5 w-px bg-border-subtle" />
          <Button variant="ghost" size="icon" className="h-5.5 w-5.5 rounded-sm" title="向左平移 (A)" data-testid="f6-pan-left" onClick={onPanLeft}>
            <ChevronLeft className="h-3.5 w-3.5" />
          </Button>
          <Button variant="ghost" size="icon" className="h-5.5 w-5.5 rounded-sm" title="向右平移 (D)" data-testid="f6-pan-right" onClick={onPanRight}>
            <ChevronRight className="h-3.5 w-3.5" />
          </Button>
          <span data-testid="f5-zoom-level" className="px-1.5 font-mono text-[11px] font-medium text-foreground">
            {zoomPercent}%
          </span>
        </div>
        <Button
          variant={showFlows ? 'secondary' : 'ghost'}
          size="sm"
          className="h-6.5 px-2"
          data-testid="f1-toggle-flows"
          aria-pressed={showFlows}
          onClick={onToggleFlows}
        >
          <GitFork className="h-3 w-3" />数据流向
        </Button>
        {(hiddenEmptyLaneCount > 0 || !hideEmptyLanes) && (
          <Button
            variant={!hideEmptyLanes ? 'secondary' : 'ghost'}
            size="sm"
            className="h-6.5 px-2"
            data-testid="f5-toggle-empty-lanes"
            aria-pressed={!hideEmptyLanes}
            onClick={onToggleEmptyLanes}
          >
            {hideEmptyLanes ? `显示空泳道 (${hiddenEmptyLaneCount})` : '隐藏空泳道'}
          </Button>
        )}
        <span className="ml-1 text-[11px] font-medium text-muted">
          {spanCount} Span · {flowSummary}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        {windowSummary && (
          <span className="inline-flex items-center gap-1 rounded-md border border-border-subtle bg-surface px-2 py-0.5 font-mono text-[10px] text-muted">
            <Clock className="h-3 w-3 text-accent" />
            {windowSummary}
          </span>
        )}
        <div className="hidden items-center gap-2.5 text-[10px] text-muted xl:inline-flex">
          <span className="inline-flex items-center gap-1"><i className="h-2 w-2 rounded-full bg-success" />通过</span>
          <span className="inline-flex items-center gap-1"><i className="h-2 w-2 rounded-full bg-danger" />失败/超时</span>
          <span className="inline-flex items-center gap-1"><i className="h-2 w-2 rounded-full bg-warning" />阻断</span>
          <span className="inline-flex items-center gap-1"><i className="h-2 w-2 rounded-full bg-accent" />执行中</span>
        </div>
      </div>
    </div>
  );
}

export interface MinimapBarProps {
  fullStartMs: number;
  fullEndMs: number;
  viewStartMs: number;
  viewEndMs: number;
  timedSpans?: TraceSpan[];
  onCenterAtMs: (ms: number) => void;
}

interface MiniFlameBar {
  key: string;
  xPct: number;
  wPct: number;
  track: number;
  colorClass: string;
}

function minimapTrackIndex(span: TraceSpan): number {
  const lane = (span.lane_id ?? '').toLowerCase();
  if (lane.includes('exec') || span.stage_id === 'execute' || span.stage_id === 'plan') return 0;
  if (lane.includes('review')) return 1;
  return 2;
}

function minimapColor(span: TraceSpan): string {
  const bucket = classifyCanonicalSpanStatus(span);
  if (bucket === 'failed') return 'fill-danger/85';
  if (bucket === 'blocked') return 'fill-warning/85';
  if (bucket === 'running') return 'fill-accent';
  if (bucket === 'ok') return 'fill-success/80';
  return 'fill-muted/55';
}

function buildMiniFlameBars(
  spans: TraceSpan[],
  fullStartMs: number,
  fullSpan: number,
): MiniFlameBar[] {
  const out: MiniFlameBar[] = [];
  let sample = spans;
  if (spans.length > 240) {
    const stride = Math.ceil(spans.length / 240);
    sample = spans.filter((span, idx) => {
      const s = (span.status ?? '').toLowerCase();
      const anomaly = s === 'failed' || s === 'error' || s === 'timed_out' || s === 'blocked' || s === 'running' || s === 'in_progress';
      return anomaly || idx % stride === 0;
    });
  }
  sample.forEach((span, index) => {
    if (typeof span.ts_ms !== 'number' || !Number.isFinite(span.ts_ms)) return;
    const rawLeft = ((span.ts_ms - fullStartMs) / fullSpan) * 100;
    const rawWidth = (validDuration(span) / fullSpan) * 100;
    const xPct = Math.max(0, Math.min(99.4, rawLeft));
    const wPct = Math.max(0.45, Math.min(100 - xPct, rawWidth));
    out.push({
      key: span.span_id ?? `m-${index}`,
      xPct,
      wPct,
      track: minimapTrackIndex(span),
      colorClass: minimapColor(span),
    });
  });
  return out;
}

export function MinimapBar({
  fullStartMs, fullEndMs, viewStartMs, viewEndMs, timedSpans = [], onCenterAtMs,
}: MinimapBarProps) {
  const fullSpan = Math.max(1, fullEndMs - fullStartMs);
  const rawLeft = Math.max(0, Math.min(100, ((viewStartMs - fullStartMs) / fullSpan) * 100));
  const right = Math.max(0, Math.min(100, ((viewEndMs - fullStartMs) / fullSpan) * 100));
  const width = Math.max(2, Math.min(100, right - rawLeft));
  const left = Math.max(0, Math.min(100 - width, rawLeft));
  const rightMask = Math.max(0, 100 - (left + width));
  const draggingRef = useRef(false);
  const [dragging, setDragging] = useState(false);

  const flameBars = useMemo(
    () => buildMiniFlameBars(timedSpans, fullStartMs, fullSpan),
    [timedSpans, fullStartMs, fullSpan],
  );

  const seek = (clientX: number, node: HTMLDivElement) => {
    const rect = node.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
    onCenterAtMs(fullStartMs + ratio * fullSpan);
  };

  const onPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    event.currentTarget.setPointerCapture(event.pointerId);
    draggingRef.current = true;
    setDragging(true);
    seek(event.clientX, event.currentTarget);
  };

  const onPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!draggingRef.current) return;
    seek(event.clientX, event.currentTarget);
  };

  const onPointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    draggingRef.current = false;
    setDragging(false);
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const cursor = dragging ? 'cursor-grabbing' : 'cursor-grab';

  return (
    <div
      className={`relative h-7 select-none overflow-hidden border-b border-border-subtle bg-surface-muted/60 ${cursor}`}
      title="点击定位时间窗口"
      data-testid="f6-minimap"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerUp}
    >
      <svg
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 h-full w-full"
        viewBox="0 0 1000 28"
        preserveAspectRatio="none"
      >
        {[200, 400, 600, 800].map((gx) => (
          <line key={gx} x1={gx} y1="0" x2={gx} y2="28" className="stroke-border-subtle/60" strokeWidth="0.8" strokeDasharray="2 2" />
        ))}
        <line x1="0" y1="9.5" x2="1000" y2="9.5" className="stroke-border-subtle/50" strokeWidth="0.6" />
        <line x1="0" y1="18.5" x2="1000" y2="18.5" className="stroke-border-subtle/50" strokeWidth="0.6" />
        {flameBars.map((bar) => (
          <rect
            key={bar.key}
            x={bar.xPct * 10}
            y={2.5 + bar.track * 8.5}
            width={Math.max(4, bar.wPct * 10)}
            height={5.5}
            rx={1.5}
            className={bar.colorClass}
          />
        ))}
      </svg>

      {left > 0.2 && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute inset-y-0 left-0 bg-foreground/12"
          style={{ width: `${left}%` }}
        />
      )}
      {rightMask > 0.2 && (
        <span
          aria-hidden="true"
          className="pointer-events-none absolute inset-y-0 right-0 bg-foreground/12"
          style={{ width: `${rightMask}%` }}
        />
      )}

      <div
        data-testid="f6-minimap-viewport"
        className={`absolute top-0 h-full rounded-xs border-x-2 border-y border-accent/75 bg-accent/10 transition-shadow ${cursor}`}
        style={{ left: `${left}%`, width: `${width}%` }}
      />
    </div>
  );
}

export interface TrackTreeProps {
  rows: LayoutRow[];
  rulerHeight: number;
  collapsedStages: Set<string>;
  onToggleStage: (stageKey: string) => void;
  collapsed?: boolean;
  onExpand?: () => void;
}

export function StageHeader({
  row,
  collapsed,
  onToggle,
}: {
  row: LayoutRow;
  collapsed: boolean;
  onToggle: (stageKey: string) => void;
}) {
  return (
    <div
      className="flex items-center gap-1 border-b border-border-subtle bg-surface-muted/85 px-1.5 text-[11px] font-semibold text-foreground"
      style={{ height: row.height }}
    >
      <button
        type="button"
        data-testid="f1-stage-toggle"
        data-stage-key={row.stageKey}
        aria-expanded={!collapsed}
        title={collapsed ? '展开阶段' : '折叠阶段'}
        className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded text-muted hover:bg-border-subtle hover:text-foreground"
        onClick={() => onToggle(row.stageKey)}
      >
        {collapsed ? <ChevronRight className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
      </button>
      <span className="min-w-0 flex-1 truncate" title={row.stageLabel}>{row.stageLabel}</span>
      <span className="rounded-full bg-surface px-1.5 py-0 font-mono text-[10px] font-medium text-muted">
        {row.spanCount}
      </span>
    </div>
  );
}

function CollapsedTrackRail({
  rulerHeight,
  onExpand,
}: {
  rulerHeight: number;
  onExpand?: () => void;
}) {
  return (
    <div
      className="w-7 shrink-0 overflow-hidden border-r border-border-subtle bg-surface-muted"
      data-testid="f1-track-tree"
      data-collapsed="true"
    >
      <button
        type="button"
        title="展开左侧泳道栏"
        aria-label="展开左侧泳道栏"
        className="flex w-full items-center justify-center border-b border-border-subtle text-muted hover:bg-border-subtle hover:text-foreground"
        style={{ height: rulerHeight }}
        onClick={onExpand}
      >
        <PanelLeftOpen className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}

export function TrackTree({
  rows, rulerHeight, collapsedStages, onToggleStage, collapsed = false, onExpand,
}: TrackTreeProps) {
  if (collapsed) {
    return <CollapsedTrackRail rulerHeight={rulerHeight} onExpand={onExpand} />;
  }
  return (
    <div
      className="w-[138px] shrink-0 overflow-hidden border-r border-border-subtle bg-surface"
      data-testid="f1-track-tree"
      data-collapsed="false"
    >
      <div
        className="flex flex-col justify-center border-b border-border-subtle bg-surface-muted/80 px-2"
        style={{ height: rulerHeight }}
      >
        <span className="truncate text-[10px] font-semibold text-foreground">阶段 / 职责泳道</span>
        <span className="truncate text-[9px] text-muted">绝对时刻 · 相对时间轴</span>
      </div>
      {rows.map((row) => row.kind === 'stage' ? (
        <StageHeader
          key={row.key}
          row={row}
          collapsed={collapsedStages.has(row.stageKey)}
          onToggle={onToggleStage}
        />
      ) : (
        <div
          key={row.key}
          className="flex items-center gap-1 border-b border-border-subtle/70 pl-3.5 pr-1.5 text-[11px] hover:bg-surface-muted/40"
          style={{ height: row.height }}
          title={row.laneLabel}
        >
          <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent/55" />
          <span className="min-w-0 flex-1 truncate font-medium text-foreground/85">{row.laneLabel}</span>
          <span className="font-mono text-[10px] text-muted">{row.spanCount}</span>
        </div>
      ))}
    </div>
  );
}
