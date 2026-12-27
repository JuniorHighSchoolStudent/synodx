import type { TraceSpan } from '../../lib/traceApi';
import { badgeLabel, badgeTone, cleanDisplayTitle, formatDuration } from './format';
import { Badge } from '../ui/badge';

export interface UntimedStripProps {
  spans: TraceSpan[];
  selectedSpanId?: string | null;
  onSelectSpan: (span: TraceSpan) => void;
}

export function UntimedStrip({ spans, selectedSpanId, onSelectSpan }: UntimedStripProps) {
  if (spans.length === 0) return null;
  return (
    <div
      className="border-t border-warning/30 bg-warning/5 px-3 py-1.5"
      data-testid="f1-untimed-strip"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="mr-1 text-[10px] font-medium text-warning">
          无时间戳节点（{spans.length}）· 不参与时间轴连线
        </span>
        {spans.map((span, index) => {
          const title = span.semantic_title || '未命名 Span';
          return (
            <button
              key={span.span_id ?? `untimed-${index}`}
              type="button"
              className={`max-w-[240px] truncate rounded border px-1.5 py-0.5 text-left text-[10px] hover:underline ${
                selectedSpanId && span.span_id === selectedSpanId
                  ? 'border-warning/60 bg-warning/10'
                  : 'border-border-subtle bg-surface'
              }`}
              title={title}
              onClick={() => onSelectSpan(span)}
            >
              {cleanDisplayTitle(title) || title}
            </button>
          );
        })}
      </div>
    </div>
  );
}

export interface SpanHitlistProps {
  spans: TraceSpan[];
  selectedSpanId?: string | null;
  onSelectSpan: (span: TraceSpan) => void;
}

export function SpanHitlist({ spans, selectedSpanId, onSelectSpan }: SpanHitlistProps) {
  return (
    <div className="border-t border-border-subtle px-3 py-1.5" data-testid="f1-span-hitlist">
      <div className="mb-1 text-[10px] text-muted">可交互 Span 列表（键盘 / 无障碍）</div>
      <div className="flex max-h-20 flex-wrap gap-1 overflow-y-auto">
        {spans.length === 0 ? (
          <span className="text-[11px] text-muted">暂无定时 Span</span>
        ) : spans.map((span, index) => {
          const title = span.semantic_title || '未命名 Span';
          const selected = Boolean(selectedSpanId && span.span_id === selectedSpanId);
          return (
            <button
              key={span.span_id ?? `timed-${index}`}
              type="button"
              data-testid="f1-span-hit"
              data-span-id={span.span_id ?? ''}
              aria-pressed={selected}
              title={title}
              className={`inline-flex max-w-[240px] items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] hover:bg-surface-muted ${
                selected ? 'border-accent/40 bg-accent/10' : 'border-border-subtle'
              }`}
              onClick={() => onSelectSpan(span)}
            >
              <Badge variant={badgeTone(span.status_badge)} className="px-1.5 py-0 text-[10px]">
                {badgeLabel(span.status_badge, span.status)}
              </Badge>
              <span className="truncate">{cleanDisplayTitle(title) || title}</span>
              <span className="shrink-0 text-[10px] text-muted">{formatDuration(span.duration_ms)}</span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
