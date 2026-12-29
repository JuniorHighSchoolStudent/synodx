import * as React from 'react';
import { Activity, Loader2, RefreshCw } from 'lucide-react';
import {
  fetchUnifiedAnalytics,
  isAbortError,
  type AnalyticsEmptyState,
  type AnalyticsPoolRow,
  type AnalyticsProjectRow,
  type AnalyticsScope,
  type CostAndTokens,
  type LatencyBucket,
  type StageLatency,
  type UnifiedAnalyticsData,
} from '../../lib/interconnectApi';
import { describeApiError } from '../../lib/settingsApi';
import { UNKNOWN } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent } from '../ui/card';
import { DiagnosticsOpsSection } from './DiagnosticsOpsSection';

export interface DiagnosticsPanelProps {
  projectId?: string;
  redacted?: boolean;
  refreshToken?: number;
}

const WINDOW_OPTIONS: Array<{ days: number; label: string }> = [
  { days: 7, label: '7 天' },
  { days: 30, label: '30 天' },
  { days: 90, label: '90 天' },
  { days: 0, label: '全部' },
];

const STAGE_ROWS: Array<{ key: string; label: string }> = [
  { key: 'exec', label: '执行' },
  { key: 'review', label: '评审' },
  { key: 'supervisor', label: '监督' },
  { key: 'advisory', label: '顾问' },
  { key: 'other', label: '其他' },
];

const NUMBER_FORMATTER = new Intl.NumberFormat('zh-CN');

const EMPTY_STATE_CODE_LABELS: Record<string, string> = {
  no_analytics_records: '当前筛选范围暂无统计记录',
  no_trace_records: '当前筛选范围暂无执行轨迹',
};

const DEGRADED_REASON_LABELS: Record<string, string> = {
  project_root_missing: '项目目录缺失',
  telemetry_unreadable: '遥测数据不可读',
  project_config_unreadable: '项目配置不可读',
  unknown: '未知原因',
};

interface DiagLoadState {
  key: string;
  data: UnifiedAnalyticsData | null;
  loading: boolean;
  error: string | null;
}

function formatCount(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? NUMBER_FORMATTER.format(value) : UNKNOWN;
}

function emptyStateCodeLabel(code?: string): string {
  if (!code) return '';
  return EMPTY_STATE_CODE_LABELS[code] ?? '暂无统计数据';
}

function degradedReasonLabel(value: unknown): string {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw) return '未知原因';
  return DEGRADED_REASON_LABELS[raw] ?? DEGRADED_REASON_LABELS[raw.toLowerCase()] ?? '读取异常';
}

function formatDurationMs(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return UNKNOWN;
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = seconds / 60;
  if (minutes < 60) return `${minutes.toFixed(1)}m`;
  return `${(minutes / 60).toFixed(1)}h`;
}

function formatRatio(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return UNKNOWN;
  return `${(value * 100).toFixed(1)}%`;
}

function formatRounds(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return UNKNOWN;
  return value.toFixed(2);
}

function formatCostUsd(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return UNKNOWN;
  if (value === 0) return '$0.00';
  if (Math.abs(value) < 0.01) return `$${value.toFixed(4)}`;
  return `$${value.toFixed(2)}`;
}

function formatKnownCost(cost: CostAndTokens | undefined): string {
  if (!cost) return UNKNOWN;
  const usd = cost.estimated_cost_usd;
  if (typeof usd !== 'number' || !Number.isFinite(usd)) return UNKNOWN;
  if ((cost.cost_covered_count ?? 0) <= 0) return UNKNOWN;
  return formatCostUsd(usd);
}

function costCoverageBadges(cost: CostAndTokens | undefined): React.ReactNode {
  if (!cost) return <Badge variant="outline">未知</Badge>;
  if (cost.partial === true) return <Badge variant="warning">部分覆盖</Badge>;
  if (formatKnownCost(cost) === UNKNOWN) return <Badge variant="outline">未知</Badge>;
  return <Badge variant="success">全覆盖</Badge>;
}

