import { useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import {
  ChevronDown, ChevronLeft, ChevronRight, GitFork, Maximize2, PanelLeftClose, PanelLeftOpen,
  ZoomIn, ZoomOut,
} from 'lucide-react';
import { Button } from '../ui/button';
import type { LayoutRow } from './perfettoLayout';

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
}

export function PerfettoToolbar({
  spanCount, flowSummary, showFlows, onToggleFlows, onZoomIn, onZoomOut, onZoomFit,
  onPanLeft, onPanRight, zoomPercent, trackTreeCollapsed, onToggleTrackTree,
  hideEmptyLanes, hiddenEmptyLaneCount, onToggleEmptyLanes,
}: PerfettoToolbarProps) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-subtle bg-surface-muted px-3 py-1.5">
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          variant={trackTreeCollapsed ? 'secondary' : 'outline'}
          size="sm"
          className="h-6"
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
        <Button variant="outline" size="icon" className="h-6 w-6" title="放大" data-testid="f1-zoom-in" onClick={onZoomIn}>
          <ZoomIn className="h-3.5 w-3.5" />
        </Button>
        <Button variant="outline" size="icon" className="h-6 w-6" title="缩小" data-testid="f1-zoom-out" onClick={onZoomOut}>
          <ZoomOut className="h-3.5 w-3.5" />
        </Button>
        <Button variant="outline" size="icon" className="h-6 w-6" title="适应全览" data-testid="f1-zoom-fit" onClick={onZoomFit}>
          <Maximize2 className="h-3.5 w-3.5" />
        </Button>
        <Button variant="outline" size="icon" className="h-6 w-6" title="向左平移" data-testid="f6-pan-left" onClick={onPanLeft}>
          <ChevronLeft className="h-3.5 w-3.5" />
        </Button>
        <Button variant="outline" size="icon" className="h-6 w-6" title="向右平移" data-testid="f6-pan-right" onClick={onPanRight}>
          <ChevronRight className="h-3.5 w-3.5" />
        </Button>
        <span data-testid="f5-zoom-level" className="px-1 font-mono text-[11px] text-muted">{zoomPercent}%</span>
        <Button
          variant={showFlows ? 'secondary' : 'ghost'}
          size="sm"
          className="h-6"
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
            className="h-6"
            data-testid="f5-toggle-empty-lanes"
            aria-pressed={!hideEmptyLanes}
            onClick={onToggleEmptyLanes}
          >
            {hideEmptyLanes ? `显示空泳道 (${hiddenEmptyLaneCount})` : '隐藏空泳道'}
          </Button>
        )}
        <span className="ml-1 text-[11px] text-muted">{spanCount} Span · {flowSummary}</span>
      </div>
      <span className="text-[10px] text-muted">拖拽框选放大 / 放大后拖拽平移 · 滚轮缩放 · Shift+滚轮平移 · 双击聚焦</span>
    </div>
  );
}

export interface MinimapBarProps {
  fullStartMs: number;
  fullEndMs: number;
  viewStartMs: number;
  viewEndMs: number;
  onCenterAtMs: (ms: number) => void;
}

export function MinimapBar({
  fullStartMs, fullEndMs, viewStartMs, viewEndMs, onCenterAtMs,
}: MinimapBarProps) {
  const fullSpan = Math.max(1, fullEndMs - fullStartMs);
  const left = Math.max(0, Math.min(100, ((viewStartMs - fullStartMs) / fullSpan) * 100));
  const right = Math.max(0, Math.min(100, ((viewEndMs - fullStartMs) / fullSpan) * 100));
  const width = Math.max(2, right - left);
  const draggingRef = useRef(false);
  const [dragging, setDragging] = useState(false);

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
      className={`relative h-3 select-none border-t border-border-subtle bg-surface-muted ${cursor}`}
      title="点击定位时间窗口"
      data-testid="f6-minimap"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerUp}
    >
      <div
        data-testid="f6-minimap-viewport"
        className={`absolute top-0 h-full rounded-sm border border-accent/40 bg-accent/20 ${cursor}`}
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
      className="flex items-center gap-1 border-b border-border-subtle bg-surface-muted px-1.5 text-[11px] font-medium"
      style={{ height: row.height }}
    >
      <button
        type="button"
        data-testid="f1-stage-toggle"
        data-stage-key={row.stageKey}
        aria-expanded={!collapsed}
        title={collapsed ? '展开阶段' : '折叠阶段'}
        className="inline-flex h-5 w-5 items-center justify-center rounded hover:bg-border-subtle"
        onClick={() => onToggle(row.stageKey)}
      >
        {collapsed ? <ChevronRight className="h-3 w-3" /> : <ChevronDown className="h-3 w-3" />}
      </button>
      <span className="min-w-0 flex-1 truncate" title={row.stageLabel}>{row.stageLabel}</span>
      <span className="text-[10px] text-muted">{row.spanCount}</span>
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
      className="w-[132px] shrink-0 overflow-hidden border-r border-border-subtle"
      data-testid="f1-track-tree"
      data-collapsed="false"
    >
      <div
        className="flex items-center truncate border-b border-border-subtle bg-surface-muted px-1.5 text-[10px] text-muted"
        style={{ height: rulerHeight }}
      >
        阶段 / 泳道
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
          className="flex items-center gap-1.5 border-b border-border-subtle/60 pl-4 pr-1.5 text-[11px]"
          style={{ height: row.height }}
          title={row.laneLabel}
        >
          <span className="min-w-0 flex-1 truncate text-muted">{row.laneLabel}</span>
          <span className="text-[10px] text-muted">{row.spanCount}</span>
        </div>
      ))}
    </div>
  );
}
