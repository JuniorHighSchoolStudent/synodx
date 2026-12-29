import * as React from 'react';
import { Pause, Play, Send } from 'lucide-react';
import { ApiError, type DashboardSnapshot } from '../../lib/api';
import { cn, UNKNOWN } from '../../lib/utils';
import {
  createIdempotencyKey,
  dispatchStateLabel,
  dispatchStateOf,
  isObserveOnlyProject,
  isVerifiedNonViewerForProject,
  readInboxRevision,
} from '../../lib/workbenchMetrics';
import {
  createTurn,
  dispatchSchedulerTurn,
  fetchSchedulerRouting,
  submitOwnerIntent,
  type SchedulerRoutingProjectRow,
  type SchedulerRoutingResponse,
  type TurnMode,
} from '../../lib/workbenchApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import { FORM_CONTROL_CLASS, FORM_TEXTAREA_CLASS } from '../ui/form-primitives';

interface ActionStatus {
  tone: 'ok' | 'error';
  text: string;
}

function isValidLiveRevision(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{40}$/.test(value);
}

function routingRows(payload: SchedulerRoutingResponse): SchedulerRoutingProjectRow[] {
  if (Array.isArray(payload.projects)) return payload.projects;
  if (Array.isArray(payload.projects_summary)) return payload.projects_summary;
  return [];
}

export function resolveLiveRevision(
  payload: SchedulerRoutingResponse,
  activeProjectId?: string,
): string | null {
  if (payload.viewer_redacted === true) return null;
  if (activeProjectId && payload.project_id && payload.project_id !== activeProjectId) return null;
  const rows = routingRows(payload);
  const targetId = activeProjectId || payload.project_id;
  const exact = targetId ? rows.find((row) => row.project_id === targetId) : undefined;
  const fallback = rows.length === 1 && !rows[0].project_id ? rows[0] : undefined;
  const row = exact ?? fallback;
  if (!row) return null;
  return isValidLiveRevision(row.live_revision) ? row.live_revision : null;
}

type LiveRevisionStatus = 'loading' | 'resolved' | 'error';

interface LiveRevisionState {
  projectKey: string;
  status: LiveRevisionStatus;
  revision: string | null;
}

interface LiveRevisionResult {
  status: LiveRevisionStatus;
  revision: string | null;
}

function useLiveRevision(activeProjectId?: string, refreshToken?: number): LiveRevisionResult {
  const projectKey = activeProjectId ?? '';
  const [state, setState] = React.useState<LiveRevisionState>({
    projectKey,
    status: 'loading',
    revision: null,
  });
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
    setState((prev) => (
      prev.projectKey === projectKey
        ? prev
        : { projectKey, status: 'loading', revision: null }
    ));
    fetchSchedulerRouting(activeProjectId, controller.signal)
      .then((payload) => {
        if (controller.signal.aborted) return;
        setState({
          projectKey,
          status: 'resolved',
          revision: resolveLiveRevision(payload, activeProjectId),
        });
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setState({ projectKey, status: 'error', revision: null });
      })
      .finally(() => {
        if (abortRef.current !== controller) return;
        inFlightProjectRef.current = null;
        if (!controller.signal.aborted && pendingRefetchRef.current) {
          pendingRefetchRef.current = false;
          runFetch();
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

  if (state.projectKey !== projectKey) {
    return { status: 'loading', revision: null };
  }
  return { status: state.status, revision: state.revision };
}

function describeActionError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 409 && error.code === 'inbox_revision_conflict') {
      return '收件箱版本冲突（409 inbox_revision_conflict），已刷新快照，请确认后重试';
    }
    return `${error.message}（${error.status} / ${error.code}）`;
  }
  return error instanceof Error ? error.message : '请求失败';
}

function StatusLine({ testId, status }: { testId: string; status: ActionStatus | null }) {
  return (
    <div
      data-testid={testId}
      role="status"
      aria-live="polite"
      className={cn(
        'min-h-[16px] break-words text-[11px]',
        status?.tone === 'error' ? 'text-danger' : (status ? 'text-success' : 'text-muted'),
      )}
    >
      {status?.text ?? ''}
    </div>
  );
}

interface DispatchControlSectionProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  onRefresh: () => void;
}

