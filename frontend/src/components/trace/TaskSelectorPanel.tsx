import * as React from 'react';
import { Layers, Loader2, Search, Sparkles } from 'lucide-react';
import type { TraceSelection } from '../../lib/routes';
import {
  fetchTraceTasks, type TracePagination, type TraceSpan, type TraceTaskItem,
  type TraceTimelineResponse,
} from '../../lib/traceApi';
import {
  badgeLabel, badgeTone, cleanDisplayTitle, formatDuration, formatNumber, formatTimestamp,
  formatWallClockShort, usageSummaryLine,
} from './format';
import { buildTelemetryWaveGroups, type TelemetryWaveGroup } from './telemetryWaves';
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
  hasFormalTasksInProject: boolean | null;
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
  const [formalPresence, setFormalPresence] = React.useState<{
    projectKey: string;
    hasFormal: boolean | null;
  }>({ projectKey: projectId ?? '', hasFormal: null });
  const abortRef = React.useRef<AbortController | null>(null);
  const seqRef = React.useRef(0);
  const cursorRef = React.useRef<string | undefined>(undefined);
  const projectKey = projectId ?? '';

  const load = React.useCallback(async (append: boolean) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++seqRef.current;
    const trimmedQ = q.trim();
    const unfiltered = !trimmedQ && !status;
    setLoading(true);
    setError(null);
    try {
      const page = await fetchTraceTasks(projectId, {
        q: trimmedQ || undefined,
        status: status || undefined,
        cursor: append ? cursorRef.current : undefined,
      }, controller.signal);
      if (seq !== seqRef.current || controller.signal.aborted) return;
      const pageTasks = page.tasks ?? [];
      setTasks((prev) => (append ? dedupeTasks(prev, pageTasks) : pageTasks));
      setPagination(page.pagination ?? null);
      cursorRef.current = page.pagination?.next_cursor ?? undefined;
      if (pageTasks.length > 0 || (typeof page.pagination?.total === 'number' && page.pagination.total > 0)) {
        setFormalPresence({ projectKey, hasFormal: true });
      } else if (unfiltered && !append) {
        setFormalPresence({ projectKey, hasFormal: false });
      }
    } catch (err) {
      if (seq === seqRef.current && !controller.signal.aborted) {
        setError(err instanceof Error ? err.message : '任务加载失败');
        if (!append) {
          setTasks([]);
          setPagination(null);
          cursorRef.current = undefined;
          setFormalPresence({ projectKey, hasFormal: null });
        }
      }
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  }, [projectId, projectKey, q, status]);

  React.useEffect(() => {
    setFormalPresence((prev) => (
      prev.projectKey === projectKey ? prev : { projectKey, hasFormal: null }
    ));
  }, [projectKey]);

  React.useEffect(() => {
    setTasks([]);
    setPagination(null);
    cursorRef.current = undefined;
    void load(false);
    return () => abortRef.current?.abort();
  }, [projectKey, load, refreshToken]);

  const hasFormalTasksInProject = formalPresence.projectKey === projectKey
    ? formalPresence.hasFormal
    : null;

  return {
    tasks,
    pagination,
    loading,
    error,
    hasFormalTasksInProject,
    loadMore: () => void load(true),
  };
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
      className={`relative w-full rounded-lg border px-3 py-2 pl-3.5 text-left transition-all ${
        selected
          ? 'border-accent/45 bg-accent/8 shadow-2xs'
          : 'border-border-subtle bg-surface hover:border-border-strong hover:bg-surface-muted/60'
      }`}
      onClick={() => onSelect(task)}
    >
      {selected && (
        <span aria-hidden="true" className="absolute bottom-2 left-1 top-2 w-0.5 rounded-full bg-accent" />
      )}
      <div className="flex items-start justify-between gap-2">
        <span className="min-w-0 flex-1 truncate text-xs font-semibold text-foreground" title={task.semantic_title || ''}>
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

interface TelemetryWaveCardProps {
  wave: TelemetryWaveGroup;
  selected: boolean;
  onFocusWave: (wave: TelemetryWaveGroup) => void;
}

