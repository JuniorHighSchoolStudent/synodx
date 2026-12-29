import * as React from 'react';
import { Activity, ChevronRight, GanttChart, ListTree } from 'lucide-react';
import type { DashboardSnapshot } from '../../lib/api';
import { asRecord, UNKNOWN } from '../../lib/utils';
import { isAbortError } from '../../lib/interconnectApi';
import { fetchTraceTasks, type TraceTaskItem } from '../../lib/traceApi';
import { badgeLabel, badgeTone, cleanDisplayTitle, formatDuration, formatNumber } from '../trace/format';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';

const USD_FORMATTER = new Intl.NumberFormat('zh-CN', {
  minimumFractionDigits: 4,
  maximumFractionDigits: 4,
});

function numericField(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
}

function semanticTitleOf(task: TraceTaskItem): string {
  const raw = typeof task.semantic_title === 'string' ? task.semantic_title.trim() : '';
  const cleaned = cleanDisplayTitle(raw);
  return cleaned || '未命名任务';
}

function rawSemanticTitleOf(task: TraceTaskItem): string {
  return typeof task.semantic_title === 'string' ? task.semantic_title.trim() : '';
}

function durationMsOf(task: TraceTaskItem): number | null {
  const direct = numericField(task.duration_ms);
  if (direct !== null) return direct;
  return numericField(task.observed_duration_ms);
}

function spanCountOf(task: TraceTaskItem): number | null {
  const direct = numericField(task.span_count);
  if (direct !== null) return direct;
  const usageSpan = numericField(asRecord(task.usage_summary).span_count);
  if (usageSpan !== null) return usageSpan;
  return numericField(asRecord(task.stage_progress).span_count);
}

function formatUsdAmount(value: number): string {
  return `$${USD_FORMATTER.format(value)}`;
}

function costSummaryOf(task: TraceTaskItem): string {
  const usage = asRecord(task.usage_summary);
  const costState = typeof usage.cost_state === 'string' ? usage.cost_state : '';
  const estimated = numericField(usage.estimated_cost_usd);
  if (costState === 'priced' && estimated !== null) {
    return `已知 ${formatUsdAmount(estimated)}`;
  }
  if (costState === 'free_tier_policy') return '免费额度';
  if (costState === 'total_tokens_unsplit') return '仅总 Token';
  const knownUsd = usage.known_cost_usd;
  const costSource = usage.cost_source;
  if (typeof knownUsd === 'number' && Number.isFinite(knownUsd) && costSource !== 'unknown') {
    return `已知 ${formatUsdAmount(knownUsd)}`;
  }
  return UNKNOWN;
}

function tokenSummaryOf(task: TraceTaskItem): string {
  const usage = asRecord(task.usage_summary);
  const known = numericField(usage.known_total_tokens_subtotal);
  const total = numericField(usage.total_tokens);
  const tokens = known ?? total;
  if (tokens === null) return UNKNOWN;
  return `${formatNumber(tokens)} Token`;
}

function taskCardKey(task: TraceTaskItem, index: number): string {
  const key = typeof task.task_key === 'string' ? task.task_key : '';
  const version = typeof task.run_version === 'string' ? task.run_version : '';
  return key || version ? `${key}::${version}` : `task-${index}`;
}

function useWorkbenchTasks(activeProjectId?: string, refreshToken?: number) {
  const [tasks, setTasks] = React.useState<TraceTaskItem[]>([]);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const projectKey = activeProjectId ?? '';
  const lastProjectRef = React.useRef<string | null>(null);
  const abortRef = React.useRef<AbortController | null>(null);
  const inFlightProjectRef = React.useRef<string | null>(null);
  const pendingRefetchRef = React.useRef(false);

  const runFetch = React.useCallback(() => {
    if (inFlightProjectRef.current === projectKey && abortRef.current && !abortRef.current.signal.aborted) {
      pendingRefetchRef.current = true;
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    inFlightProjectRef.current = projectKey;
    pendingRefetchRef.current = false;
    if (lastProjectRef.current !== projectKey) {
      lastProjectRef.current = projectKey;
      setTasks([]);
      setError(null);
    }
    setLoading(true);
    fetchTraceTasks(activeProjectId, { limit: 12 }, controller.signal)
      .then((page) => {
        if (controller.signal.aborted) return;
        setTasks(Array.isArray(page.tasks) ? page.tasks : []);
        setError(null);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || isAbortError(err)) return;
        setTasks([]);
        setError(err instanceof Error ? err.message : '任务加载失败');
      })
      .finally(() => {
        if (abortRef.current !== controller) return;
        inFlightProjectRef.current = null;
        if (!controller.signal.aborted) {
          setLoading(false);
          if (pendingRefetchRef.current) {
            pendingRefetchRef.current = false;
            runFetch();
          }
        }
      });
  }, [activeProjectId, projectKey]);

  React.useEffect(() => {
    runFetch();
  }, [runFetch, refreshToken]);

  React.useEffect(() => () => {
    inFlightProjectRef.current = null;
    pendingRefetchRef.current = false;
    abortRef.current?.abort();
  }, [projectKey]);

  return { tasks, loading, error };
}

