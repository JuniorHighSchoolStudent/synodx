import * as React from 'react';
import { CheckCircle2, Inbox, Layers, MessageSquareMore, RefreshCw, ShieldCheck } from 'lucide-react';
import type { DashboardSnapshot } from '../lib/api';
import { cn, UNKNOWN } from '../lib/utils';
import {
  computeActionPendingSummary,
  isExplicitViewer,
  isVerifiedNonViewerForProject,
  type ActionPendingSummary,
} from '../lib/workbenchMetrics';
import {
  fetchActionInbox,
  fetchSchedulerRouting,
  fetchSessionGrants,
  fetchSessions,
  fetchTurns,
  fetchVoiceIntakes,
  type ActionInboxResponse,
  type SchedulerRoutingResponse,
  type SessionGrantsResponse,
  type SessionsListResponse,
  type TurnsResponse,
  type VoiceIntakeRecord,
} from '../lib/workbenchApi';
import { resolveLiveRevision, StageFeaturePanel } from '../components/workbench/WorkbenchQuickControlCard';
import { ActionInboxPanel } from '../components/tasks/ActionInboxPanel';
import { DemandIntakeCard } from '../components/tasks/DemandIntakeCard';
import { SessionsPanel } from '../components/tasks/SessionsPanel';
import { Button } from '../components/ui/button';
import { KpiCard } from './KpiCard';
import { ViewShell } from './ViewShell';

type TasksTab = 'inbox' | 'sessions';

const SESSIONS_PAGE_SIZE = 50;
const SESSIONS_MAX_AUTO_PAGES = 200;

interface SessionsPagerState {
  sessions: Array<Record<string, unknown>>;
  meta: SessionsListResponse | null;
  offset: number;
  loading: boolean;
  exhausted: boolean;
  generation: number;
  controller: AbortController | null;
}

interface SessionsPagerRef {
  current: SessionsPagerState;
}

interface SessionsPagination {
  sessionsData: SessionsListResponse | null;
  loadingMoreSessions: boolean;
  hasMoreSessions: boolean;
  loadMoreSessions: () => void;
  ensureBucketLoaded: (bucket: string) => void;
}

export interface TasksViewProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  isLoading: boolean;
  error?: string | null;
  refreshToken?: number;
  initialTab?: 'inbox' | 'sessions';
  onRefresh?: () => void;
}

function createSessionsPagerState(): SessionsPagerState {
  return {
    sessions: [],
    meta: null,
    offset: 0,
    loading: false,
    exhausted: false,
    generation: 0,
    controller: null,
  };
}

function resetSessionsPagerState(state: SessionsPagerState): AbortController {
  state.generation += 1;
  state.controller?.abort();
  const controller = new AbortController();
  state.controller = controller;
  state.sessions = [];
  state.meta = null;
  state.offset = 0;
  state.loading = false;
  state.exhausted = false;
  return controller;
}

function sessionIdOf(row: Record<string, unknown>): string {
  return typeof row.session_id === 'string' ? row.session_id.trim() : '';
}

function sessionBucketOf(row: Record<string, unknown>): string {
  const lifecycle = typeof row.lifecycle_bucket === 'string' ? row.lifecycle_bucket.trim() : '';
  const bucket = typeof row.bucket === 'string' ? row.bucket.trim() : '';
  return lifecycle || bucket || 'unknown';
}

function mergeSessionRows(
  existing: Array<Record<string, unknown>>,
  incoming: unknown,
): Array<Record<string, unknown>> {
  const merged = [...existing];
  const seen = new Set<string>();
  for (const row of existing) {
    const id = sessionIdOf(row);
    if (id) seen.add(id);
  }
  if (!Array.isArray(incoming)) return merged;
  for (const raw of incoming) {
    if (!raw || typeof raw !== 'object') continue;
    const row = raw as Record<string, unknown>;
    const id = sessionIdOf(row);
    if (id && seen.has(id)) continue;
    if (id) seen.add(id);
    merged.push(row);
  }
  return merged;
}

function commitSessionPage(
  state: SessionsPagerState,
  response: SessionsListResponse,
): number {
  const pageRows = Array.isArray(response.sessions) ? response.sessions : [];
  const merged = mergeSessionRows(state.sessions, response.sessions);
  state.sessions = merged;
  state.meta = { ...(state.meta ?? {}), ...response, sessions: merged };
  state.offset += pageRows.length;
  if (pageRows.length === 0) state.exhausted = true;
  return pageRows.length;
}

function numericTotal(meta: SessionsListResponse | null): number | null {
  const total = meta?.total;
  return typeof total === 'number' && Number.isFinite(total) ? total : null;
}