function TelemetryWaveCard({ wave, selected, onFocusWave }: TelemetryWaveCardProps) {
  const total = Math.max(1, wave.spans.length);
  const okPct = (wave.okCount / total) * 100;
  const warnPct = (wave.warnCount / total) * 100;
  const failPct = (wave.failCount / total) * 100;
  const otherPct = (wave.otherCount / total) * 100;
  const clock = formatWallClockShort(wave.startMs, true);

  return (
    <button
      type="button"
      data-testid="f7-wave-item"
      data-wave-id={wave.waveId}
      aria-pressed={selected}
      onClick={() => onFocusWave(wave)}
      className={`group relative flex flex-col gap-1.5 rounded-lg border px-3 py-2 text-left transition-all ${
        selected
          ? 'border-accent/50 bg-accent/8 shadow-2xs'
          : 'border-border-subtle bg-surface hover:border-border-strong hover:bg-surface-muted/50'
      }`}
    >
      {selected && (
        <span aria-hidden="true" className="absolute bottom-2 left-1 top-2 w-0.5 rounded-full bg-accent" />
      )}
      <div className="flex items-center justify-between gap-2">
        <span className="min-w-0 flex-1 truncate text-xs font-semibold text-foreground" title={wave.title}>
          {wave.title}
        </span>
        <Badge variant={wave.statusTone} className="px-1.5 py-0 text-[10px]">
          {wave.statusLabel}
        </Badge>
      </div>
      <div className="flex flex-wrap items-center gap-1.5 text-[10px] text-muted">
        {clock && <span className="font-mono">{clock}</span>}
        <span>· 跨度 {formatDuration(wave.wallDurationMs)}</span>
        <span>· {wave.spans.length} 席</span>
        {wave.roleSummary.slice(0, 3).map((role) => (
          <span key={role} className="rounded bg-surface-muted px-1.5 py-0 text-[9.5px] text-foreground/80">
            {role}
          </span>
        ))}
      </div>
      <div className="flex h-1 w-full overflow-hidden rounded-full bg-surface-muted">
        {okPct > 0 && <span className="bg-success" style={{ width: `${okPct}%` }} />}
        {warnPct > 0 && <span className="bg-warning" style={{ width: `${warnPct}%` }} />}
        {failPct > 0 && <span className="bg-danger" style={{ width: `${failPct}%` }} />}
        {otherPct > 0 && <span className="bg-muted/45" style={{ width: `${otherPct}%` }} />}
      </div>
    </button>
  );
}

export interface TaskSelectorPanelProps {
  projectId?: string;
  selection: TraceSelection;
  timeline?: TraceTimelineResponse | null;
  onSelectTask: (task: TraceTaskItem) => void;
  onSelectProjectScope: () => void;
  onFocusTimeRange?: (startMs: number, endMs: number, leadSpan?: TraceSpan | null, resetFit?: boolean) => void;
  refreshToken?: number;
}

