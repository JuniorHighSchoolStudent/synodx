import { AlertTriangle, ArrowUpRight, Download, Loader2, RefreshCw } from 'lucide-react';
import type { TraceTimelineResponse } from '../lib/traceApi';
import { buildLegacyUrl } from '../lib/routes';
import { UNKNOWN } from '../lib/utils';
import { Button } from '../components/ui/button';

export interface ExportStatus {
  kind: 'ok' | 'error';
  text: string;
}

export interface FlowToolbarProps {
  activeTab: 'trace' | 'plan';
  onTabChange: (tab: 'trace' | 'plan') => void;
  activeProjectId?: string;
  timeline: TraceTimelineResponse | null;
  timelineLoading: boolean;
  driftNotice: string | null;
  exporting: boolean;
  exportStatus: ExportStatus | null;
  onRefresh: () => void;
  onLoadMore: () => void;
  onExport: () => void;
}

export function FlowToolbar({
  activeTab, onTabChange, activeProjectId, timeline, timelineLoading,
  driftNotice, exporting, exportStatus, onRefresh, onLoadMore, onExport,
}: FlowToolbarProps) {
  const pagination = timeline?.pagination;
  const canLoadMore = Boolean(
    activeTab === 'trace' && pagination?.has_more && pagination?.next_cursor,
  );
  const total = typeof pagination?.total === 'number' ? String(pagination.total) : UNKNOWN;
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="inline-flex rounded-md border border-border-subtle bg-surface-muted p-0.5">
          <button
            type="button"
            data-testid="f1-tab-trace"
            aria-pressed={activeTab === 'trace'}
            className={`rounded px-3 py-1 text-xs font-medium ${
              activeTab === 'trace' ? 'bg-surface text-foreground shadow-sm' : 'text-muted'
            }`}
            onClick={() => onTabChange('trace')}
          >
            统一时间线 (Chrome Tracing)
          </button>
          <button
            type="button"
            data-testid="f1-tab-plan"
            aria-pressed={activeTab === 'plan'}
            className={`rounded px-3 py-1 text-xs font-medium ${
              activeTab === 'plan' ? 'bg-surface text-foreground shadow-sm' : 'text-muted'
            }`}
            onClick={() => onTabChange('plan')}
          >
            计划交叉评审
          </button>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Button variant="outline" size="sm" data-testid="f1-refresh" onClick={onRefresh}>
            <RefreshCw className={`h-3.5 w-3.5 ${timelineLoading ? 'animate-spin' : ''}`} />刷新
          </Button>
          {canLoadMore && (
            <Button variant="secondary" size="sm" data-testid="f1-load-more" disabled={timelineLoading} onClick={onLoadMore}>
              {timelineLoading && <Loader2 className="h-3 w-3 animate-spin" />}
              加载更多轨迹（已加载 {timeline?.spans?.length ?? 0} / 总计 {total}）
            </Button>
          )}
          <Button variant="default" size="sm" data-testid="f1-export-json" disabled={exporting} onClick={onExport}>
            <Download className="h-3.5 w-3.5" />导出 Chrome Trace JSON
          </Button>
          <a
            href={buildLegacyUrl(activeProjectId, 'view-swimlane')}
            className="inline-flex h-7 items-center gap-1 whitespace-nowrap px-1 text-[11px] font-medium underline-offset-4 hover:underline"
          >
            /legacy <ArrowUpRight className="h-3 w-3" />
          </a>
        </div>
      </div>
      {(driftNotice || exportStatus) && (
        <div className="flex flex-wrap items-center gap-2">
          {driftNotice && activeTab === 'trace' && (
            <div
              data-testid="f1-drift-notice"
              className="flex items-center gap-1.5 rounded border border-warning/40 bg-warning/10 px-2.5 py-1 text-[11px] text-warning"
            >
              <AlertTriangle className="h-3.5 w-3.5" />{driftNotice}
              <button type="button" className="font-medium underline" onClick={onRefresh}>刷新</button>
            </div>
          )}
          {exportStatus && (
            <div
              data-testid="f1-export-status"
              className={`flex items-center gap-1.5 rounded border px-2.5 py-1 text-[11px] ${
                exportStatus.kind === 'error'
                  ? 'border-danger/30 bg-danger/10 text-danger'
                  : 'border-success/30 bg-success/10 text-success'
              }`}
            >
              <span>{exportStatus.text}</span>
              {exportStatus.kind === 'error' && (
                <button type="button" className="font-medium underline" onClick={onRefresh}>刷新后重试</button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