function bucketTarget(meta: SessionsListResponse | null, bucket: string): number | null {
  const value = meta?.bucket_counts?.[bucket];
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function countLoadedBucket(rows: Array<Record<string, unknown>>, bucket: string): number {
  let count = 0;
  for (const row of rows) {
    if (sessionBucketOf(row) === bucket) count += 1;
  }
  return count;
}

function runBucketBackfill(
  stateRef: SessionsPagerRef,
  fetchPage: (generation: number) => Promise<boolean>,
  bucket: string,
): void {
  const state = stateRef.current;
  if (!bucket || bucket === 'all' || state.loading || state.exhausted) return;
  const initialTotal = numericTotal(state.meta);
  if (initialTotal === null || state.sessions.length >= initialTotal) return;
  const target = bucketTarget(state.meta, bucket);
  if (target === null || countLoadedBucket(state.sessions, bucket) >= target) return;
  const generation = state.generation;
  void (async () => {
    for (let page = 0; page < SESSIONS_MAX_AUTO_PAGES; page += 1) {
      if (state.generation !== generation || state.exhausted) return;
      if (numericTotal(state.meta) !== initialTotal) return;
      if (state.sessions.length >= initialTotal) return;
      const goal = bucketTarget(state.meta, bucket) ?? target;
      if (countLoadedBucket(state.sessions, bucket) >= goal) return;
      const loaded = await fetchPage(generation);
      if (!loaded) return;
    }
  })();
}

function useSessionsPagination(
  activeProjectId?: string,
  refreshToken?: number,
  tick = 0,
): SessionsPagination {
  const [sessions, setSessions] = React.useState<Array<Record<string, unknown>>>([]);
  const [meta, setMeta] = React.useState<SessionsListResponse | null>(null);
  const [loadingMore, setLoadingMore] = React.useState(false);
  const stateRef = React.useRef<SessionsPagerState>(createSessionsPagerState());

  const fetchPage = React.useCallback(async (generation: number): Promise<boolean> => {
    const state = stateRef.current;
    const controller = state.controller;
    if (state.generation !== generation || state.loading || state.exhausted) return false;
    if (!controller || controller.signal.aborted) return false;
    state.loading = true;
    setLoadingMore(true);
    try {
      const response = await fetchSessions(
        activeProjectId,
        SESSIONS_PAGE_SIZE,
        state.offset,
        controller.signal,
      );
      if (state.generation !== generation || controller.signal.aborted) return false;
      const count = commitSessionPage(state, response);
      setSessions(state.sessions);
      setMeta(state.meta);
      return count > 0;
    } catch {
      if (state.generation === generation) state.exhausted = true;
      return false;
    } finally {
      if (state.generation === generation) {
        state.loading = false;
        setLoadingMore(false);
      }
    }
  }, [activeProjectId]);

  React.useEffect(() => {
    const state = stateRef.current;
    const controller = resetSessionsPagerState(state);
    const generation = state.generation;
    setSessions([]);
    setMeta(null);
    setLoadingMore(false);
    fetchSessions(activeProjectId, SESSIONS_PAGE_SIZE, 0, controller.signal)
      .then((data) => {
        if (state.generation !== generation || controller.signal.aborted) return;
        commitSessionPage(state, data);
        setSessions(state.sessions);
        setMeta(state.meta);
      })
      .catch(() => {
        if (state.generation !== generation || controller.signal.aborted) return;
        state.exhausted = true;
        setSessions(state.sessions);
        setMeta(state.meta);
      });
    return () => {
      controller.abort();
      if (state.generation === generation) state.controller = null;
    };
  }, [activeProjectId, refreshToken, tick]);

  const total = numericTotal(meta);
  const hasMoreSessions = total !== null && sessions.length < total;
  const loadMoreSessions = React.useCallback(() => {
    const state = stateRef.current;
    if (!state.meta || state.loading || state.exhausted) return;
    const currentTotal = numericTotal(state.meta);
    if (currentTotal !== null && state.sessions.length >= currentTotal) return;
    void fetchPage(state.generation);
  }, [fetchPage]);
  const ensureBucketLoaded = React.useCallback((bucket: string) => {
    runBucketBackfill(stateRef, fetchPage, bucket);
  }, [fetchPage]);

  return {
    sessionsData: meta,
    loadingMoreSessions: loadingMore,
    hasMoreSessions,
    loadMoreSessions,
    ensureBucketLoaded,
  };
}

function useSafeTasksData(
  activeProjectId?: string,
  refreshToken?: number,
  tick = 0,
) {
  const [turnsData, setTurnsData] = React.useState<TurnsResponse | null>(null);
  const [grantsData, setGrantsData] = React.useState<SessionGrantsResponse | null>(null);
  const [routingData, setRoutingData] = React.useState<SchedulerRoutingResponse | null>(null);

  React.useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    fetchTurns(activeProjectId, 20, signal)
      .then((data) => { if (!signal.aborted) setTurnsData(data); })
      .catch(() => { if (!signal.aborted) setTurnsData(null); });
    fetchSessionGrants(activeProjectId, signal)
      .then((data) => { if (!signal.aborted) setGrantsData(data); })
      .catch(() => { if (!signal.aborted) setGrantsData(null); });
    fetchSchedulerRouting(activeProjectId, signal)
      .then((data) => { if (!signal.aborted) setRoutingData(data); })
      .catch(() => { if (!signal.aborted) setRoutingData(null); });
    return () => controller.abort();
  }, [activeProjectId, refreshToken, tick]);

  return { turnsData, grantsData, routingData };
}

