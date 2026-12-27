import { ArrowDownRight, ArrowUpRight } from 'lucide-react';
import {
  isValidSpanTs, type TraceFlow, type TraceModelAttribution, type TraceSchedulingEvidence,
  type TraceSpan, type TraceTimelineResponse, type TraceTokenUsage,
} from '../../lib/traceApi';
import { UNKNOWN } from '../../lib/utils';
import { Badge } from '../ui/badge';
import {
  badgeLabel, badgeTone, cleanDisplayTitle, formatCost, formatDuration, formatLaneLabel,
  formatTokenCount, formatTokenUsage, reasonCodeLabel, tierLabel,
} from './format';

const FIELD_LABELS: Record<string, string> = {
  dispatch_id: '派发 ID',
  source_kind: '来源类型',
  source_record_id: '来源记录 ID',
  slice_id: '切片 ID',
  plan_id: '计划 ID',
  acceptance_receipt: '验收回执',
  local_merge_commit: '本地合入提交',
  published_ref: '发布引用',
  archive_receipt: '归档回执',
};

const SOURCE_KIND_LABELS: Record<string, string> = {
  cli_dispatch: 'CLI 派发',
  watched_exec: '受控命令',
  plan_review: '计划交叉评审',
  mobile_turn: '移动会话',
  session_ledger: '会话账本',
  project_stage: '项目阶段',
  trellis_spec: '规范契约',
};

function safeText(value: unknown): string {
  if (typeof value === 'string' && value.trim()) return value;
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  return UNKNOWN;
}

function asString(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function nonEmpty(value?: string | null): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function fieldLabel(key: string): string {
  return FIELD_LABELS[key] ?? key;
}

function displayEntryValue(key: string, value: string): string {
  if (key === 'source_kind') return SOURCE_KIND_LABELS[value] ?? value;
  return value;
}

function entryValueText(value: unknown): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

function toEntries(value: unknown): Array<[string, string]> {
  if (value === null || value === undefined) return [];
  if (Array.isArray(value)) {
    return value
      .map((item, index) => [`${index + 1}`, entryValueText(item)] as [string, string])
      .filter(([, text]) => Boolean(text));
  }
  if (typeof value === 'object') {
    const entries: Array<[string, string]> = [];
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      if (item === null || item === undefined) continue;
      if (typeof item === 'string' && !item.trim()) continue;
      entries.push([key, entryValueText(item)]);
    }
    return entries;
  }
  if (typeof value === 'string' && value.trim()) return [['值', value]];
  return [];
}

function incidence(
  flow: TraceFlow,
  spanId: string,
): { otherId: string | null; direction: '下游' | '上游' } | null {
  if (flow.from_span_id === spanId) return { otherId: flow.to_span_id ?? null, direction: '下游' };
  if (flow.to_span_id === spanId) return { otherId: flow.from_span_id ?? null, direction: '上游' };
  return null;
}

export function resolveStageLaneLabel(timeline: TraceTimelineResponse, span: TraceSpan): string {
  const stageId = typeof span.stage_id === 'string' && span.stage_id ? span.stage_id : null;
  const laneId = typeof span.lane_id === 'string' && span.lane_id ? span.lane_id : null;
  const stage = stageId
    ? (timeline.stage_tracks ?? []).find((item) => item?.stage_id === stageId) ?? null
    : null;
  const lane = stage && laneId
    ? (stage.lanes ?? []).find((item) => item?.lane_id === laneId) ?? null
    : null;
  const stageLabel = stage?.stage_label ? cleanDisplayTitle(stage.stage_label) || stage.stage_label : null;
  const laneLabel = lane?.lane_label ? formatLaneLabel(lane.lane_label) : null;
  const parts = [stageLabel, laneLabel].filter((item): item is string => Boolean(item));
  return parts.length > 0 ? parts.join(' / ') : UNKNOWN;
}

export interface FlowRowProps {
  flow: TraceFlow;
  direction: '下游' | '上游';
  target: TraceSpan | null;
  hasMore?: boolean;
  onJump: (span: TraceSpan) => void;
}

