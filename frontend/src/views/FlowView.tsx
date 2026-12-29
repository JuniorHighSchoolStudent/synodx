import * as React from 'react';
import { AlertTriangle, Download, Loader2, RefreshCw } from 'lucide-react';
import type { DashboardSnapshot } from '../lib/api';
import type { TraceSelection } from '../lib/routes';
import type { TraceSpan, TraceTimelineResponse, TraceTaskItem } from '../lib/traceApi';
import { UNKNOWN } from '../lib/utils';
import { PlanReviewPanel } from '../components/plan/PlanReviewPanel';
import {
  PerfettoTimelineCanvas, type RangeFocusRequest,
} from '../components/trace/PerfettoTimelineCanvas';
import { SpanInspectorDrawer } from '../components/trace/SpanInspectorDrawer';
import { TaskSelectorPanel } from '../components/trace/TaskSelectorPanel';
import { Button } from '../components/ui/button';
import type { ExportStatus } from './FlowToolbar';
import { useFlowSelection, type FocusRequest } from './useFlowSelection';
import { useTraceExport } from './useTraceExport';
import { useTraceTimeline } from './useTraceTimeline';
import { ViewShell } from './ViewShell';

export interface FlowViewProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  isLoading: boolean;
  error?: string | null;
  refreshToken?: number;
  pendingFlowTarget?: { taskKey: string; runVersion: string } | null;
  onConsumeFlowTarget?: () => void;
}

function FlowTabs({
  activeTab,
  onTabChange,
}: {
  activeTab: 'trace' | 'plan';
  onTabChange: (tab: 'trace' | 'plan') => void;
}) {
  const baseClass = 'rounded-md border px-3 py-1 text-xs font-medium transition-colors';
  return (
    <div className="inline-flex rounded-lg border border-border-subtle bg-surface p-0.5">
      <button
        type="button"
        data-testid="f1-tab-trace"
        aria-pressed={activeTab === 'trace'}
        className={`${baseClass} ${
          activeTab === 'trace'
            ? 'border-accent/40 bg-accent/10 text-foreground'
            : 'border-transparent text-muted hover:bg-surface-muted hover:text-foreground'
        }`}
        onClick={() => onTabChange('trace')}
      >
        时间线画布
      </button>
      <button
        type="button"
        data-testid="f1-tab-plan"
        aria-pressed={activeTab === 'plan'}
        className={`${baseClass} ${
          activeTab === 'plan'
            ? 'border-accent/40 bg-accent/10 text-foreground'
            : 'border-transparent text-muted hover:bg-surface-muted hover:text-foreground'
        }`}
        onClick={() => onTabChange('plan')}
      >
        计划交叉评审
      </button>
    </div>
  );
}

interface FlowActionsProps {
  activeTab: 'trace' | 'plan';
  timeline: TraceTimelineResponse | null;
  timelineLoading: boolean;
  exporting: boolean;
  onRefresh: () => void;
  onLoadMore: () => void;
  onExport: () => void;
}

function FlowActions({
  activeTab, timeline, timelineLoading, exporting, onRefresh, onLoadMore, onExport,
}: FlowActionsProps) {
  const pagination = timeline?.pagination;
  const canLoadMore = Boolean(activeTab === 'trace' && pagination?.has_more && pagination?.next_cursor);
  const total = typeof pagination?.total === 'number' ? String(pagination.total) : UNKNOWN;
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <Button variant="outline" size="sm" data-testid="f1-refresh" onClick={onRefresh}>
        <RefreshCw className={`h-3.5 w-3.5 ${timelineLoading ? 'animate-spin' : ''}`} />刷新
      </Button>
      {canLoadMore && (
        <Button
          variant="secondary"
          size="sm"
          data-testid="f1-load-more"
          disabled={timelineLoading}
          onClick={onLoadMore}
        >
          {timelineLoading && <Loader2 className="h-3 w-3 animate-spin" />}
          加载更多轨迹（已加载 {timeline?.spans?.length ?? 0} / 总计 {total}）
        </Button>
      )}
      <Button
        variant="outline"
        size="sm"
        data-testid="f1-export-json"
        disabled={exporting}
        onClick={onExport}
      >
        <Download className="h-3.5 w-3.5" />导出 Chrome Trace JSON
      </Button>
    </div>
  );
}

function FlowNotices({
  activeTab,
  driftNotice,
  exportStatus,
  onRefresh,
}: {
  activeTab: 'trace' | 'plan';
  driftNotice: string | null;
  exportStatus: ExportStatus | null;
  onRefresh: () => void;
}) {
  if (!driftNotice && !exportStatus) return null;
  return (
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
  );
}