function DispatchControlSection({
  snapshot,
  activeProjectId,
  onRefresh,
}: DispatchControlSectionProps) {
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const dispatchState = dispatchStateOf(snapshot);
  const inboxRevision = readInboxRevision(snapshot);
  const verified = isVerifiedNonViewerForProject(snapshot, activeProjectId);
  const nextAction = dispatchState === 'active' ? 'pause' : 'resume';
  const disabled = !verified || inboxRevision === null || submitting;
  const disabledHint = !verified
    ? '当前快照未确认可写身份或仍在加载，已按失败即关闭禁用'
    : inboxRevision === null
      ? '缺少收件箱版本（inbox_revision），已禁用写入'
      : null;

  const handleToggle = async () => {
    if (disabled || inboxRevision === null) return;
    setSubmitting(true);
    setStatus(null);
    try {
      const result = await submitOwnerIntent({
        intent_type: 'set_dispatch_control',
        idempotency_key: createIdempotencyKey('dispatch-control'),
        expected_revision: inboxRevision,
        project_id: activeProjectId,
        payload: {
          action: nextAction,
          reason: nextAction === 'pause' ? '工作台暂停派发' : '工作台恢复派发',
        },
      }, activeProjectId);
      const label = nextAction === 'pause' ? '暂停派发' : '恢复派发';
      const revision = typeof result.inbox_revision === 'number' ? `，收件箱版本 ${result.inbox_revision}` : '';
      setStatus({ tone: 'ok', text: `已提交${label}${revision}` });
      onRefresh();
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) onRefresh();
      setStatus({ tone: 'error', text: describeActionError(error) });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-xs font-medium">
            <span>派发控制</span>
            <Badge variant={dispatchState === 'active' ? 'success' : 'outline'}>
              {dispatchStateLabel(snapshot)}
            </Badge>
          </div>
          <p className="mt-0.5 text-[11px] text-muted">
            基于快照中的收件箱版本提交暂停或恢复派发意图
          </p>
        </div>
        <Button
          data-testid="f3-dispatch-toggle-btn"
          variant={nextAction === 'pause' ? 'outline' : 'default'}
          size="sm"
          disabled={disabled}
          title={disabledHint ?? undefined}
          onClick={() => void handleToggle()}
        >
          {nextAction === 'pause' ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
          {submitting ? '提交中…' : (nextAction === 'pause' ? '暂停派发' : '恢复派发')}
        </Button>
      </div>
      {disabledHint && <p className="text-[11px] text-muted">{disabledHint}</p>}
      <StatusLine testId="f3-dispatch-control-status" status={status} />
    </div>
  );
}

function useQuickDispatch(
  snapshot: DashboardSnapshot | undefined,
  activeProjectId: string | undefined,
  refreshToken: number | undefined,
  onRefresh: () => void,
) {
  const [prompt, setPrompt] = React.useState('');
  const [mode, setMode] = React.useState<TurnMode>('ask');
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const live = useLiveRevision(activeProjectId, refreshToken);
  const liveStatus = live.status;
  const liveRevision = live.revision;
  const observeOnly = isObserveOnlyProject(snapshot);
  const verified = isVerifiedNonViewerForProject(snapshot, activeProjectId);
  const workAllowed = !observeOnly && liveStatus === 'resolved' && liveRevision !== null;
  const fallbackToAskOnly = liveStatus === 'resolved' && liveRevision === null;

  React.useEffect(() => {
    if (!workAllowed && mode === 'work') setMode('ask');
  }, [workAllowed, mode]);

  const canSubmit = verified
    && prompt.trim().length > 0
    && !submitting
    && liveStatus === 'resolved'
    && (mode === 'ask' || workAllowed);

  const handleSubmit = async () => {
    const trimmed = prompt.trim();
    if (!canSubmit || !trimmed || liveStatus !== 'resolved') return;
    setSubmitting(true);
    setStatus(null);
    try {
      let turnId: string | undefined;
      if (liveRevision) {
        const response = await dispatchSchedulerTurn({
          prompt: trimmed,
          idempotency_key: createIdempotencyKey('quick-dispatch'),
          expected_revision: liveRevision,
          mode,
          project_id: activeProjectId,
        }, activeProjectId);
        turnId = response.turn?.turn_id;
      } else {
        const response = await createTurn({
          prompt: trimmed,
          mode: 'ask',
          project_id: activeProjectId,
        }, activeProjectId);
        turnId = response.turn?.turn_id;
      }
      const displayId = typeof turnId === 'string' && turnId ? turnId : UNKNOWN;
      setStatus({ tone: 'ok', text: `已入队回合 ${displayId}` });
      setPrompt('');
      onRefresh();
    } catch (error) {
      setStatus({ tone: 'error', text: describeActionError(error) });
    } finally {
      setSubmitting(false);
    }
  };

  return {
    prompt, setPrompt, mode, setMode, submitting, status, liveStatus, liveRevision,
    observeOnly, verified, fallbackToAskOnly, workAllowed, canSubmit, handleSubmit,
  };
}

interface QuickDispatchFormProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  refreshToken?: number;
  onRefresh: () => void;
}

