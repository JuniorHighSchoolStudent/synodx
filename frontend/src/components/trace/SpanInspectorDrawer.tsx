import * as React from 'react';
import type { TraceSpan, TraceTimelineResponse } from '../../lib/traceApi';
import { UNKNOWN } from '../../lib/utils';
import { Badge } from '../ui/badge';
import {
  badgeLabel, badgeTone, cleanDisplayTitle, formatDuration, formatTimestamp,
} from './format';
import {
  InspectorFlowsSection, InspectorMetadataSection, InspectorSchedulingSection,
  InspectorTaskSummarySection, InspectorTokenCostSection, resolveStageLaneLabel,
} from './SpanInspectorDetails';

function formatSpanEnd(span: TraceSpan): string {
  const ts = span.ts_ms;
  const duration = span.duration_ms;
  if (typeof ts !== 'number' || !Number.isFinite(ts)) return UNKNOWN;
  if (typeof duration !== 'number' || !Number.isFinite(duration) || duration < 0) return UNKNOWN;
  return formatTimestamp(ts + duration);
}

interface InspectorHeaderProps {
  span: TraceSpan;
  timeline: TraceTimelineResponse;
  isRedacted: boolean;
  onClose: () => void;
  onOpenTask?: (taskKey: string, runVersion: string) => void;
}

function InspectorHeader({
  span, timeline, isRedacted, onClose, onOpenTask,
}: InspectorHeaderProps) {
  const context = span.task_context;
  const taskKey = !isRedacted ? context?.task_key ?? null : null;
  const runVersion = !isRedacted ? context?.run_version ?? null : null;
  return (
    <div className="mb-2.5 flex items-start justify-between gap-3">
      <div className="min-w-0 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={badgeTone(span.status_badge)} className="px-1.5 py-0 text-[10px]">
            {badgeLabel(span.status_badge, span.status)}
          </Badge>
          <h3 className="truncate text-xs font-semibold">
            {cleanDisplayTitle(span.semantic_title) || '未命名 Span'}
          </h3>
        </div>
        {span.subtitle && <p className="truncate text-[10px] text-muted">{span.subtitle}</p>}
        <dl className="flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] text-muted">
          <div>
            <dt className="inline">阶段 / 泳道：</dt>
            <dd className="inline text-foreground">{resolveStageLaneLabel(timeline, span)}</dd>
          </div>
          <div>
            <dt className="inline">开始：</dt>
            <dd className="inline text-foreground">{formatTimestamp(span.ts_ms)}</dd>
          </div>
          <div>
            <dt className="inline">结束：</dt>
            <dd className="inline text-foreground">{formatSpanEnd(span)}</dd>
          </div>
          <div>
            <dt className="inline">耗时：</dt>
            <dd className="inline text-foreground">{formatDuration(span.duration_ms)}</dd>
          </div>
        </dl>
      </div>
      <div className="flex shrink-0 items-center gap-1">
        {taskKey && runVersion && onOpenTask && (
          <button
            type="button"
            data-testid="f6-inspector-open-task"
            className="inline-flex h-6 items-center rounded border border-accent/40 bg-accent/10 px-2 text-[10px] font-medium text-accent hover:bg-accent/20"
            onClick={() => onOpenTask(taskKey, runVersion)}
          >
            查看所属任务闭环
          </button>
        )}
        <button
          type="button"
          aria-label="关闭详情"
          data-testid="f1-inspector-close"
          className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted hover:bg-surface-muted hover:text-foreground"
          onClick={onClose}
        >
          ×
        </button>
      </div>
    </div>
  );
}

export interface SpanInspectorDrawerProps {
  span: TraceSpan;
  timeline: TraceTimelineResponse;
  redacted?: boolean;
  hasMore?: boolean;
  onClose: () => void;
  onJumpToSpan: (span: TraceSpan) => void;
  onOpenTask?: (taskKey: string, runVersion: string) => void;
}

export function SpanInspectorDrawer({
  span, timeline, redacted, hasMore, onClose, onJumpToSpan, onOpenTask,
}: SpanInspectorDrawerProps) {
  const isRedacted = redacted === true;
  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [onClose]);

  return (
    <section
      data-testid="f1-span-inspector"
      className="rounded-xl border border-accent/30 bg-surface p-3.5 shadow-[var(--synodx-shadow)]"
    >
      <InspectorHeader
        span={span}
        timeline={timeline}
        isRedacted={isRedacted}
        onClose={onClose}
        onOpenTask={onOpenTask}
      />
      <div className="grid grid-cols-1 gap-2.5 lg:grid-cols-2 [&>section]:rounded-lg [&>section]:border [&>section]:border-border-subtle [&>section]:bg-surface-muted/35 [&>section]:p-2.5">
        <InspectorTaskSummarySection span={span} redacted={isRedacted} />
        <InspectorFlowsSection span={span} timeline={timeline} hasMore={hasMore} onJumpToSpan={onJumpToSpan} />
        <InspectorSchedulingSection span={span} redacted={isRedacted} />
        <InspectorTokenCostSection span={span} />
        <InspectorMetadataSection span={span} redacted={isRedacted} />
      </div>
    </section>
  );
}