interface FlowViewToolbarProps extends FlowActionsProps {
  driftNotice: string | null;
  exportStatus: ExportStatus | null;
  onTabChange: (tab: 'trace' | 'plan') => void;
}

function FlowViewToolbar(props: FlowViewToolbarProps) {
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <FlowTabs activeTab={props.activeTab} onTabChange={props.onTabChange} />
        <FlowActions
          activeTab={props.activeTab}
          timeline={props.timeline}
          timelineLoading={props.timelineLoading}
          exporting={props.exporting}
          onRefresh={props.onRefresh}
          onLoadMore={props.onLoadMore}
          onExport={props.onExport}
        />
      </div>
      <FlowNotices
        activeTab={props.activeTab}
        driftNotice={props.driftNotice}
        exportStatus={props.exportStatus}
        onRefresh={props.onRefresh}
      />
    </div>
  );
}

interface FlowTraceContentProps {
  projectId?: string;
  selection: TraceSelection;
  timeline: TraceTimelineResponse | null;
  loading: boolean;
  error: string | null;
  redacted?: boolean;
  refreshToken?: number;
  collapsedStages: Set<string>;
  selectedSpan: TraceSpan | null;
  focusRequest: FocusRequest | null;
  rangeFocus: RangeFocusRequest | null;
  onConsumeRangeFocus: () => void;
  onFocusTimeRange: (startMs: number, endMs: number, leadSpan?: TraceSpan | null, resetFit?: boolean) => void;
  onSelectTask: (task: TraceTaskItem) => void;
  onSelectProjectScope: () => void;
  onToggleStage: (stageKey: string) => void;
  onSelectSpan: (span: TraceSpan | null) => void;
  onJumpToSpan: (span: TraceSpan) => void;
  onOpenTask: (taskKey: string, runVersion: string) => void;
  onConsumeFocusRequest: () => void;
}

function FlowTraceContent({
  projectId, selection, timeline, loading, error, redacted, refreshToken,
  collapsedStages, selectedSpan, focusRequest, rangeFocus, onConsumeRangeFocus, onFocusTimeRange,
  onSelectTask, onSelectProjectScope, onToggleStage, onSelectSpan, onJumpToSpan,
  onOpenTask, onConsumeFocusRequest,
}: FlowTraceContentProps) {
  const hasMore = Boolean(timeline?.pagination?.has_more && timeline?.pagination?.next_cursor);
  return (
    <div className="flex flex-col gap-3.5">
      <TaskSelectorPanel
        projectId={projectId}
        selection={selection}
        timeline={timeline}
        onSelectTask={onSelectTask}
        onSelectProjectScope={onSelectProjectScope}
        onFocusTimeRange={onFocusTimeRange}
        refreshToken={refreshToken}
      />
      {timeline === null && error ? (
        <div
          role="alert"
          className="rounded-xl border border-danger/30 bg-danger/10 px-4 py-10 text-center text-xs text-danger"
        >
          {error}
        </div>
      ) : timeline ? (
        <PerfettoTimelineCanvas
          timeline={timeline}
          selectedSpan={selectedSpan}
          onSelectSpan={onSelectSpan}
          focusRequest={focusRequest}
          onConsumeFocusRequest={onConsumeFocusRequest}
          rangeFocusRequest={rangeFocus}
          onConsumeRangeFocus={onConsumeRangeFocus}
          collapsedStages={collapsedStages}
          onToggleStage={onToggleStage}
          hasMore={hasMore}
          inspector={selectedSpan ? (
            <SpanInspectorDrawer
              span={selectedSpan}
              timeline={timeline}
              redacted={redacted}
              hasMore={hasMore}
              onClose={() => onSelectSpan(null)}
              onJumpToSpan={onJumpToSpan}
              onOpenTask={onOpenTask}
            />
          ) : null}
        />
      ) : (
        <div className="rounded-xl border border-dashed border-border-subtle bg-surface px-4 py-10 text-center text-xs text-muted">
          {loading ? '正在加载统一时间线…' : '当前筛选范围暂无执行轨迹'}
        </div>
      )}
    </div>
  );
}

function usePendingFlowTarget(
  pendingFlowTarget: FlowViewProps['pendingFlowTarget'],
  onConsumeFlowTarget: (() => void) | undefined,
  selectTask: (task: TraceTaskItem) => void,
  setTab: (tab: 'trace' | 'plan') => void,
): void {
  const selectTaskRef = React.useRef(selectTask);
  selectTaskRef.current = selectTask;
  React.useEffect(() => {
    if (!pendingFlowTarget) return;
    setTab('trace');
    selectTaskRef.current({
      task_key: pendingFlowTarget.taskKey,
      run_version: pendingFlowTarget.runVersion,
    });
    onConsumeFlowTarget?.();
  }, [pendingFlowTarget, onConsumeFlowTarget, setTab]);
}