function useSensitiveTasksData(
  activeProjectId: string | undefined,
  enabled: boolean,
  refreshToken?: number,
  tick = 0,
) {
  const [inbox, setInbox] = React.useState<ActionInboxResponse | null>(null);
  const [voiceIntakes, setVoiceIntakes] = React.useState<VoiceIntakeRecord[]>([]);

  React.useEffect(() => {
    if (!enabled) {
      setInbox(null);
      setVoiceIntakes([]);
      return;
    }
    const controller = new AbortController();
    const signal = controller.signal;
    fetchActionInbox(activeProjectId, signal)
      .then((data) => { if (!signal.aborted) setInbox(data); })
      .catch(() => { if (!signal.aborted) setInbox(null); });
    fetchVoiceIntakes(activeProjectId, 20, signal)
      .then((data) => {
        if (signal.aborted) return;
        setVoiceIntakes(Array.isArray(data.intakes) ? data.intakes : []);
      })
      .catch(() => { if (!signal.aborted) setVoiceIntakes([]); });
    return () => controller.abort();
  }, [activeProjectId, enabled, refreshToken, tick]);

  return { inbox, voiceIntakes };
}

function TasksSummaryStrip({
  pending,
  sessionTotal,
}: {
  pending: ActionPendingSummary;
  sessionTotal: string;
}) {
  return (
    <section data-testid="f3-tasks-summary" className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <div data-testid="f3-tasks-kpi-pending">
        <KpiCard
          label="待处理动作"
          value={pending.known ? String(pending.totalPending) : UNKNOWN}
          hint="求助 + 审批 + 工作树隔离"
          icon={<Inbox className="h-3.5 w-3.5" />}
        />
      </div>
      <div data-testid="f3-tasks-kpi-help">
        <KpiCard
          label="待答复求助"
          value={pending.known ? String(pending.openHelpCount) : UNKNOWN}
          hint="与侧栏徽标同源"
          icon={<MessageSquareMore className="h-3.5 w-3.5" />}
        />
      </div>
      <div data-testid="f3-tasks-kpi-approvals">
        <KpiCard
          label="待审批回合"
          value={pending.known ? String(pending.pendingApprovalCount) : UNKNOWN}
          hint="调度器待审批队列"
          icon={<CheckCircle2 className="h-3.5 w-3.5" />}
        />
      </div>
      <div data-testid="f3-tasks-kpi-sessions">
        <KpiCard
          label="会话总数"
          value={sessionTotal}
          hint="会话生命周期投影"
          icon={<Layers className="h-3.5 w-3.5" />}
        />
      </div>
    </section>
  );
}

function taskTabClass(active: boolean): string {
  return cn(
    'rounded-md border px-3 py-1 text-xs font-medium transition-colors',
    active
      ? 'border-accent/40 bg-accent/10 text-foreground'
      : 'border-transparent text-muted hover:bg-surface-muted hover:text-foreground',
  );
}

function TasksToolbar({
  activeTab,
  onTabChange,
  onRefresh,
}: {
  activeTab: TasksTab;
  onTabChange: (tab: TasksTab) => void;
  onRefresh: () => void;
}) {
  const inboxActive = activeTab === 'inbox';
  const sessionsActive = activeTab === 'sessions';
  return (
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div
        className="inline-flex rounded-lg border border-border-subtle bg-surface p-0.5 shadow-[0_1px_2px_rgba(15,23,42,0.03)]"
        role="tablist"
        aria-label="任务视图切换"
      >
        <button
          type="button"
          data-testid="f3-tab-inbox"
          aria-pressed={inboxActive}
          className={taskTabClass(inboxActive)}
          onClick={() => onTabChange('inbox')}
        >
          待办与审批
        </button>
        <button
          type="button"
          data-testid="f3-tab-sessions"
          aria-pressed={sessionsActive}
          className={taskTabClass(sessionsActive)}
          onClick={() => onTabChange('sessions')}
        >
          会话与回合
        </button>
      </div>
      <Button data-testid="f3-tasks-refresh" size="sm" variant="outline" onClick={onRefresh}>
        <RefreshCw className="h-3.5 w-3.5" />刷新
      </Button>
    </div>
  );
}

