import { isValidSpanTs, type TraceSpan } from '../../lib/traceApi';
import {
  cleanDisplayTitle, conciseCanvasBarLabel, formatWaveSubtitle,
} from './format';

export type SpanStatusBucket = 'running' | 'failed' | 'blocked' | 'ok' | 'cancelled' | 'unknown';

export interface TelemetryWaveGroup {
  waveId: string;
  title: string;
  rawSubtitle: string;
  startMs: number;
  endMs: number;
  wallDurationMs: number | null;
  spans: TraceSpan[];
  leadSpan: TraceSpan;
  status: 'running' | 'failed' | 'blocked' | 'succeeded' | 'cancelled' | 'unknown';
  statusLabel: string;
  statusTone: 'default' | 'success' | 'warning' | 'danger';
  roleSummary: string[];
  okCount: number;
  failCount: number;
  warnCount: number;
  otherCount: number;
}

const WAVE_SPLIT_GAP_MS = 30 * 60_000;
const UNGROUPED_CLUSTER_GAP_MS = 90_000;

export function spanRawWaveKey(span: TraceSpan): string | null {
  const ctx = span.task_context;
  if (ctx && (ctx.slice_id || ctx.wp_id)) {
    return `${ctx.slice_id ?? ''}::${ctx.wp_id ?? ''}`;
  }
  if (typeof span.subtitle === 'string' && span.subtitle.trim()) {
    return `sub::${span.subtitle.trim()}`;
  }
  return null;
}

function hasKnownDuration(span: TraceSpan): boolean {
  const dur = span.duration_ms;
  return typeof dur === 'number' && Number.isFinite(dur) && dur >= 0;
}

function safeDuration(span: TraceSpan): number {
  return hasKnownDuration(span) ? (span.duration_ms as number) : 0;
}

export function classifyCanonicalSpanStatus(span: TraceSpan): SpanStatusBucket {
  const raw = (span.status ?? span.status_badge?.code ?? '').trim().toLowerCase();
  if (raw === 'ok' || raw === 'succeeded' || raw === 'completed' || raw === 'passed') {
    return 'ok';
  }
  if (raw === 'running' || raw === 'in_progress') {
    return 'running';
  }
  if (raw === 'blocked' || raw === 'paused' || raw === 'queued' || raw === 'awaiting_approval') {
    return 'blocked';
  }
  if (raw === 'failed' || raw === 'error' || raw === 'timed_out') {
    return 'failed';
  }
  if (raw === 'cancelled' || raw === 'canceled') {
    return 'cancelled';
  }
  if (raw === 'unknown' || raw === 'not_started') {
    return 'unknown';
  }
  const tone = (span.status_badge?.tone ?? '').trim().toLowerCase();
  if (tone === 'success') return 'ok';
  if (tone === 'danger') return 'failed';
  if (tone === 'warning') return 'blocked';
  return 'unknown';
}

function resolveWaveTitle(spans: TraceSpan[], rawKey: string): string {
  for (const span of spans) {
    const ctx = span.task_context;
    const rich = cleanDisplayTitle(ctx?.wp_title || ctx?.slice_title || ctx?.task_title);
    if (rich) return rich;
  }
  for (const span of spans) {
    if (span.subtitle) {
      const formatted = formatWaveSubtitle(span.subtitle);
      if (formatted) return formatted;
    }
  }
  if (spans.length === 1) {
    return cleanDisplayTitle(spans[0].semantic_title) || conciseCanvasBarLabel(spans[0].semantic_title);
  }
  return rawKey.startsWith('cluster-')
    ? `并行派发波次（${spans.length} 片段）`
    : formatWaveSubtitle(rawKey);
}

