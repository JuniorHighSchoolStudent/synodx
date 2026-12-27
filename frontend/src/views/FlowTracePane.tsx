import type { TraceSelection } from '../lib/routes';
import type { TraceSpan, TraceTimelineResponse, TraceTaskItem } from '../lib/traceApi';
import { PerfettoTimelineCanvas } from '../components/trace/PerfettoTimelineCanvas';
import { SpanInspectorDrawer } from '../components/trace/SpanInspectorDrawer';
import { TaskSelectorPanel } from '../components/trace/TaskSelectorPanel';
import type { FocusRequest } from './useFlowSelection';

export interface FlowTracePaneProps {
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
  onSelectTask: (task: TraceTaskItem) => void;
  onSelectProjectScope: () => void;
  onToggleStage: (stageKey: string) => void;
  onSelectSpan: (span: TraceSpan | null) => void;
  onJumpToSpan: (span: TraceSpan) => void;
  onConsumeFocusRequest: () => void;
}

export function FlowTracePane({
  projectId, selection, timeline, loading, error, redacted, refreshToken,
  collapsedStages, selectedSpan, focusRequest,
  onSelectTask, onSelectProjectScope, onToggleStage, onSelectSpan, onJumpToSpan,
  onConsumeFocusRequest,
}: FlowTracePaneProps) {
  const hasMore = Boolean(timeline?.pagination?.has_more && timeline?.pagination?.next_cursor);
  return (
    <div className="flex flex-col gap-4">
      <TaskSelectorPanel
        projectId={projectId}
        selection={selection}
        onSelectTask={onSelectTask}
        onSelectProjectScope={onSelectProjectScope}
        refreshToken={refreshToken}
      />
      {timeline === null && error ? (
        <div
          role="alert"
          className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-10 text-center text-xs text-danger"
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
          collapsedStages={collapsedStages}
          onToggleStage={onToggleStage}
          hasMore={hasMore}
        />
      ) : (
        <div className="rounded-lg border border-dashed border-border-subtle px-4 py-10 text-center text-xs text-muted">
          {loading ? '正在加载统一时间线…' : '当前筛选范围暂无执行轨迹'}
        </div>
      )}
      {selectedSpan && timeline && (
        <SpanInspectorDrawer
          span={selectedSpan}
          timeline={timeline}
          redacted={redacted}
          hasMore={hasMore}
          onClose={() => onSelectSpan(null)}
          onJumpToSpan={onJumpToSpan}
        />
      )}
    </div>
  );
}