interface TasksWorkspaceProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  refreshToken?: number;
  activeTab: TasksTab;
  onTabChange: (tab: TasksTab) => void;
  onRefresh?: () => void;
}

function TasksWorkspace({
  snapshot,
  activeProjectId,
  refreshToken,
  activeTab,
  onTabChange,
  onRefresh,
}: TasksWorkspaceProps) {
  const [tick, setTick] = React.useState(0);
  const canAccessSensitive = isVerifiedNonViewerForProject(snapshot, activeProjectId);
  const pending = computeActionPendingSummary(snapshot);
  const { turnsData, grantsData, routingData } = useSafeTasksData(
    activeProjectId,
    refreshToken,
    tick,
  );
  const {
    sessionsData,
    loadingMoreSessions,
    hasMoreSessions,
    loadMoreSessions,
    ensureBucketLoaded,
  } = useSessionsPagination(activeProjectId, refreshToken, tick);
  const { inbox, voiceIntakes } = useSensitiveTasksData(
    activeProjectId,
    canAccessSensitive,
    refreshToken,
    tick,
  );
  const handleReload = React.useCallback(() => {
    setTick((value) => value + 1);
    onRefresh?.();
  }, [onRefresh]);
  const liveRevision = React.useMemo(
    () => resolveLiveRevision(routingData ?? {}, activeProjectId),
    [routingData, activeProjectId],
  );
  const total = sessionsData?.total;
  const sessionTotal = typeof total === 'number' && Number.isFinite(total) ? String(total) : UNKNOWN;
  const visibleInbox = canAccessSensitive ? inbox : null;
  const visibleIntakes = canAccessSensitive ? voiceIntakes : [];
  return (
    <div className="flex flex-col gap-4">
      <TasksSummaryStrip pending={pending} sessionTotal={sessionTotal} />
      <TasksToolbar activeTab={activeTab} onTabChange={onTabChange} onRefresh={handleReload} />
      {activeTab === 'inbox' ? (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]">
          <ActionInboxPanel
            snapshot={snapshot}
            activeProjectId={activeProjectId}
            canWrite={canAccessSensitive}
            canAccessSensitive={canAccessSensitive}
            inbox={visibleInbox}
            turnsData={turnsData}
            grantsData={grantsData}
            routingData={routingData}
            onReload={handleReload}
          />
          <DemandIntakeCard
            snapshot={snapshot}
            activeProjectId={activeProjectId}
            canWrite={canAccessSensitive}
            canAccessSensitive={canAccessSensitive}
            intakes={visibleIntakes}
            onReload={handleReload}
          />
        </div>
      ) : (
        <SessionsPanel
          activeProjectId={activeProjectId}
          canWrite={canAccessSensitive}
          sessionsData={sessionsData}
          turnsData={turnsData}
          liveRevision={liveRevision}
          loadingMoreSessions={loadingMoreSessions}
          hasMoreSessions={hasMoreSessions}
          onLoadMore={loadMoreSessions}
          onBucketChange={ensureBucketLoaded}
          onReload={handleReload}
        />
      )}
      <StageFeaturePanel
        snapshot={snapshot}
        activeProjectId={activeProjectId}
        routingData={routingData}
        canWrite={canAccessSensitive}
      />
    </div>
  );
}

export function TasksView({
  snapshot,
  activeProjectId,
  isLoading,
  error,
  refreshToken,
  initialTab,
  onRefresh,
}: TasksViewProps) {
  const [activeTab, setActiveTab] = React.useState<TasksTab>(initialTab ?? 'inbox');

  React.useEffect(() => {
    if (initialTab) setActiveTab(initialTab);
  }, [initialTab]);

  const snapshotForProject = snapshot && activeProjectId && snapshot.project_id
    && snapshot.project_id !== activeProjectId
    ? undefined
    : snapshot;
  const projectKey = activeProjectId ?? '';
  return (
    <ViewShell
      title="任务与会话"
      description="待办审批收件箱、快速需求录入与会话回合管理"
      activeProjectId={activeProjectId}
      snapshot={snapshotForProject}
      isLoading={isLoading}
      error={error}
    >
      {isExplicitViewer(snapshotForProject) && (
        <div
          data-testid="f3-viewer-readonly-banner"
          className="flex items-start gap-2 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2.5 text-xs text-muted"
        >
          <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" />
          <span>当前为只读观察视图：全部写操作与未脱敏接口已禁用，敏感字段由服务端脱敏。</span>
        </div>
      )}
      <TasksWorkspace
        key={projectKey}
        snapshot={snapshotForProject}
        activeProjectId={activeProjectId}
        refreshToken={refreshToken}
        activeTab={activeTab}
        onTabChange={setActiveTab}
        onRefresh={onRefresh}
      />
    </ViewShell>
  );
}