function summarizeRoles(spans: TraceSpan[]): string[] {
  const counts = new Map<string, number>();
  for (const span of spans) {
    const label = (span.role_label || '执行片段').trim();
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return Array.from(counts.entries()).map(([role, count]) => (
    count > 1 ? `${role} ×${count}` : role
  ));
}

function finalizeWaveGroup(waveId: string, rawKey: string, spans: TraceSpan[]): TelemetryWaveGroup {
  const ordered = [...spans].sort((a, b) => (a.ts_ms as number) - (b.ts_ms as number));
  let startMs = Infinity;
  let endMs = -Infinity;
  let anyDurationKnown = false;
  let okCount = 0;
  let failCount = 0;
  let warnCount = 0;
  let runningCount = 0;
  let cancelledCount = 0;
  let unknownCount = 0;

  for (const span of ordered) {
    const ts = span.ts_ms as number;
    if (hasKnownDuration(span)) anyDurationKnown = true;
    const finish = ts + safeDuration(span);
    if (ts < startMs) startMs = ts;
    if (finish > endMs) endMs = finish;
    const bucket = classifyCanonicalSpanStatus(span);
    if (bucket === 'running') runningCount += 1;
    else if (bucket === 'failed') failCount += 1;
    else if (bucket === 'blocked') warnCount += 1;
    else if (bucket === 'ok') okCount += 1;
    else if (bucket === 'cancelled') cancelledCount += 1;
    else unknownCount += 1;
  }

  const otherCount = cancelledCount + unknownCount;
  const total = ordered.length;
  let status: TelemetryWaveGroup['status'] = 'unknown';
  let statusLabel = '状态未知';
  let statusTone: TelemetryWaveGroup['statusTone'] = 'default';

  if (runningCount > 0) {
    status = 'running';
    statusLabel = '执行中';
    statusTone = 'warning';
  } else if (failCount > 0) {
    status = 'failed';
    const hasTimeout = ordered.some((s) => s.status === 'timed_out');
    statusLabel = total > failCount
      ? (hasTimeout ? `部分超时 (${failCount}/${total})` : `含失败 (${failCount}/${total})`)
      : (hasTimeout ? '超时' : '失败');
    statusTone = 'danger';
  } else if (warnCount > 0) {
    status = 'blocked';
    const allPaused = warnCount === total && ordered.every((s) => s.status === 'paused');
    statusLabel = allPaused ? '已暂停' : '已阻断';
    statusTone = 'warning';
  } else if (okCount === total && total > 0) {
    status = 'succeeded';
    statusLabel = total === 1 ? (ordered[0].status_badge?.label || '运行通过') : '运行通过';
    statusTone = 'success';
  } else if (cancelledCount === total && total > 0) {
    status = 'cancelled';
    statusLabel = '已取消';
    statusTone = 'default';
  } else if (okCount > 0) {
    status = 'unknown';
    statusLabel = `部分通过 (${okCount}/${total})`;
    statusTone = 'default';
  }

  const clampedEnd = Math.max(startMs, endMs);
  const wallDurationMs = anyDurationKnown || clampedEnd > startMs
    ? Math.max(0, clampedEnd - startMs)
    : null;
  const leadSpan = ordered.find((s) => classifyCanonicalSpanStatus(s) === 'failed')
    ?? ordered.find((s) => classifyCanonicalSpanStatus(s) === 'blocked')
    ?? ordered[0];

  return {
    waveId,
    title: resolveWaveTitle(ordered, rawKey),
    rawSubtitle: ordered[0]?.subtitle ?? '',
    startMs,
    endMs: clampedEnd,
    wallDurationMs,
    spans: ordered,
    leadSpan,
    status,
    statusLabel,
    statusTone,
    roleSummary: summarizeRoles(ordered),
    okCount,
    failCount,
    warnCount,
    otherCount,
  };
}

export function buildTelemetryWaveGroups(spans: TraceSpan[]): TelemetryWaveGroup[] {
  const timed = spans
    .filter((span) => isValidSpanTs(span))
    .sort((a, b) => (a.ts_ms as number) - (b.ts_ms as number));
  if (timed.length === 0) return [];

  const explicitBuckets = new Map<string, TraceSpan[]>();
  const ungrouped: TraceSpan[] = [];

  for (const span of timed) {
    const key = spanRawWaveKey(span);
    if (key) {
      const list = explicitBuckets.get(key);
      if (list) list.push(span);
      else explicitBuckets.set(key, [span]);
    } else {
      ungrouped.push(span);
    }
  }

  const waves: TelemetryWaveGroup[] = [];
  let seq = 0;

  for (const [rawKey, list] of explicitBuckets.entries()) {
    let current: TraceSpan[] = [];
    let currentEnd = -Infinity;
    for (const span of list) {
      const ts = span.ts_ms as number;
      if (current.length > 0 && ts - currentEnd > WAVE_SPLIT_GAP_MS) {
        seq += 1;
        waves.push(finalizeWaveGroup(`wave-${seq}`, rawKey, current));
        current = [];
        currentEnd = -Infinity;
      }
      current.push(span);
      currentEnd = Math.max(currentEnd, ts + safeDuration(span));
    }
    if (current.length > 0) {
      seq += 1;
      waves.push(finalizeWaveGroup(`wave-${seq}`, rawKey, current));
    }
  }

  let cluster: TraceSpan[] = [];
  let clusterEnd = -Infinity;
  for (const span of ungrouped) {
    const ts = span.ts_ms as number;
    if (cluster.length > 0 && ts - clusterEnd > UNGROUPED_CLUSTER_GAP_MS) {
      seq += 1;
      waves.push(finalizeWaveGroup(`wave-${seq}`, `cluster-${seq}`, cluster));
      cluster = [];
      clusterEnd = -Infinity;
    }
    cluster.push(span);
    clusterEnd = Math.max(clusterEnd, ts + safeDuration(span));
  }
  if (cluster.length > 0) {
    seq += 1;
    waves.push(finalizeWaveGroup(`wave-${seq}`, `cluster-${seq}`, cluster));
  }

  return waves.sort((a, b) => b.endMs - a.endMs || b.startMs - a.startMs);
}

export interface SpanWaveMeta {
  waveId: string;
  title: string;
}

export function buildSpanWaveIdMap(spans: TraceSpan[]): Map<string, SpanWaveMeta> {
  const map = new Map<string, SpanWaveMeta>();
  const waves = buildTelemetryWaveGroups(spans);
  for (const wave of waves) {
    if (!spanRawWaveKey(wave.leadSpan) && wave.spans.length < 2) continue;
    for (const span of wave.spans) {
      if (span.span_id) {
        map.set(span.span_id, { waveId: wave.waveId, title: wave.title });
      }
    }
  }
  return map;
}
