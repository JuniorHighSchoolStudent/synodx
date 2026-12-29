import type { TraceSpan } from '../../lib/traceApi';
import {
  badgeLabel, badgeTone, cleanDisplayTitle, formatDuration, formatWallClockShort,
} from './format';
import { validDuration } from './perfettoLayout';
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
      className="border-t border-warning/25 bg-warning/6 px-3 py-2"
      data-testid="f1-untimed-strip"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="mr-1 text-[10px] font-semibold text-warning">
          无时间戳节点（{spans.length}）· 独立呈现不伪造时间连线
        </span>
        {spans.map((span, index) => {
          const title = span.semantic_title || '未命名 Span';
          const selected = Boolean(selectedSpanId && span.span_id === selectedSpanId);
          return (
            <button
              key={span.span_id ?? `untimed-${index}`}
              type="button"
              className={`max-w-[240px] truncate rounded-md border px-2 py-0.5 text-left text-[10px] font-medium transition-colors ${
                selected
                  ? 'border-warning/60 bg-warning/15 text-foreground'
                  : 'border-border-subtle bg-surface text-muted hover:border-border-strong hover:text-foreground'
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
  fullStartMs?: number;
  fullEndMs?: number;
  selectedSpanId?: string | null;
  onSelectSpan: (span: TraceSpan) => void;
}

function durationBarColor(tone: 'success' | 'warning' | 'danger' | 'default'): string {
  if (tone === 'success') return 'bg-success/65';
  if (tone === 'danger') return 'bg-danger/70';
  if (tone === 'warning') return 'bg-warning/70';
  return 'bg-accent/60';
}

export function SpanHitlist({
  spans, selectedSpanId, onSelectSpan,
}: SpanHitlistProps) {
  const maxDuration = spans.reduce((max, s) => Math.max(max, validDuration(s)), 1);

  return (
    <div className="border-t border-border-subtle bg-surface-muted/25 px-3 py-2" data-testid="f1-span-hitlist">
      <div className="mb-1.5 flex items-center justify-between gap-2">
        <span className="text-[10.5px] font-semibold text-muted">
          瀑布流切片明细（共 {spans.length} 项 · 点击检视归因与因果流向）
        </span>
        <span className="hidden text-[10px] text-muted sm:inline">键盘可达 · 按耗时比例对照</span>
      </div>
      {spans.length === 0 ? (
        <div className="py-2 text-center text-[11px] text-muted">暂无定时 Span</div>
      ) : (
        <div className="grid max-h-36 grid-cols-1 gap-1 overflow-y-auto pr-0.5 md:grid-cols-2">
          {spans.map((span, index) => {
            const title = span.semantic_title || '未命名 Span';
            const selected = Boolean(selectedSpanId && span.span_id === selectedSpanId);
            const tone = badgeTone(span.status_badge);
            const durMs = validDuration(span);
            const ratioPct = Math.max(6, Math.min(100, (durMs / maxDuration) * 100));
            const clock = formatWallClockShort(span.ts_ms, false);
            return (
              <button
                key={span.span_id ?? `timed-${index}`}
                type="button"
                data-testid="f1-span-hit"
                data-span-id={span.span_id ?? ''}
                aria-pressed={selected}
                title={title}
                onClick={() => onSelectSpan(span)}
                className={`group flex items-center gap-2 rounded-md border px-2 py-1 text-left text-[11px] transition-colors ${
                  selected
                    ? 'border-accent/50 bg-accent/10 shadow-2xs'
                    : 'border-border-subtle/80 bg-surface hover:border-border-strong hover:bg-surface-muted/60'
                }`}
              >
                <Badge variant={tone} className="px-1.5 py-0 text-[10px]">
                  {badgeLabel(span.status_badge, span.status)}
                </Badge>
                <span className="min-w-0 flex-1 truncate font-medium text-foreground">
                  {cleanDisplayTitle(title) || title}
                </span>
                {clock && (
                  <span className="hidden shrink-0 font-mono text-[10px] text-muted xl:inline">
                    {clock}
                  </span>
                )}
                <span className="hidden h-1.5 w-14 shrink-0 overflow-hidden rounded-full bg-surface-muted sm:inline-flex">
                  <span
                    className={`h-full rounded-full ${durationBarColor(tone)}`}
                    style={{ width: `${ratioPct}%` }}
                  />
                </span>
                <span className="w-12 shrink-0 text-right font-mono text-[10px] text-muted">
                  {formatDuration(span.duration_ms)}
                </span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
