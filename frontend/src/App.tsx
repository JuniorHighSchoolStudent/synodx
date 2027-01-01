import * as React from 'react';
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import {
  ApiError,
  fetchProjects,
  fetchSnapshot,
  refreshLoopbackSessionToken,
  type DashboardSnapshot,
  type RegisteredProject,
} from './lib/api';
import { readInitialProjectFromUrl, syncProjectToUrl, syncTraceSelectionToUrl } from './lib/routes';
import { connectCoopEventStream, type SseStatus } from './lib/sse';
import { applyTheme, getStoredTheme, toggleTheme, type Theme } from './lib/theme';
import { cn } from './lib/utils';
import type { ViewId } from './lib/views';
import { computeActionPendingSummary } from './lib/workbenchMetrics';
import { CommandPalette } from './components/layout/CommandPalette';
import { Sidebar } from './components/layout/Sidebar';
import { Topbar } from './components/layout/Topbar';
import { TooltipProvider } from './components/ui/tooltip';
import { FlowView } from './views/FlowView';
import { SettingsView } from './views/SettingsView';
import { TasksView } from './views/TasksView';
import { WorkbenchView } from './views/WorkbenchView';

function describeError(error: unknown): string | null {
  if (!error) return null;
  if (error instanceof ApiError) return `${error.message}（${error.status} / ${error.code}）`;
  return error instanceof Error ? error.message : '未知错误';
}

interface AppState {
  activeView: ViewId;
  setActiveView: React.Dispatch<React.SetStateAction<ViewId>>;
  sidebarCollapsed: boolean;
  setSidebarCollapsed: React.Dispatch<React.SetStateAction<boolean>>;
  mobileOpen: boolean;
  setMobileOpen: React.Dispatch<React.SetStateAction<boolean>>;
  commandOpen: boolean;
  setCommandOpen: React.Dispatch<React.SetStateAction<boolean>>;
  theme: Theme;
  toggleTheme: () => void;
  projects: RegisteredProject[];
  snapshot?: DashboardSnapshot;
  projectId?: string;
  snapshotEpoch: number;
  setProjectId: React.Dispatch<React.SetStateAction<string | undefined>>;
  isLoading: boolean;
  error: string | null;
}

function snapshotMatchesProject(
  snapshot: DashboardSnapshot | undefined,
  activeProjectId?: string,
): boolean {
  if (!snapshot) return false;
  const snapId = typeof snapshot.project_id === 'string' ? snapshot.project_id.trim() : '';
  if (!snapId) return false;
  const projectId = typeof activeProjectId === 'string' ? activeProjectId.trim() : '';
  if (!projectId) return true;
  return snapId === projectId;
}

function snapshotQueryKey(activeProjectId: string | undefined, snapshotEpoch: number): readonly unknown[] {
  return ['snapshot', activeProjectId ?? '__default__', snapshotEpoch];
}

function useAppState(): AppState {
  const [activeView, setActiveView] = React.useState<ViewId>('workbench');
  const [sidebarCollapsed, setSidebarCollapsed] = React.useState(false);
  const [mobileOpen, setMobileOpen] = React.useState(false);
  const [commandOpen, setCommandOpen] = React.useState(false);
  const [theme, setTheme] = React.useState<Theme>(() => getStoredTheme());
  const [projectId, setProjectIdState] = React.useState<string | undefined>(
    () => readInitialProjectFromUrl(),
  );
  const [snapshotEpoch, setSnapshotEpoch] = React.useState(0);
  const projectIdRef = React.useRef<string | undefined>(projectId);
  const setProjectId = React.useCallback<React.Dispatch<React.SetStateAction<string | undefined>>>(
    (action) => {
      const previous = projectIdRef.current;
      const next = typeof action === 'function' ? action(previous) : action;
      if ((previous ?? '__default__') !== (next ?? '__default__')) {
        projectIdRef.current = next;
        setSnapshotEpoch((value) => value + 1);
      }
      setProjectIdState(next);
    },
    [],
  );

  React.useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setCommandOpen((open) => !open);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const projectsQuery = useQuery({ queryKey: ['projects'], queryFn: fetchProjects, staleTime: 60_000, retry: 1 });
  const snapshotQuery = useQuery({
    queryKey: snapshotQueryKey(projectId, snapshotEpoch),
    queryFn: () => fetchSnapshot(projectId),
    staleTime: 0,
    gcTime: 0,
    retry: 1,
  });
  const snapshot = snapshotQuery.isSuccess && snapshotMatchesProject(snapshotQuery.data, projectId)
    ? snapshotQuery.data
    : undefined;

  return {
    activeView, setActiveView, sidebarCollapsed, setSidebarCollapsed, mobileOpen, setMobileOpen,
    commandOpen, setCommandOpen, theme, toggleTheme: () => setTheme((prev) => toggleTheme(prev)),
    projects: projectsQuery.data?.projects ?? [], snapshot, projectId, snapshotEpoch, setProjectId,
    isLoading: snapshotQuery.isPending, error: describeError(snapshotQuery.error),
  };
}