export function FlowRow({ flow, direction, target, hasMore, onJump }: FlowRowProps) {
  const resolved = !flow.unresolved_endpoint && target !== null && isValidSpanTs(target);
  const relation = flow.relation_label || flow.relation || UNKNOWN;
  const Icon = direction === '下游' ? ArrowDownRight : ArrowUpRight;
  return (
    <div className="flex items-center gap-2 rounded border border-border-subtle bg-surface px-2 py-1.5 text-[11px]">
      <Icon className="h-3.5 w-3.5 shrink-0 text-muted" />
      <span className="shrink-0 text-[10px] text-muted">{direction}</span>
      {resolved && target ? (
        <button
          type="button"
          data-testid="f1-flow-jump"
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left font-medium underline-offset-2 hover:underline"
          title={target.semantic_title || ''}
          onClick={() => onJump(target)}
        >
          <Badge variant={badgeTone(target.status_badge)} className="px-1.5 py-0 text-[10px]">
            {badgeLabel(target.status_badge, target.status)}
          </Badge>
          <span className="min-w-0 flex-1 truncate">
            {cleanDisplayTitle(target.semantic_title) || '未命名 Span'}
            <span className="ml-1.5 text-[10px] text-muted">[{relation}]</span>
          </span>
          <span className="shrink-0 text-[10px] text-muted">{formatDuration(target.duration_ms)}</span>
        </button>
      ) : (
        <span className="min-w-0 flex-1 truncate text-muted">
          跨页或未载入端点 <span className="text-[10px]">[{relation}]</span>
          {hasMore && <span className="ml-1 text-[10px] text-accent">可点击加载更多轨迹</span>}
        </span>
      )}
    </div>
  );
}

export interface InspectorFlowsProps {
  span: TraceSpan;
  timeline: TraceTimelineResponse;
  hasMore?: boolean;
  onJumpToSpan: (span: TraceSpan) => void;
}

export function InspectorFlowsSection({ span, timeline, hasMore, onJumpToSpan }: InspectorFlowsProps) {
  const spanId = span.span_id ?? '';
  const byId = new Map<string, TraceSpan>();
  for (const item of timeline.spans ?? []) {
    if (item.span_id) byId.set(item.span_id, item);
  }
  const allFlows = [...(timeline.flows ?? []), ...(timeline.cross_page_flows ?? [])];
  const related: Array<{ flow: TraceFlow; direction: '下游' | '上游'; target: TraceSpan | null }> = [];
  for (const flow of allFlows) {
    const hit = incidence(flow, spanId);
    if (!hit) continue;
    related.push({ flow, direction: hit.direction, target: hit.otherId ? byId.get(hit.otherId) ?? null : null });
  }
  const upstreamCount = related.filter((item) => item.direction === '上游').length;
  const downstreamCount = related.filter((item) => item.direction === '下游').length;
  return (
    <section data-testid="f1-inspector-flows" className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-[11px] font-semibold">因果数据流向</h4>
        <span className="text-[10px] text-muted">上游 {upstreamCount} · 下游 {downstreamCount}</span>
      </div>
      {related.length === 0 ? (
        <p className="text-[11px] text-muted">当前 Span 暂无关联因果流向</p>
      ) : related.map((item, index) => (
        <FlowRow
          key={item.flow.flow_id ?? `${item.direction}-${index}`}
          flow={item.flow}
          direction={item.direction}
          target={item.target}
          hasMore={hasMore}
          onJump={onJumpToSpan}
        />
      ))}
    </section>
  );
}

function attributionSummary(attribution?: TraceModelAttribution | null): string {
  if (!attribution) return '';
  const model = attribution.selected_model || attribution.configured_model || attribution.observed_model_id;
  const parts = [
    attribution.pool_id,
    model,
    attribution.origin_family,
    attribution.tier ? tierLabel(attribution.tier) : null,
  ].filter((item): item is string => typeof item === 'string' && Boolean(item.trim()));
  return Array.from(new Set(parts)).join(' · ');
}

function resolveDisjointProven(evidence?: TraceSchedulingEvidence | null): boolean | null {
  if (!evidence) return null;
  const family = evidence.family_isolation_basis;
  const raw = family && typeof family.disjoint_proven === 'boolean'
    ? family.disjoint_proven
    : evidence.disjoint_proven;
  return typeof raw === 'boolean' ? raw : null;
}

interface RejectedCandidate {
  reasonCode: string;
  count: number;
}

function parseRejectedSummary(raw: unknown[] | null | undefined): RejectedCandidate[] {
  if (!Array.isArray(raw)) return [];
  const out: RejectedCandidate[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const record = item as Record<string, unknown>;
    const reasonCode = typeof record.reason_code === 'string' && record.reason_code.trim()
      ? record.reason_code.trim()
      : null;
    const count = typeof record.count === 'number' && Number.isFinite(record.count)
      ? record.count
      : null;
    if (!reasonCode || count === null) continue;
    out.push({ reasonCode, count });
  }
  return out;
}