interface TaskCardProps {
  task: TraceTaskItem;
  onOpenFlowTask: (taskKey: string, runVersion: string) => void;
}

function TaskCard({ task, onOpenFlowTask }: TaskCardProps) {
  const taskKey = typeof task.task_key === 'string' ? task.task_key.trim() : '';
  const runVersion = typeof task.run_version === 'string' ? task.run_version.trim() : '';
  const canOpen = Boolean(taskKey && runVersion);
  const spanCount = spanCountOf(task);
  const handleOpen = () => {
    if (!canOpen) return;
    onOpenFlowTask(taskKey, runVersion);
  };
  return (
    <button
      type="button"
      data-testid="f3-task-card"
      data-task-key={taskKey}
      data-run-version={runVersion}
      disabled={!canOpen}
      title={canOpen ? '在流程画布中查看该任务时间线' : '缺少运行版本，无法定位任务时间线'}
      onClick={handleOpen}
      className="group flex w-full flex-col gap-1.5 rounded-lg border border-border-subtle bg-surface-muted/40 px-3 py-2.5 text-left transition-all hover:border-accent/40 hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-70"
    >
      <div className="flex items-start justify-between gap-2">
        <span className="flex min-w-0 items-center gap-1.5">
          <ListTree className="h-3.5 w-3.5 shrink-0 text-accent" />
          <span
            className="min-w-0 flex-1 truncate text-xs font-semibold text-foreground"
            title={rawSemanticTitleOf(task) || semanticTitleOf(task)}
          >
            {semanticTitleOf(task)}
          </span>
        </span>
        <Badge variant={badgeTone(task.status_badge)} className="px-1.5 py-0 text-[10px]">
          {badgeLabel(task.status_badge, task.status)}
        </Badge>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted">
        <span>耗时 {formatDuration(durationMsOf(task))}</span>
        <span>执行片段 {spanCount === null ? UNKNOWN : formatNumber(spanCount)}</span>
        <span>用量 {tokenSummaryOf(task)}</span>
        <span>成本 {costSummaryOf(task)}</span>
        {canOpen && (
          <span className="ml-auto inline-flex items-center gap-0.5 font-medium text-accent opacity-85 group-hover:opacity-100">
            查看时间线 <ChevronRight className="h-3 w-3" />
          </span>
        )}
      </div>
      {!canOpen && (
        <span className="text-[11px] text-warning">缺少运行版本，无法定位任务时间线</span>
      )}
    </button>
  );
}

interface TelemetryPulseOverviewProps {
  snapshot?: DashboardSnapshot;
  onOpenFlowPanorama?: () => void;
}

