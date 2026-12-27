import * as React from 'react';
import { Loader2, Search } from 'lucide-react';
import type { TraceSelection } from '../../lib/routes';
import {
  fetchTraceTasks, type TracePagination, type TraceTaskItem,
} from '../../lib/traceApi';
import {
  badgeLabel, badgeTone, cleanDisplayTitle, formatDuration, formatNumber, formatTimestamp,
  usageSummaryLine,
} from './format';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';

const STATUS_FILTERS = [
  { label: '全部', value: '' },
  { label: '执行中', value: 'running' },
  { label: '已完成', value: 'succeeded' },
  { label: '已阻断', value: 'blocked' },
  { label: '失败', value: 'failed' },
];

function taskKeyOf(task: TraceTaskItem): string {
  return `${task.task_key ?? task.task_id ?? ''}::${task.run_version ?? ''}`;
}

function dedupeTasks(prev: TraceTaskItem[], next: TraceTaskItem[]): TraceTaskItem[] {
  const seen = new Set<string>();
  const result: TraceTaskItem[] = [];
  for (const task of [...prev, ...next]) {
    const key = taskKeyOf(task);
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(task);
  }
  return result;
}

interface TaskPagesState {
  tasks: TraceTaskItem[];
  pagination: TracePagination | null;
  loading: boolean;
  error: string | null;
  loadMore: () => void;
}

function useTaskPages(
  projectId: string | undefined,
  q: string,
  status: string,
  refreshToken?: number,
): TaskPagesState {
  const [tasks, setTasks] = React.useState<TraceTaskItem[]>([]);
  const [pagination, setPagination] = React.useState<TracePagination | null>(null);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const abortRef = React.useRef<AbortController | null>(null);
  const seqRef = React.useRef(0);
  const cursorRef = React.useRef<string | undefined>(undefined);
  const projectKey = projectId ?? '';

  const load = React.useCallback(async (append: boolean) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++seqRef.current;
    setLoading(true);
    setError(null);
    try {
      const page = await fetchTraceTasks(projectId, {
        q: q.trim() || undefined,
        status: status || undefined,
        cursor: append ? cursorRef.current : undefined,
      }, controller.signal);
      if (seq !== seqRef.current || controller.signal.aborted) return;
      setTasks((prev) => (append ? dedupeTasks(prev, page.tasks ?? []) : (page.tasks ?? [])));
      setPagination(page.pagination ?? null);
      cursorRef.current = page.pagination?.next_cursor ?? undefined;
    } catch (err) {
      if (seq === seqRef.current && !controller.signal.aborted) {
        setError(err instanceof Error ? err.message : '任务加载失败');
        if (!append) {
          setTasks([]);
          setPagination(null);
          cursorRef.current = undefined;
        }
      }
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  }, [projectId, q, status]);

  React.useEffect(() => {
    setTasks([]);
    setPagination(null);
    cursorRef.current = undefined;
    void load(false);
    return () => abortRef.current?.abort();
  }, [projectKey, load, refreshToken]);

  return { tasks, pagination, loading, error, loadMore: () => void load(true) };
}

export interface TaskRowProps {
  task: TraceTaskItem;
  selected: boolean;
  onSelect: (task: TraceTaskItem) => void;
}

export function TaskRow({ task, selected, onSelect }: TaskRowProps) {
  const displayTitle = cleanDisplayTitle(task.semantic_title) || '未命名任务';
  const durationMs = task.duration_ms ?? task.observed_duration_ms;
  const spanCount = typeof task.span_count === 'number' && Number.isFinite(task.span_count)
    ? formatNumber(task.span_count)
    : '未知';
  return (
    <button
      type="button"
      data-testid="f1-task-item"
      data-task-key={task.task_key ?? ''}
      data-run-version={task.run_version ?? ''}
      aria-pressed={selected}
      className={`relative w-full rounded-md border px-2.5 py-2 pl-3 text-left transition-colors ${
        selected
          ? 'border-accent/30 bg-accent/5'
          : 'border-border-subtle bg-surface hover:bg-surface-muted/70'
      }`}
      onClick={() => onSelect(task)}
    >
      {selected && (
        <span aria-hidden="true" className="absolute bottom-2 left-1 top-2 w-0.5 rounded-full bg-accent" />
      )}
      <div className="flex items-start justify-between gap-2">
        <span className="min-w-0 flex-1 truncate text-xs font-medium" title={task.semantic_title || ''}>
          {displayTitle}
        </span>
        <Badge variant={badgeTone(task.status_badge)} className="px-1.5 py-0 text-[10px]">
          {badgeLabel(task.status_badge, task.status)}
        </Badge>
      </div>
      <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] text-muted">
        <span>耗时 {formatDuration(durationMs)}</span>
        <span>片段 {spanCount}</span>
        <span>用量 {usageSummaryLine(task.usage_summary)}</span>
        <span>开始 {formatTimestamp(task.started_at_ms)}</span>
      </div>
    </button>
  );
}