export interface InspectorSchedulingProps {
  span: TraceSpan;
  redacted?: boolean;
}

export function InspectorSchedulingSection({ span, redacted }: InspectorSchedulingProps) {
  const isRedacted = redacted === true;
  const evidence = span.scheduling_evidence;
  const attribution = span.model_attribution;
  const selected = evidence?.selected;
  const reasonRaw = safeText(evidence?.reason_code);
  const reason = reasonRaw === UNKNOWN ? (isRedacted ? '只读脱敏' : UNKNOWN) : reasonCodeLabel(reasonRaw);
  const pool = asString(selected?.pool_id) ?? asString(attribution?.pool_id);
  const tierRaw = asString(selected?.tier) ?? asString(attribution?.tier);
  const poolText = pool ?? (isRedacted ? '只读脱敏' : UNKNOWN);
  const tierText = tierRaw ? tierLabel(tierRaw) : (isRedacted ? '只读脱敏' : UNKNOWN);
  const poolTierText = isRedacted && !pool && !tierRaw ? '只读脱敏' : `${poolText} / ${tierText}`;
  const attributionText = isRedacted ? '只读脱敏' : (attributionSummary(attribution) || '暂无');
  const disjoint = resolveDisjointProven(evidence);
  const rejected = isRedacted ? [] : parseRejectedSummary(evidence?.rejected_summary);
  return (
    <section className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">调度归因与模型</h4>
      <dl className="grid grid-cols-1 gap-1 text-[11px] sm:grid-cols-2">
        <div><dt className="inline text-muted">选路依据：</dt><dd className="inline">{reason}</dd></div>
        <div><dt className="inline text-muted">选中池/档位：</dt><dd className="inline">{poolTierText}</dd></div>
        <div><dt className="inline text-muted">角色标签：</dt><dd className="inline">{span.role_label || UNKNOWN}</dd></div>
        <div><dt className="inline text-muted">模型归属：</dt><dd className="inline">{attributionText}</dd></div>
        <div>
          <dt className="inline text-muted">异族隔离：</dt>
          <dd className="inline">{disjoint === null ? UNKNOWN : disjoint ? '已证明' : '未证明'}</dd>
        </div>
      </dl>
      {rejected.length > 0 && (
        <div className="flex flex-wrap gap-1" data-testid="f6-rejected-summary">
          {rejected.map((item, index) => (
            <span
              key={`${item.reasonCode}-${index}`}
              className="inline-flex items-center rounded-full border border-warning/30 bg-warning/10 px-1.5 py-0.5 text-[10px] text-warning"
            >
              淘汰候选：{reasonCodeLabel(item.reasonCode)} × {item.count}
            </span>
          ))}
        </div>
      )}
    </section>
  );
}

interface SummaryRow {
  label: string;
  value: string;
}

function taskContextRows(span: TraceSpan): SummaryRow[] {
  const context = span.task_context;
  if (!context) return [];
  const rows: SummaryRow[] = [];
  const sliceTitle = nonEmpty(context.slice_title);
  if (sliceTitle) rows.push({ label: '切片', value: sliceTitle });
  const wpId = nonEmpty(context.wp_id);
  const wpTitle = nonEmpty(context.wp_title);
  if (wpId || wpTitle) {
    rows.push({ label: '工作包', value: [wpId, wpTitle].filter(Boolean).join(' · ') });
  }
  const taskTitle = nonEmpty(context.task_title);
  if (taskTitle) rows.push({ label: '任务标题', value: taskTitle });
  const taskSummary = nonEmpty(context.task_summary);
  if (taskSummary) rows.push({ label: '任务摘要', value: taskSummary });
  const verdict = nonEmpty(context.verdict);
  if (verdict) rows.push({ label: '审监裁决', value: verdict });
  if (typeof context.open_blockers === 'number' && Number.isFinite(context.open_blockers)) {
    rows.push({ label: '阻断数', value: String(context.open_blockers) });
  }
  const errorCode = nonEmpty(context.error_code);
  if (errorCode) rows.push({ label: '错误码', value: errorCode });
  return rows;
}