function TelemetryPulseOverview({ snapshot, onOpenFlowPanorama }: TelemetryPulseOverviewProps) {
  const sliceSummary = asRecord((snapshot as Record<string, unknown> | undefined)?.slice_task_summary);
  const costSummary = asRecord((snapshot as Record<string, unknown> | undefined)?.cost_summary);
  const tokenSummary = asRecord((snapshot as Record<string, unknown> | undefined)?.token_summary);
  const totalCalls = numericField(costSummary.total_count) ?? numericField(asRecord(sliceSummary.cost_breakdown).total_count);
  const rawAuditCalls = numericField(sliceSummary.audit_calls);
  const auditCalls = rawAuditCalls !== null && totalCalls !== null
    ? Math.min(totalCalls, rawAuditCalls)
    : null;
  const sliceTasks = numericField(sliceSummary.total_tasks);
  const p50Ms = numericField(sliceSummary.p50_task_wall_duration_ms);
  const totalTokens = numericField(asRecord(tokenSummary.tokens).total_tokens);

  if (totalCalls === null || totalCalls === 0) {
    return <p className="text-xs text-muted">当前项目暂无任务轨迹记录</p>;
  }

  const splitKnown = auditCalls !== null;
  const execCalls = splitKnown ? Math.max(0, totalCalls - auditCalls) : null;
  const execPct = splitKnown && execCalls !== null
    ? (execCalls / Math.max(1, totalCalls)) * 100
    : 0;
  const auditPct = splitKnown
    ? (auditCalls / Math.max(1, totalCalls)) * 100
    : 0;

  return (
    <div
      data-testid="f7-workbench-telemetry-pulse"
      className="flex flex-col gap-3 rounded-lg border border-border-subtle bg-surface-muted/40 p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <Activity className="h-3.5 w-3.5 text-accent" />
          <span className="text-xs font-semibold text-foreground">实时遥测执行与异族审监脉冲</span>
          <Badge variant="outline" className="text-[10px]">运行遥测账本</Badge>
        </div>
        {onOpenFlowPanorama && (
          <Button
            size="sm"
            variant="secondary"
            data-testid="f7-open-flow-panorama"
            onClick={onOpenFlowPanorama}
          >
            <GanttChart className="h-3.5 w-3.5" />
            打开全景时间线画布
            <ChevronRight className="h-3 w-3" />
          </Button>
        )}
      </div>

      <div className="space-y-1.5 rounded-md border border-border-subtle bg-surface p-2.5">
        <div className="flex items-center justify-between text-[10px] text-muted">
          <span>
            {splitKnown ? '泳道调用分布（执行派发 vs 跨家族审监）' : '累计遥测调用总量（角色拆分未知/只读脱敏）'}
          </span>
          <span className="font-mono">总计 {formatNumber(totalCalls)} Span</span>
        </div>
        <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-surface-muted">
          {splitKnown ? (
            <>
              {execPct > 0 && (
                <span
                  className="bg-accent/80 transition-all"
                  style={{ width: `${execPct}%` }}
                  title={`执行派发 ${execCalls ?? 0} 次`}
                />
              )}
              {auditPct > 0 && (
                <span
                  className="bg-success/80 transition-all"
                  style={{ width: `${auditPct}%` }}
                  title={`跨家族审监 ${auditCalls} 次`}
                />
              )}
            </>
          ) : (
            <span className="w-full bg-accent/45" />
          )}
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] text-muted">
          {splitKnown && execCalls !== null ? (
            <>
              <span className="inline-flex items-center gap-1">
                <i className="h-2 w-2 rounded-full bg-accent/80" />执行派发 {formatNumber(execCalls)} 席
              </span>
              <span className="inline-flex items-center gap-1">
                <i className="h-2 w-2 rounded-full bg-success/80" />跨家族审监 {formatNumber(auditCalls)} 席
              </span>
            </>
          ) : (
            <span>执行派发：{UNKNOWN} · 跨家族审监：{UNKNOWN}</span>
          )}
        </div>
      </div>

      <dl className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
        <div className="rounded-md border border-border-subtle bg-surface px-2.5 py-1.5">
          <dt className="text-[10px] text-muted">归属切片波次</dt>
          <dd className="mt-0.5 font-semibold text-foreground">{sliceTasks !== null ? `${formatNumber(sliceTasks)} 组` : UNKNOWN}</dd>
        </div>
        <div className="rounded-md border border-border-subtle bg-surface px-2.5 py-1.5">
          <dt className="text-[10px] text-muted">审监总席次</dt>
          <dd className="mt-0.5 font-semibold text-foreground">{auditCalls !== null ? `${formatNumber(auditCalls)} 席` : UNKNOWN}</dd>
        </div>
        <div className="rounded-md border border-border-subtle bg-surface px-2.5 py-1.5">
          <dt className="text-[10px] text-muted">中位墙钟耗时</dt>
          <dd className="mt-0.5 font-semibold text-foreground">{formatDuration(p50Ms)}</dd>
        </div>
        <div className="rounded-md border border-border-subtle bg-surface px-2.5 py-1.5">
          <dt className="text-[10px] text-muted">已知累计 Token</dt>
          <dd className="mt-0.5 truncate font-semibold text-foreground" title={totalTokens !== null ? formatNumber(totalTokens) : UNKNOWN}>
            {totalTokens !== null ? formatNumber(totalTokens) : UNKNOWN}
          </dd>
        </div>
      </dl>
    </div>
  );
}

export interface WorkbenchActiveTasksCardProps {
  activeProjectId?: string;
  snapshot?: DashboardSnapshot;
  refreshToken?: number;
  onOpenFlowTask: (taskKey: string, runVersion: string) => void;
  onOpenFlowPanorama?: () => void;
}

export function WorkbenchActiveTasksCard({
  activeProjectId,
  snapshot,
  refreshToken,
  onOpenFlowTask,
  onOpenFlowPanorama,
}: WorkbenchActiveTasksCardProps) {
  const { tasks, loading, error } = useWorkbenchTasks(activeProjectId, refreshToken);
  return (
    <Card data-testid="f3-active-tasks-card">
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle>活跃任务与时间线轨迹</CardTitle>
          <CardDescription>闭环任务进度、遥测波次脉冲与全量时间线直达入口</CardDescription>
        </div>
        <Badge variant="outline">{loading ? '加载中…' : `${tasks.length} 项闭环`}</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-2">
        {error && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            任务加载失败：{error}
          </div>
        )}
        {loading && tasks.length === 0 && <p className="text-xs text-muted">正在加载任务轨迹…</p>}
        {!loading && !error && tasks.length === 0 && (
          <TelemetryPulseOverview snapshot={snapshot} onOpenFlowPanorama={onOpenFlowPanorama} />
        )}
        {tasks.map((task, index) => (
          <TaskCard key={taskCardKey(task, index)} task={task} onOpenFlowTask={onOpenFlowTask} />
        ))}
      </CardContent>
    </Card>
  );
}