export interface TaskSelectorPanelProps {
  projectId?: string;
  selection: TraceSelection;
  onSelectTask: (task: TraceTaskItem) => void;
  onSelectProjectScope: () => void;
  refreshToken?: number;
}

export function TaskSelectorPanel({
  projectId, selection, onSelectTask, onSelectProjectScope, refreshToken,
}: TaskSelectorPanelProps) {
  const [q, setQ] = React.useState('');
  const [status, setStatus] = React.useState('');
  const [panelCollapsed, setPanelCollapsed] = React.useState(false);
  const { tasks, pagination, loading, error, loadMore } = useTaskPages(
    projectId, q, status, refreshToken,
  );
  const hasMore = Boolean(pagination?.has_more || pagination?.next_cursor);

  return (
    <div className="flex flex-col gap-2.5 rounded-lg border border-border-subtle bg-surface-muted/40 p-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-[180px] flex-1">
          <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
          <input
            type="search"
            data-testid="f1-task-search"
            value={q}
            onChange={(event) => setQ(event.target.value)}
            placeholder="搜索语义标题 / 项目 / 切片"
            className="h-7 w-full rounded-md border border-border-subtle bg-surface pl-7 pr-2 text-xs"
          />
        </div>
        <Button
          variant="outline"
          size="sm"
          data-testid="f5-focus-latest-task"
          disabled={tasks.length === 0}
          onClick={() => {
            if (tasks[0]) onSelectTask(tasks[0]);
          }}
        >
          查看最新任务
        </Button>
        <Button variant="secondary" size="sm" data-testid="f1-scope-project" onClick={onSelectProjectScope}>
          项目全景时间线
        </Button>
        <Button
          variant="ghost"
          size="sm"
          data-testid="f5-task-panel-toggle"
          aria-expanded={!panelCollapsed}
          onClick={() => setPanelCollapsed((v) => !v)}
        >
          {panelCollapsed ? '展开任务列表' : '收起任务列表'}
        </Button>
      </div>
      {!panelCollapsed && (
        <>
          <div className="flex flex-wrap gap-1">
            {STATUS_FILTERS.map((filter) => (
              <button
                key={filter.value || 'all'}
                type="button"
                onClick={() => setStatus(filter.value)}
                aria-pressed={status === filter.value}
                className={`rounded-full border px-2.5 py-0.5 text-[11px] transition-colors ${
                  status === filter.value
                    ? 'border-accent/40 bg-accent/10 font-medium text-foreground'
                    : 'border-border-subtle bg-surface text-muted hover:border-border-strong hover:text-foreground'
                }`}
              >
                {filter.label}
              </button>
            ))}
          </div>
          {error && <div className="text-[11px] text-danger">任务加载失败：{error}</div>}
          <div className="flex max-h-40 flex-col gap-1.5 overflow-y-auto pr-0.5">
            {tasks.length === 0 && !loading ? (
              <div className="rounded-md border border-dashed border-border-subtle px-3 py-4 text-center text-xs text-muted">
                当前筛选范围暂无任务记录
              </div>
            ) : tasks.map((task) => {
              const selected = Boolean(
                selection.taskKey && task.task_key === selection.taskKey
                && task.run_version === selection.runVersion,
              );
              return <TaskRow key={taskKeyOf(task)} task={task} selected={selected} onSelect={onSelectTask} />;
            })}
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] text-muted">
              {loading
                ? '加载中…'
                : `已加载 ${formatNumber(tasks.length)} 项${pagination?.total ? ` / 总计 ${formatNumber(pagination.total)}` : ''}`}
            </span>
            {hasMore && (
              <Button variant="outline" size="sm" data-testid="f1-tasks-load-more" disabled={loading} onClick={loadMore}>
                {loading && <Loader2 className="h-3 w-3 animate-spin" />}
                加载更多任务
              </Button>
            )}
          </div>
        </>
      )}
    </div>
  );
}