export function TaskSelectorPanel({
  projectId, selection, timeline, onSelectTask, onSelectProjectScope,
  onFocusTimeRange, refreshToken,
}: TaskSelectorPanelProps) {
  const [q, setQ] = React.useState('');
  const [status, setStatus] = React.useState('');
  const [panelCollapsed, setPanelCollapsed] = React.useState(false);
  const [activeWaveId, setActiveWaveId] = React.useState<string | null>(null);
  const {
    tasks, pagination, loading, error, hasFormalTasksInProject, loadMore,
  } = useTaskPages(projectId, q, status, refreshToken);
  const hasMore = Boolean(pagination?.has_more || pagination?.next_cursor);

  React.useEffect(() => {
    setQ('');
    setStatus('');
    setActiveWaveId(null);
  }, [projectId]);

  React.useEffect(() => {
    setActiveWaveId(null);
  }, [selection.taskKey, selection.runVersion]);

  const telemetryWaveMode = hasFormalTasksInProject === false && !error;
  const allWaves = React.useMemo(
    () => (telemetryWaveMode ? buildTelemetryWaveGroups(timeline?.spans ?? []) : []),
    [telemetryWaveMode, timeline?.spans],
  );
  const filteredWaves = React.useMemo(() => {
    const needle = q.trim().toLowerCase();
    return allWaves.filter((wave) => {
      if (status && wave.status !== status) return false;
      if (!needle) return true;
      return wave.title.toLowerCase().includes(needle)
        || wave.rawSubtitle.toLowerCase().includes(needle)
        || wave.spans.some((s) => (s.semantic_title ?? '').toLowerCase().includes(needle));
    });
  }, [allWaves, q, status]);

  const showWaves = telemetryWaveMode && !loading && allWaves.length > 0;
  const canFocusLatest = tasks.length > 0 || (showWaves && filteredWaves.length > 0);
  const isProjectScope = !selection.taskKey && activeWaveId === null;

  const handleFocusWave = (wave: TelemetryWaveGroup) => {
    setActiveWaveId(wave.waveId);
    onFocusTimeRange?.(wave.startMs, wave.endMs, wave.leadSpan, false);
  };

  const handleSelectProject = () => {
    setActiveWaveId(null);
    onSelectProjectScope();
    onFocusTimeRange?.(0, 0, undefined, true);
  };

  return (
    <div className="flex flex-col gap-2.5 rounded-xl border border-border-subtle bg-surface p-3 shadow-[var(--synodx-shadow)]">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-[200px] flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
          <input
            type="search"
            data-testid="f1-task-search"
            value={q}
            onChange={(event) => setQ(event.target.value)}
            placeholder="搜索语义标题 / 波次 / 切片 / 模型"
            className="h-7.5 w-full rounded-md border border-border-subtle bg-surface-muted/50 pl-8 pr-2.5 text-xs outline-none transition-colors focus:border-accent focus:bg-surface"
          />
        </div>
        <Button
          variant="outline"
          size="sm"
          data-testid="f5-focus-latest-task"
          disabled={!canFocusLatest}
          onClick={() => {
            if (tasks[0]) onSelectTask(tasks[0]);
            else if (showWaves && filteredWaves[0]) handleFocusWave(filteredWaves[0]);
          }}
        >
          <Sparkles className="h-3 w-3 text-accent" />
          {showWaves ? '聚焦最新波次' : '查看最新任务'}
        </Button>
        <Button
          variant={isProjectScope ? 'secondary' : 'outline'}
          size="sm"
          data-testid="f1-scope-project"
          onClick={handleSelectProject}
        >
          <Layers className="h-3 w-3" />
          项目全景时间线
        </Button>
        <Button
          variant="ghost"
          size="sm"
          data-testid="f5-task-panel-toggle"
          aria-expanded={!panelCollapsed}
          onClick={() => setPanelCollapsed((v) => !v)}
        >
          {panelCollapsed ? '展开导航面板' : '收起导航面板'}
        </Button>
      </div>

      {!panelCollapsed && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap gap-1">
              {STATUS_FILTERS.map((filter) => (
                <button
                  key={filter.value || 'all'}
                  type="button"
                  onClick={() => setStatus(filter.value)}
                  aria-pressed={status === filter.value}
                  className={`rounded-full border px-2.5 py-0.5 text-[11px] transition-colors ${
                    status === filter.value
                      ? 'border-accent/40 bg-accent/10 font-medium text-accent'
                      : 'border-border-subtle bg-surface-muted/40 text-muted hover:border-border-strong hover:text-foreground'
                  }`}
                >
                  {filter.label}
                </button>
              ))}
            </div>
            {showWaves && (
              <span className="text-[10px] text-muted">
                遥测波次聚合 · 共 {formatNumber(filteredWaves.length)} 个执行/审监批次（点击聚焦时间窗）
              </span>
            )}
          </div>

          {error && <div className="text-[11px] text-danger">任务加载失败：{error}</div>}

          {tasks.length > 0 ? (
            <div className="grid max-h-44 grid-cols-1 gap-1.5 overflow-y-auto pr-0.5 md:grid-cols-2">
              {tasks.map((task) => {
                const selected = Boolean(
                  selection.taskKey && task.task_key === selection.taskKey
                  && task.run_version === selection.runVersion,
                );
                return <TaskRow key={taskKeyOf(task)} task={task} selected={selected} onSelect={onSelectTask} />;
              })}
            </div>
          ) : showWaves && filteredWaves.length > 0 ? (
            <div
              data-testid="f7-wave-strip"
              className="grid max-h-44 grid-cols-1 gap-1.5 overflow-y-auto pr-0.5 md:grid-cols-2 xl:grid-cols-3"
            >
              {filteredWaves.map((wave) => (
                <TelemetryWaveCard
                  key={wave.waveId}
                  wave={wave}
                  selected={activeWaveId === wave.waveId}
                  onFocusWave={handleFocusWave}
                />
              ))}
            </div>
          ) : !loading ? (
            <div className="rounded-lg border border-dashed border-border-subtle bg-surface-muted/30 px-3 py-3.5 text-center text-xs text-muted">
              {showWaves ? '当前筛选范围暂无匹配遥测波次' : '当前筛选范围暂无任务记录'}
            </div>
          ) : null}

          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] text-muted">
              {loading
                ? '加载中…'
                : tasks.length > 0
                  ? `已加载闭环任务 ${formatNumber(tasks.length)} 项${pagination?.total ? ` / 总计 ${formatNumber(pagination.total)}` : ''}`
                  : showWaves
                    ? `正式清单任务 0 项 · 已呈现遥测波次 ${formatNumber(filteredWaves.length)} 组`
                    : '已加载 0 项'}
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