function fallbackSummaryRows(span: TraceSpan): SummaryRow[] {
  const roleStage = nonEmpty(span.role_label) ?? nonEmpty(span.role_badge?.label) ?? UNKNOWN;
  const title = cleanDisplayTitle(span.semantic_title) || nonEmpty(span.semantic_title) || UNKNOWN;
  return [
    { label: '角色 / 阶段', value: roleStage },
    { label: '语义标题', value: title },
  ];
}

export interface InspectorTaskSummaryProps {
  span: TraceSpan;
  redacted?: boolean;
}

export function InspectorTaskSummarySection({ span, redacted }: InspectorTaskSummaryProps) {
  const isRedacted = redacted === true;
  const contextRows = isRedacted ? [] : taskContextRows(span);
  const rows = contextRows.length > 0
    ? contextRows
    : (isRedacted ? [] : fallbackSummaryRows(span));
  return (
    <section data-testid="f6-inspector-summary" className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">任务语义摘要</h4>
      {isRedacted ? (
        <p className="text-[11px] text-muted">只读脱敏</p>
      ) : (
        <dl className="space-y-0.5 text-[11px]">
          {rows.map((row, index) => (
            <div key={`${row.label}-${index}`} className="flex gap-1.5 break-all">
              <dt className="shrink-0 text-muted">{row.label}：</dt>
              <dd className="min-w-0">{row.value}</dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

interface TokenPill {
  key: string;
  label: string;
  value: number;
}

function tokenBreakdown(usage?: TraceTokenUsage | null): TokenPill[] {
  if (!usage) return [];
  const fields: Array<[keyof TraceTokenUsage, string]> = [
    ['input_tokens', '输入'],
    ['output_tokens', '输出'],
    ['cached_input_tokens', '缓存'],
    ['reasoning_tokens', '推理'],
  ];
  const pills: TokenPill[] = [];
  for (const [key, label] of fields) {
    const value = usage[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      pills.push({ key, label, value });
    }
  }
  return pills;
}

export function InspectorTokenCostSection({ span }: { span: TraceSpan }) {
  const breakdown = tokenBreakdown(span.token_usage);
  return (
    <section className="space-y-1">
      <h4 className="text-[11px] font-semibold">Token 与成本</h4>
      <div className="text-[11px]">Token：{formatTokenUsage(span.token_usage)}</div>
      {breakdown.length > 0 && (
        <div className="flex flex-wrap gap-1" data-testid="f6-token-breakdown">
          {breakdown.map((item) => (
            <span
              key={item.key}
              className="inline-flex items-center gap-1 rounded-full border border-border-subtle bg-surface-muted px-1.5 py-0.5 text-[10px] text-muted"
            >
              <span>{item.label}</span>
              <span className="font-mono text-foreground">{formatTokenCount(item.value)}</span>
            </span>
          ))}
        </div>
      )}
      <div className="text-[11px]">成本：{formatCost(span.cost)}</div>
    </section>
  );
}

function KeyValueEntries({ entries }: { entries: Array<[string, string]> }) {
  return (
    <div className="space-y-0.5">
      {entries.map(([key, value], index) => (
        <div key={`${key}-${index}`} className="flex gap-1.5 break-all text-[11px]">
          <span className="shrink-0 text-muted">{fieldLabel(key)}：</span>
          <span className="min-w-0 font-mono text-[10px]">{displayEntryValue(key, value)}</span>
        </div>
      ))}
    </div>
  );
}

function InspectorValueBlock({ value, redacted }: { value: unknown; redacted: boolean }) {
  if (redacted) return <span className="text-[11px] text-muted">只读脱敏</span>;
  const entries = toEntries(value);
  if (entries.length === 0) return <span className="text-[11px] text-muted">暂无</span>;
  return <KeyValueEntries entries={entries} />;
}

export function InspectorMetadataSection({ span, redacted }: { span: TraceSpan; redacted: boolean }) {
  return (
    <section className="space-y-1 text-[11px] text-muted">
      <h4 className="text-[11px] font-semibold text-foreground">技术元数据</h4>
      <div className="break-all">span_id：{safeText(span.span_id)}</div>
      <div className="space-y-0.5">
        <span className="text-muted">原始标识：</span>
        <InspectorValueBlock value={span.raw_ids} redacted={redacted} />
      </div>
      <div className="space-y-0.5">
        <span className="text-muted">证据引用：</span>
        <InspectorValueBlock value={span.evidence_refs} redacted={redacted} />
      </div>
    </section>
  );
}