function DiagnosticsToolbar({
  scope,
  onScopeChange,
  windowDays,
  onWindowDaysChange,
  loading,
  onRefresh,
}: {
  scope: AnalyticsScope;
  onScopeChange: (scope: AnalyticsScope) => void;
  windowDays: number;
  onWindowDaysChange: (days: number) => void;
  loading: boolean;
  onRefresh: () => void;
}) {
  const pillClass = (active: boolean) => `rounded-full border px-2.5 py-1 text-[11px] transition-colors ${
    active
      ? 'border-foreground/35 bg-surface-muted/80 font-medium text-foreground'
      : 'border-transparent text-muted hover:text-foreground'
  }`;
  return (
    <Card>
      <CardContent className="flex flex-wrap items-center gap-2 px-3 py-2.5">
        <div className="flex items-center gap-1 rounded-full border border-border-subtle bg-surface-muted p-0.5">
          <button
            type="button"
            data-testid="f2-diag-scope-project"
            aria-pressed={scope === 'project'}
            onClick={() => onScopeChange('project')}
            className={pillClass(scope === 'project')}
          >
            当前项目
          </button>
          <button
            type="button"
            data-testid="f2-diag-scope-all"
            aria-pressed={scope === 'all'}
            onClick={() => onScopeChange('all')}
            className={pillClass(scope === 'all')}
          >
            全部项目
          </button>
        </div>
        <div className="flex items-center gap-1 rounded-full border border-border-subtle bg-surface-muted p-0.5">
          {WINDOW_OPTIONS.map((option) => (
            <button
              key={option.days}
              type="button"
              data-testid={`f2-diag-window-${option.days}`}
              aria-pressed={windowDays === option.days}
              onClick={() => onWindowDaysChange(option.days)}
              className={pillClass(windowDays === option.days)}
            >
              {option.label}
            </button>
          ))}
        </div>
        <span className="text-[11px] text-muted">数据口径：任务与成本统一统计</span>
        <Button size="sm" variant="outline" data-testid="f2-diag-refresh" onClick={onRefresh}>
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
          {loading ? '刷新中…' : '刷新'}
        </Button>
      </CardContent>
    </Card>
  );
}

function DiagKpiCard({
  testId,
  title,
  value,
  caption,
  badges,
  ratio,
  barTone = 'bg-accent',
}: {
  testId: string;
  title: string;
  value: string;
  caption: React.ReactNode;
  badges?: React.ReactNode;
  ratio?: number | null;
  barTone?: string;
}) {
  const validRatio = typeof ratio === 'number' && Number.isFinite(ratio)
    ? Math.max(0, Math.min(100, ratio * 100))
    : null;
  return (
    <div
      data-testid={testId}
      className="flex flex-col gap-2 rounded-xl border border-border-subtle bg-surface p-3.5 shadow-[var(--synodx-shadow)]"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] font-medium text-muted">{title}</span>
        {badges && <div className="flex flex-wrap gap-1">{badges}</div>}
      </div>
      <span className="break-words text-xl font-semibold leading-7 tracking-tight text-foreground">{value}</span>
      {validRatio !== null && (
        <div className="h-1.5 w-full overflow-hidden rounded-full bg-surface-muted" aria-hidden="true">
          <div className={`h-full rounded-full ${barTone}`} style={{ width: `${Math.max(validRatio, validRatio > 0 ? 4 : 0)}%` }} />
        </div>
      )}
      <div className="mt-auto text-[11px] leading-4.5 text-muted">{caption}</div>
    </div>
  );
}

function DiagKpiGrid({ data }: { data: UnifiedAnalyticsData }) {
  const summary = data.summary;
  const efficiency = data.efficiency;
  const endToEnd = data.stage_latency?.end_to_end;
  const cost = data.cost_and_tokens;
  const tokenRatio = cost?.token_coverage_ratio ?? cost?.total_tokens_coverage_ratio ?? null;
  const callSuccessRatio = (
    typeof summary?.succeeded === 'number'
    && typeof summary?.failed === 'number'
    && summary.succeeded + summary.failed > 0
  )
    ? summary.succeeded / (summary.succeeded + summary.failed)
    : null;
  return (
    <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 xl:grid-cols-4">
      <DiagKpiCard
        testId="f2-diag-kpi-tasks"
        title="任务数与执行状态"
        value={`${formatCount(summary?.task_total)} 项任务`}
        ratio={callSuccessRatio}
        barTone="bg-success"
        caption={`执行成功 ${formatCount(summary?.succeeded)} 次 · 失败 ${formatCount(summary?.failed)} 次 · 进行中 ${formatCount(summary?.in_progress)} 次 · 已取消 ${formatCount(summary?.cancelled)} 次 · 模型调用 ${formatCount(summary?.model_call_count)} 次`}
      />
      <DiagKpiCard
        testId="f2-diag-kpi-quality"
        title="首次通过率与审监阻断率"
        value={`首次通过 ${formatRatio(efficiency?.first_pass_rate)}`}
        ratio={efficiency?.first_pass_rate ?? null}
        barTone="bg-accent"
        caption={`审监阻断率 ${formatRatio(efficiency?.audit_block_rate)} · 平均返修轮次 ${formatRounds(efficiency?.avg_rework_rounds)}`}
      />
      <DiagKpiCard
        testId="f2-diag-kpi-latency"
        title="端到端 P50 / P95 耗时"
        value={`P50 ${formatDurationMs(endToEnd?.p50_ms)}`}
        caption={`P95 ${formatDurationMs(endToEnd?.p95_ms)} · 平均 ${formatDurationMs(endToEnd?.avg_ms)} · 样本 ${formatCount(endToEnd?.sample_count)}`}
      />
      <DiagKpiCard
        testId="f2-diag-kpi-cost"
        title="已知成本与 Token 覆盖率"
        value={formatKnownCost(cost)}
        badges={costCoverageBadges(cost)}
        ratio={tokenRatio}
        barTone="bg-warning"
        caption={`Token 覆盖率 ${formatRatio(tokenRatio)} · 已知 Token ${formatCount(cost?.known_total_tokens_subtotal)} · 模型调用数 ${formatCount(cost?.model_call_count)} 次`}
      />
    </div>
  );
}