function useSnapshotStream(
  projectId: string | undefined,
  snapshotEpoch: number,
  queryClient: QueryClient,
  onRefreshTick: () => void,
): { sseStatus: SseStatus; refreshSnapshot: () => Promise<void> } {
  const [sseStatus, setSseStatus] = React.useState<SseStatus>('connecting');
  const refreshSeqRef = React.useRef(0);
  const queryKey = React.useMemo(
    () => snapshotQueryKey(projectId, snapshotEpoch),
    [projectId, snapshotEpoch],
  );

  const applySnapshot = React.useCallback((next: DashboardSnapshot) => {
    if (!snapshotMatchesProject(next, projectId)) return;
    refreshSeqRef.current += 1;
    queryClient.setQueryData(queryKey, next);
  }, [projectId, queryKey, queryClient]);

  const refreshSnapshot = React.useCallback(async () => {
    const seq = ++refreshSeqRef.current;
    try {
      const next = await fetchSnapshot(projectId);
      if (seq !== refreshSeqRef.current) return;
      if (!snapshotMatchesProject(next, projectId)) return;
      queryClient.setQueryData(queryKey, next);
    } catch {
      if (seq !== refreshSeqRef.current) return;
      await queryClient.invalidateQueries({ queryKey });
    }
  }, [projectId, queryKey, queryClient]);

  const lastResyncAtRef = React.useRef(0);
  const trailingResyncTimerRef = React.useRef<number | null>(null);

  const scheduleResync = React.useCallback((snapshot?: DashboardSnapshot) => {
    if (snapshot && typeof snapshot === 'object') {
      applySnapshot(snapshot);
    }
    const run = () => {
      lastResyncAtRef.current = Date.now();
      void refreshLoopbackSessionToken();
      onRefreshTick();
      void refreshSnapshot();
    };
    const elapsed = Date.now() - lastResyncAtRef.current;
    if (elapsed >= 1000) {
      if (trailingResyncTimerRef.current !== null) {
        window.clearTimeout(trailingResyncTimerRef.current);
        trailingResyncTimerRef.current = null;
      }
      run();
      return;
    }
    if (trailingResyncTimerRef.current === null) {
      trailingResyncTimerRef.current = window.setTimeout(() => {
        trailingResyncTimerRef.current = null;
        run();
      }, 1000 - elapsed);
    }
  }, [applySnapshot, onRefreshTick, refreshSnapshot]);

  React.useEffect(() => {
    const stream = connectCoopEventStream({
      projectId,
      onStatusChange: setSseStatus,
      onSnapshot: applySnapshot,
      onDelta: () => { onRefreshTick(); void refreshSnapshot(); },
      onTelemetryUpdated: () => { onRefreshTick(); void refreshSnapshot(); },
      onResyncRequired: (payload) => {
        scheduleResync(payload.snapshot);
      },
      onReconnectCaughtUp: () => {
        scheduleResync();
      },
    });
    return () => {
      if (trailingResyncTimerRef.current !== null) {
        window.clearTimeout(trailingResyncTimerRef.current);
        trailingResyncTimerRef.current = null;
      }
      stream.stop();
    };
  }, [projectId, applySnapshot, refreshSnapshot, onRefreshTick, scheduleResync]);

  return { sseStatus, refreshSnapshot };
}