function useSelectedSpan(
  timeline: TraceTimelineResponse | null,
  loading: boolean,
  selectedSpanId: string | null,
  setSelectedSpan: (span: TraceSpan | null) => void,
): TraceSpan | null {
  const selectedSpan = React.useMemo(() => {
    if (timeline === null || !selectedSpanId) return null;
    return (timeline.spans ?? []).find((item) => item.span_id === selectedSpanId) ?? null;
  }, [timeline, selectedSpanId]);
  React.useEffect(() => {
    if (timeline !== null && !loading && selectedSpanId && !selectedSpan) {
      setSelectedSpan(null);
    }
  }, [timeline, loading, selectedSpanId, selectedSpan, setSelectedSpan]);
  return selectedSpan;
}

export function FlowView({
  snapshot,
  activeProjectId,
  isLoading,
  error,
  refreshToken,
  pendingFlowTarget,
  onConsumeFlowTarget,
}: FlowViewProps) {
  const [tab, setTab] = React.useState<'trace' | 'plan'>('trace');
  const [planRefreshToken, setPlanRefreshToken] = React.useState(0);
  const [rangeFocus, setRangeFocus] = React.useState<RangeFocusRequest | null>(null);
  const rangeSeqRef = React.useRef(0);
  const flow = useFlowSelection(activeProjectId);
  const { timeline, loading, error: timelineError, driftNotice, loadMore, reload } = useTraceTimeline(
    activeProjectId, flow.selection, refreshToken,
  );
  const exporter = useTraceExport(activeProjectId, flow.selection, timeline);
  usePendingFlowTarget(pendingFlowTarget, onConsumeFlowTarget, flow.selectTask, setTab);
  const selectedSpan = useSelectedSpan(
    timeline, loading, flow.selectedSpanId, flow.setSelectedSpan,
  );

  const projectKey = activeProjectId ?? '';
  const clearRangeFocus = React.useCallback(() => setRangeFocus(null), []);

  React.useEffect(() => {
    setRangeFocus(null);
  }, [projectKey, flow.selection.taskKey, flow.selection.runVersion]);

  const handleFocusTimeRange = React.useCallback(
    (startMs: number, endMs: number, leadSpan?: TraceSpan | null, resetFit = false) => {
      rangeSeqRef.current += 1;
      setRangeFocus({
        projectKey,
        startMs,
        endMs,
        leadSpan,
        resetFit,
        seq: rangeSeqRef.current,
      });
    },
    [projectKey],
  );

  const activeRangeFocus = rangeFocus && rangeFocus.projectKey === projectKey
    ? rangeFocus
    : null;

  const handleRefresh = () => {
    reload();
    exporter.setExportStatus(null);
    setPlanRefreshToken((value) => value + 1);
  };

  return (
    <ViewShell
      title="流程与评审"
      description="统一 Chrome Tracing / Perfetto 语义时间线与计划交叉评审"
      activeProjectId={activeProjectId}
      snapshot={snapshot}
      isLoading={isLoading}
      error={error}
      wide
    >
      <FlowViewToolbar
        activeTab={tab}
        onTabChange={setTab}
        timeline={timeline}
        timelineLoading={loading}
        driftNotice={driftNotice ?? timelineError}
        exporting={exporter.exporting}
        exportStatus={exporter.exportStatus}
        onRefresh={handleRefresh}
        onLoadMore={loadMore}
        onExport={exporter.runExport}
      />
      {tab === 'plan' ? (
        <PlanReviewPanel projectId={activeProjectId} refreshToken={planRefreshToken} />
      ) : (
        <FlowTraceContent
          projectId={activeProjectId}
          selection={flow.selection}
          timeline={timeline}
          loading={loading}
          error={timelineError}
          redacted={snapshot?.redacted === true}
          refreshToken={refreshToken}
          collapsedStages={flow.collapsedStages}
          selectedSpan={selectedSpan}
          focusRequest={flow.focusRequest}
          rangeFocus={activeRangeFocus}
          onConsumeRangeFocus={clearRangeFocus}
          onFocusTimeRange={handleFocusTimeRange}
          onSelectTask={flow.selectTask}
          onSelectProjectScope={flow.selectProjectScope}
          onToggleStage={flow.toggleStage}
          onSelectSpan={flow.setSelectedSpan}
          onJumpToSpan={flow.jumpToSpan}
          onOpenTask={(taskKey, runVersion) => flow.selectTask({
            task_key: taskKey,
            run_version: runVersion,
          })}
          onConsumeFocusRequest={flow.clearFocusRequest}
        />
      )}
    </ViewShell>
  );
}
