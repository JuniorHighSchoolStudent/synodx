import * as React from 'react';
import { ChevronRight, ListTree } from 'lucide-react';
import { asRecord, UNKNOWN } from '../../lib/utils';
import { isAbortError } from '../../lib/interconnectApi';
import { fetchTraceTasks, type TraceTaskItem } from '../../lib/traceApi';
import { badgeLabel, badgeTone, cleanDisplayTitle, formatDuration, formatNumber } from '../trace/format';
import { Badge } from '../ui/badge';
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

  React.useEffect(() => {
    const controller = new AbortController();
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
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [activeProjectId, projectKey, refreshToken]);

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
      className="group flex w-full flex-col gap-1.5 rounded-md border border-border-subtle bg-surface-muted/40 px-3 py-2.5 text-left transition-colors hover:border-border-strong hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-70"
    >
      <div className="flex items-start justify-between gap-2">
        <span className="flex min-w-0 items-center gap-1.5">
          <ListTree className="h-3.5 w-3.5 shrink-0 text-muted" />
          <span
            className="min-w-0 flex-1 truncate text-xs font-medium"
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
          <span className="ml-auto inline-flex items-center gap-0.5 text-foreground opacity-70 group-hover:opacity-100">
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

export interface WorkbenchActiveTasksCardProps {
  activeProjectId?: string;
  refreshToken?: number;
  onOpenFlowTask: (taskKey: string, runVersion: string) => void;
}

export function WorkbenchActiveTasksCard({
  activeProjectId,
  refreshToken,
  onOpenFlowTask,
}: WorkbenchActiveTasksCardProps) {
  const { tasks, loading, error } = useWorkbenchTasks(activeProjectId, refreshToken);
  return (
    <Card data-testid="f3-active-tasks-card">
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle>活跃任务</CardTitle>
          <CardDescription>语义任务进度、耗时与成本摘要</CardDescription>
        </div>
        <Badge variant="outline">{loading ? '加载中…' : `${tasks.length} 项`}</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-2">
        {error && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            任务加载失败：{error}
          </div>
        )}
        {loading && tasks.length === 0 && <p className="text-xs text-muted">正在加载任务轨迹…</p>}
        {!loading && !error && tasks.length === 0 && (
          <p className="text-xs text-muted">当前项目暂无任务轨迹记录</p>
        )}
        {tasks.map((task, index) => (
          <TaskCard key={taskCardKey(task, index)} task={task} onOpenFlowTask={onOpenFlowTask} />
        ))}
      </CardContent>
    </Card>
  );
}