export interface FlowTarget {
  taskKey: string;
  runVersion: string;
}

export type TasksInitialTab = 'inbox' | 'sessions';

interface ActiveViewContentProps {
  activeView: ViewId;
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  isLoading: boolean;
  error: string | null;
  refreshToken: number;
  onRefresh: () => void;
  onProjectsChanged: () => void;
  pendingFlowTarget: FlowTarget | null;
  onConsumeFlowTarget: () => void;
  onOpenTasks: (tab: TasksInitialTab) => void;
  onOpenFlowTask: (taskKey: string, runVersion: string) => void;
  onOpenFlowPanorama: () => void;
  tasksInitialTab: TasksInitialTab;
}

function ActiveViewContent({
  activeView,
  snapshot,
  activeProjectId,
  isLoading,
  error,
  refreshToken,
  onRefresh,
  onProjectsChanged,
  pendingFlowTarget,
  onConsumeFlowTarget,
  onOpenTasks,
  onOpenFlowTask,
  onOpenFlowPanorama,
  tasksInitialTab,
}: ActiveViewContentProps) {
  if (activeView === 'workbench') {
    return (
      <WorkbenchView
        snapshot={snapshot}
        activeProjectId={activeProjectId}
        isLoading={isLoading}
        error={error}
        refreshToken={refreshToken}
        onRefresh={onRefresh}
        onOpenTasks={onOpenTasks}
        onOpenFlowTask={onOpenFlowTask}
        onOpenFlowPanorama={onOpenFlowPanorama}
      />
    );
  }
  if (activeView === 'flow') {
    return (
      <FlowView
        snapshot={snapshot}
        activeProjectId={activeProjectId}
        isLoading={isLoading}
        error={error}
        refreshToken={refreshToken}
        pendingFlowTarget={pendingFlowTarget}
        onConsumeFlowTarget={onConsumeFlowTarget}
      />
    );
  }
  if (activeView === 'tasks') {
    return (
      <TasksView
        snapshot={snapshot}
        activeProjectId={activeProjectId}
        isLoading={isLoading}
        error={error}
        refreshToken={refreshToken}
        initialTab={tasksInitialTab}
        onRefresh={onRefresh}
      />
    );
  }
  return (
    <SettingsView
      snapshot={snapshot}
      activeProjectId={activeProjectId}
      isLoading={isLoading}
      error={error}
      refreshToken={refreshToken}
      onRefresh={onRefresh}
      onProjectsChanged={onProjectsChanged}
    />
  );
}

interface WorkbenchNavigation {
  pendingFlowTarget: FlowTarget | null;
  tasksInitialTab: TasksInitialTab;
  handleOpenTasks: (tab: TasksInitialTab) => void;
  handleOpenFlowTask: (taskKey: string, runVersion: string) => void;
  handleOpenFlowPanorama: () => void;
  handleConsumeFlowTarget: () => void;
  resetNavigation: () => void;
}

function useWorkbenchNavigation(
  setActiveView: React.Dispatch<React.SetStateAction<ViewId>>,
  projectScopeKey?: string,
): WorkbenchNavigation {
  const [pendingFlowTarget, setPendingFlowTarget] = React.useState<FlowTarget | null>(null);
  const [tasksInitialTab, setTasksInitialTab] = React.useState<TasksInitialTab>('inbox');
  const resetNavigation = React.useCallback(() => {
    setPendingFlowTarget(null);
    setTasksInitialTab('inbox');
  }, []);

  React.useEffect(() => {
    resetNavigation();
  }, [projectScopeKey, resetNavigation]);

  const handleOpenTasks = React.useCallback((tab: TasksInitialTab) => {
    setTasksInitialTab(tab);
    setActiveView('tasks');
  }, [setActiveView]);
  const handleOpenFlowTask = React.useCallback((taskKey: string, runVersion: string) => {
    if (!taskKey || !runVersion) return;
    setPendingFlowTarget({ taskKey, runVersion });
    setActiveView('flow');
  }, [setActiveView]);
  const handleOpenFlowPanorama = React.useCallback(() => {
    setPendingFlowTarget(null);
    syncTraceSelectionToUrl({});
    setActiveView('flow');
  }, [setActiveView]);
  const handleConsumeFlowTarget = React.useCallback(() => setPendingFlowTarget(null), []);
  return {
    pendingFlowTarget,
    tasksInitialTab,
    handleOpenTasks,
    handleOpenFlowTask,
    handleOpenFlowPanorama,
    handleConsumeFlowTarget,
    resetNavigation,
  };
}