function QuickDispatchForm({
  snapshot,
  activeProjectId,
  refreshToken,
  onRefresh,
}: QuickDispatchFormProps) {
  const form = useQuickDispatch(snapshot, activeProjectId, refreshToken, onRefresh);
  const submitHint = form.liveStatus === 'loading'
    ? '正在核验项目实时版本，请稍候…'
    : form.liveStatus === 'error'
      ? '获取实时版本失败，暂不可派发，请刷新重试'
      : !form.verified
        ? '当前未确认可写身份，已禁用提交'
        : form.fallbackToAskOnly
          ? '项目暂无有效提交版本，已禁用隔离执行，仅允许只读分析'
          : null;
  const workOptionLabel = form.observeOnly
    ? '隔离执行（只读观察项目不可用）'
    : form.liveStatus === 'loading'
      ? '隔离执行（实时版本核验中，不可用）'
      : form.liveStatus === 'error'
        ? '隔离执行（实时版本核验失败，不可用）'
        : form.fallbackToAskOnly
          ? '隔离执行（项目暂无有效提交版本，不可用）'
          : '隔离执行';
  const versionLabel = form.liveStatus === 'loading'
    ? '正在核验实时版本…'
    : form.liveStatus === 'error'
      ? '实时版本核验失败'
      : form.liveRevision
        ? `实时版本 ${form.liveRevision.slice(0, 8)}`
        : '项目暂无有效提交版本，仅允许只读分析';
  return (
    <form
      data-testid="f3-quick-dispatch-form"
      className="flex flex-col gap-2"
      onSubmit={(event) => {
        event.preventDefault();
        void form.handleSubmit();
      }}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium">快速派发需求</span>
        <span className="truncate text-[10px] text-muted">{versionLabel}</span>
      </div>
      <textarea
        data-testid="f3-quick-prompt-input"
        value={form.prompt}
        onChange={(event) => form.setPrompt(event.target.value)}
        rows={3}
        placeholder="描述要分析或执行的需求…"
        className={FORM_TEXTAREA_CLASS}
      />
      <div className="flex flex-wrap items-center gap-2">
        <select
          data-testid="f3-quick-mode-select"
          value={form.mode}
          onChange={(event) => {
            const next = event.target.value === 'work' ? 'work' : 'ask';
            form.setMode(next === 'work' && !form.workAllowed ? 'ask' : next);
          }}
          className={`${FORM_CONTROL_CLASS} w-auto min-w-[148px] flex-1`}
        >
          <option value="ask">只读分析</option>
          <option value="work" disabled={!form.workAllowed}>
            {workOptionLabel}
          </option>
        </select>
        <Button
          data-testid="f3-quick-dispatch-submit"
          type="submit"
          size="sm"
          disabled={!form.canSubmit}
          title={submitHint ?? undefined}
        >
          <Send className="h-3.5 w-3.5" />
          {form.submitting ? '派发中…' : '提交派发'}
        </Button>
      </div>
      {submitHint && <p className="text-[11px] text-muted">{submitHint}</p>}
      <StatusLine testId="f3-quick-dispatch-status" status={form.status} />
    </form>
  );
}

export interface WorkbenchQuickControlCardProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  refreshToken?: number;
  onRefresh: () => void;
}

export function WorkbenchQuickControlCard({
  snapshot,
  activeProjectId,
  refreshToken,
  onRefresh,
}: WorkbenchQuickControlCardProps) {
  return (
    <Card data-testid="f3-quick-control-card">
      <CardHeader>
        <CardTitle>运行控制与快速派发</CardTitle>
        <CardDescription>暂停/恢复派发，或直接发起只读分析/隔离执行回合</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <DispatchControlSection
          snapshot={snapshot}
          activeProjectId={activeProjectId}
          onRefresh={onRefresh}
        />
        <div className="border-t border-border-subtle pt-3">
          <QuickDispatchForm
            snapshot={snapshot}
            activeProjectId={activeProjectId}
            refreshToken={refreshToken}
            onRefresh={onRefresh}
          />
        </div>
      </CardContent>
    </Card>
  );
}