function StageLatencyTable({ latency }: { latency?: StageLatency }) {
  const byStage = latency?.by_stage ?? {};
  const hasSamples = STAGE_ROWS.some((row) => (byStage[row.key]?.sample_count ?? 0) > 0);
  const maxP95 = Math.max(
    1,
    ...STAGE_ROWS.map((row) => {
      const val = byStage[row.key]?.p95_ms;
      return typeof val === 'number' && Number.isFinite(val) && val > 0 ? val : 0;
    }),
  );
  return (
    <section data-testid="f2-diag-stage-table" className="flex flex-col gap-2.5 rounded-xl border border-border-subtle bg-surface p-3.5 shadow-[var(--synodx-shadow)]">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-xs font-semibold text-foreground">阶段耗时分布</h4>
        <span className="text-[10px] text-muted">按 P95 峰值相对比例着色</span>
      </div>
      {!hasSamples ? (
        <p className="text-[11px] text-muted">暂无阶段耗时样本。</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-[11px]">
            <thead>
              <tr className="border-b border-border-subtle text-[10px] text-muted">
                <th className="px-2 py-1.5 font-medium">阶段</th>
                <th className="px-2 py-1.5 font-medium">样本</th>
                <th className="px-2 py-1.5 font-medium">P50</th>
                <th className="px-2 py-1.5 font-medium">P95 峰值分布</th>
                <th className="px-2 py-1.5 text-right font-medium">平均</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-subtle/70">
              {STAGE_ROWS.map((row) => {
                const bucket: LatencyBucket = byStage[row.key] ?? {};
                const p95 = typeof bucket.p95_ms === 'number' && Number.isFinite(bucket.p95_ms) && bucket.p95_ms > 0
                  ? bucket.p95_ms
                  : null;
                const widthPct = p95 !== null ? Math.max(6, Math.round((p95 / maxP95) * 100)) : 0;
                return (
                  <tr key={row.key} data-testid={`f2-diag-stage-row-${row.key}`}>
                    <td className="px-2 py-2 font-medium text-foreground">{row.label}</td>
                    <td className="px-2 py-2 font-mono text-muted">{formatCount(bucket.sample_count)}</td>
                    <td className="px-2 py-2 font-mono">{formatDurationMs(bucket.p50_ms)}</td>
                    <td className="min-w-[140px] px-2 py-2">
                      <div className="flex items-center gap-2">
                        <span className="w-12 shrink-0 font-mono">{formatDurationMs(bucket.p95_ms)}</span>
                        {p95 !== null && (
                          <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-surface-muted" aria-hidden="true">
                            <span className="block h-full rounded-full bg-accent/70" style={{ width: `${widthPct}%` }} />
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="px-2 py-2 text-right font-mono text-muted">{formatDurationMs(bucket.avg_ms)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function PoolTable({ rows }: { rows: AnalyticsPoolRow[] }) {
  return (
    <section data-testid="f2-diag-pool-table" className="flex flex-col gap-2.5 rounded-xl border border-border-subtle bg-surface p-3.5 shadow-[var(--synodx-shadow)]">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-xs font-semibold text-foreground">源池运行表现</h4>
        <span className="text-[10px] text-muted">调用吞吐与健康率</span>
      </div>
      {rows.length === 0 ? (
        <p className="text-[11px] text-muted">暂无源池调用数据。</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[420px] text-left text-[11px]">
            <thead>
              <tr className="border-b border-border-subtle text-[10px] text-muted">
                <th className="px-2 py-1.5 font-medium">源池</th>
                <th className="px-2 py-1.5 font-medium">执行次数</th>
                <th className="px-2 py-1.5 font-medium">成功</th>
                <th className="px-2 py-1.5 font-medium">失败</th>
                <th className="px-2 py-1.5 font-medium">成功率</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-subtle/70">
              {rows.map((row) => {
                const rate = typeof row.success_rate === 'number' && Number.isFinite(row.success_rate)
                  ? Math.max(0, Math.min(100, row.success_rate * 100))
                  : null;
                const barTone = rate === null
                  ? 'bg-muted'
                  : rate >= 90
                    ? 'bg-success'
                    : rate >= 70
                      ? 'bg-warning'
                      : 'bg-danger';
                return (
                  <tr key={row.pool_id ?? ''}>
                    <td className="px-2 py-2 font-mono font-medium text-foreground">{row.pool_id ?? UNKNOWN}</td>
                    <td className="px-2 py-2 font-mono">{formatCount(row.call_count)}</td>
                    <td className="px-2 py-2 font-mono text-success">{formatCount(row.succeeded_count)}</td>
                    <td className={`px-2 py-2 font-mono ${(row.failed_count ?? 0) > 0 ? 'text-danger' : 'text-muted'}`}>
                      {formatCount(row.failed_count)}
                    </td>
                    <td className="min-w-[126px] px-2 py-2">
                      <div className="flex items-center gap-2">
                        <span className="w-11 shrink-0 font-mono">{formatRatio(row.success_rate)}</span>
                        {rate !== null && (
                          <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-surface-muted" aria-hidden="true">
                            <span className={`block h-full rounded-full ${barTone}`} style={{ width: `${Math.max(rate, rate > 0 ? 4 : 0)}%` }} />
                          </span>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function formatProjectKnownCost(row: AnalyticsProjectRow): string {
  if (row.estimated_cost_usd == null || row.cost_source === 'unknown') return UNKNOWN;
  if (typeof row.estimated_cost_usd !== 'number' || !Number.isFinite(row.estimated_cost_usd)) return UNKNOWN;
  return formatCostUsd(row.estimated_cost_usd);
}

function ProjectTable({ rows }: { rows: AnalyticsProjectRow[] }) {
  return (
    <section data-testid="f2-diag-project-table" className="flex flex-col gap-2 rounded-lg border border-border-subtle bg-surface p-3">
      <h4 className="text-xs font-semibold">按项目摘要</h4>
      {rows.length === 0 ? (
        <p className="text-[11px] text-muted">暂无项目维度明细。</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-[11px]">
            <thead>
              <tr className="text-[10px] text-muted">
                <th className="px-2 py-1 font-medium">项目</th>
                <th className="px-2 py-1 font-medium">任务数</th>
                <th className="px-2 py-1 font-medium">成功记录</th>
                <th className="px-2 py-1 font-medium">失败记录</th>
                <th className="px-2 py-1 font-medium">模型调用数</th>
                <th className="px-2 py-1 font-medium">已知成本</th>
                <th className="px-2 py-1 font-medium">Token 覆盖率</th>
                <th className="px-2 py-1 font-medium">覆盖状态</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr
                  key={row.project_id ?? ''}
                  data-testid="f2-diag-project-row"
                  className="border-t border-border-subtle"
                >
                  <td className="px-2 py-1.5 font-mono">{row.project_id ?? UNKNOWN}</td>
                  <td className="px-2 py-1.5">{formatCount(row.task_total)}</td>
                  <td className="px-2 py-1.5">{formatCount(row.succeeded)}</td>
                  <td className="px-2 py-1.5">{formatCount(row.failed)}</td>
                  <td className="px-2 py-1.5">{formatCount(row.model_call_count)}</td>
                  <td className="px-2 py-1.5">{formatProjectKnownCost(row)}</td>
                  <td className="px-2 py-1.5">{formatRatio(row.total_tokens_coverage_ratio)}</td>
                  <td className="px-2 py-1.5">
                    <Badge variant={row.partial ? 'warning' : formatProjectKnownCost(row) === UNKNOWN ? 'outline' : 'success'}>
                      {row.partial ? '部分覆盖' : formatProjectKnownCost(row) === UNKNOWN ? '未知' : '完整'}
                    </Badge>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function EmptyAnalyticsCard({ state }: { state: AnalyticsEmptyState }) {
  return (
    <div
      data-testid="f2-diag-empty"
      className="flex flex-col items-center gap-1.5 rounded-lg border border-dashed border-border-subtle bg-surface px-4 py-8 text-center"
    >
      <Activity className="h-5 w-5 text-muted" />
      <div className="text-sm font-semibold">{state.title ?? '当前筛选范围暂无统计数据'}</div>
      <div className="text-xs text-muted">{state.hint ?? '发起派发或切换项目/时间窗口后将呈现统计结果'}</div>
      {state.code && (
        <span className="text-[10px] text-muted" title={state.code}>
          {emptyStateCodeLabel(state.code)}
        </span>
      )}
    </div>
  );
}

function DegradedProjects({ data }: { data: UnifiedAnalyticsData }) {
  const degraded = Array.isArray(data.degraded_projects) ? data.degraded_projects : [];
  if (degraded.length === 0) return null;
  return (
    <div
      data-testid="f2-diag-degraded"
      className="flex flex-wrap items-center gap-2 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] text-warning"
    >
      <span>降级项目：</span>
      {degraded.map((item, index) => (
        <Badge
          key={`${item.project_id ?? index}-${index}`}
          variant="warning"
          title={item.reason_code ?? undefined}
        >
          {item.project_id ?? UNKNOWN} · {degradedReasonLabel(item.reason_code)}
        </Badge>
      ))}
    </div>
  );
}

export function DiagnosticsPanel({ projectId, redacted, refreshToken }: DiagnosticsPanelProps) {
  const readOnly = redacted === true;
  const [scope, setScope] = React.useState<AnalyticsScope>('project');
  const [windowDays, setWindowDays] = React.useState(30);
  const [reloadTick, setReloadTick] = React.useState(0);
  const requestKey = `${projectId ?? ''}|${scope}|${windowDays}`;
  const [state, setState] = React.useState<DiagLoadState>({
    key: requestKey,
    data: null,
    loading: true,
    error: null,
  });
  const seqRef = React.useRef(0);

  React.useEffect(() => {
    const seq = ++seqRef.current;
    const controller = new AbortController();
    const key = `${projectId ?? ''}|${scope}|${windowDays}`;
    setState((prev) => (
      prev.key === key
        ? { ...prev, loading: true, error: null }
        : { key, data: null, loading: true, error: null }
    ));
    fetchUnifiedAnalytics({ projectId, scope, windowDays }, controller.signal)
      .then((payload) => {
        if (seq !== seqRef.current) return;
        setState({ key, data: payload, loading: false, error: null });
      })
      .catch((error: unknown) => {
        if (seq !== seqRef.current || isAbortError(error)) return;
        setState({ key, data: null, loading: false, error: describeApiError(error) });
      });
    return () => controller.abort();
  }, [projectId, scope, windowDays, refreshToken, reloadTick]);

  const fresh = state.key === requestKey;
  const data = fresh ? state.data : null;
  const loading = fresh ? state.loading : true;
  const error = fresh ? state.error : null;
  const emptyState = data?.empty_state ?? null;
  return (
    <div className="flex flex-col gap-3" data-testid="f2-diagnostics-panel">
      <DiagnosticsToolbar
        scope={scope}
        onScopeChange={setScope}
        windowDays={windowDays}
        onWindowDaysChange={setWindowDays}
        loading={loading}
        onRefresh={() => setReloadTick((value) => value + 1)}
      />
      {error && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
          统一分析数据加载失败：{error}
        </div>
      )}
      {loading && !data ? (
        <div className="flex items-center gap-2 rounded-lg border border-border-subtle bg-surface-muted px-4 py-8 text-xs text-muted">
          <Loader2 className="h-4 w-4 animate-spin" />正在加载统一分析数据…
        </div>
      ) : data ? (
        <>
          <DiagKpiGrid data={data} />
          <DegradedProjects data={data} />
          {emptyState ? (
            <EmptyAnalyticsCard state={emptyState} />
          ) : (
            <>
              <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
                <StageLatencyTable latency={data.stage_latency} />
                <PoolTable rows={data.by_pool ?? []} />
              </div>
              <ProjectTable rows={data.by_project ?? []} />
            </>
          )}
        </>
      ) : null}
      <DiagnosticsOpsSection
        projectId={projectId}
        redacted={readOnly}
        refreshToken={refreshToken}
        costWindowDays={windowDays > 0 ? windowDays : 30}
      />
    </div>
  );
}