export default function App() {
  const queryClient = useQueryClient();
  const state = useAppState();
  const setActiveView = state.setActiveView;
  const [refreshToken, setRefreshToken] = React.useState(0);
  const handleRefreshTick = React.useCallback(() => setRefreshToken((value) => value + 1), []);
  const { sseStatus, refreshSnapshot } = useSnapshotStream(
    state.projectId,
    state.snapshotEpoch,
    queryClient,
    handleRefreshTick,
  );
  const effectiveProjectId = state.projectId ?? state.snapshot?.project_id;
  React.useEffect(() => {
    document.title = `${effectiveProjectId || 'synodx'} · SynodX`;
  }, [effectiveProjectId]);
  const navigation = useWorkbenchNavigation(setActiveView, effectiveProjectId);
  const pendingSummary = React.useMemo(
    () => computeActionPendingSummary(state.snapshot),
    [state.snapshot],
  );

  const handleProjectChange = (nextProjectId: string) => {
    navigation.resetNavigation();
    state.setProjectId(nextProjectId || undefined);
    if (nextProjectId) syncProjectToUrl(nextProjectId);
  };
  const handleRefresh = React.useCallback(() => {
    setRefreshToken((value) => value + 1);
    void refreshSnapshot();
  }, [refreshSnapshot]);
  const handleProjectsChanged = React.useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['projects'] });
  }, [queryClient]);
  const pendingTasksCount = pendingSummary.known ? pendingSummary.totalPending : null;

  return (
    <TooltipProvider delayDuration={200}>
      <div className="min-h-screen bg-background text-foreground">
        <Topbar
          projects={state.projects}
          activeProjectId={effectiveProjectId}
          sseStatus={sseStatus}
          snapshot={state.snapshot}
          theme={state.theme}
          onProjectChange={handleProjectChange}
          onToggleTheme={state.toggleTheme}
          onOpenCommandPalette={() => state.setCommandOpen(true)}
          onOpenMobileNav={() => state.setMobileOpen(true)}
          onOpenSettings={() => setActiveView('settings')}
        />
        <Sidebar
          activeView={state.activeView}
          onSelectView={setActiveView}
          collapsed={state.sidebarCollapsed}
          onToggleCollapse={() => state.setSidebarCollapsed((value) => !value)}
          mobileOpen={state.mobileOpen}
          onMobileOpenChange={state.setMobileOpen}
          pendingTasksCount={pendingTasksCount}
        />
        <main className={cn('pt-[52px] transition-[margin]', state.sidebarCollapsed ? 'md:ml-14' : 'md:ml-56')}>
          <ActiveViewContent
            activeView={state.activeView}
            snapshot={state.snapshot}
            activeProjectId={effectiveProjectId}
            isLoading={state.isLoading}
            error={state.error}
            refreshToken={refreshToken}
            onRefresh={handleRefresh}
            onProjectsChanged={handleProjectsChanged}
            pendingFlowTarget={navigation.pendingFlowTarget}
            onConsumeFlowTarget={navigation.handleConsumeFlowTarget}
            onOpenTasks={navigation.handleOpenTasks}
            onOpenFlowTask={navigation.handleOpenFlowTask}
            onOpenFlowPanorama={navigation.handleOpenFlowPanorama}
            tasksInitialTab={navigation.tasksInitialTab}
          />
        </main>
        <CommandPalette
          open={state.commandOpen}
          onOpenChange={state.setCommandOpen}
          projects={state.projects}
          activeProjectId={effectiveProjectId}
          theme={state.theme}
          onSelectView={state.setActiveView}
          onSelectProject={handleProjectChange}
          onToggleTheme={state.toggleTheme}
          onRefreshSnapshot={handleRefresh}
        />
      </div>
    </TooltipProvider>
  );
}
