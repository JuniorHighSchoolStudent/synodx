import * as React from 'react';
import { ChevronDown, ChevronRight, ClipboardList, Pause, Play, Send } from 'lucide-react';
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
  fetchSchedulerFeature,
  fetchSchedulerRouting,
  sendSchedulerFeatureCommand,
  submitOwnerIntent,
  type SchedulerFeatureAction,
  type SchedulerFeatureCommandBody,
  buildFeatureCommandId,
  featureReadOutcome,
  featureActionAllowed,
  type StageFeatureState,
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

const STAGE_TASK_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const STAGE_PLAN_SHA_RE = /^[0-9a-f]{64}$/;

interface StageContext {
  key: string;
  projectId: string;
  actorId: string;
}

function stageStateVariant(value: unknown): 'success' | 'accent' | 'warning' | 'outline' | 'danger' {
  if (value === 'active') return 'success';
  if (value === 'plan_bound') return 'accent';
  if (value === 'paused' || value === 'acceptance_requested') return 'warning';
  return 'outline';
}

function resolveStageContext(
  snapshot: DashboardSnapshot | undefined,
  activeProjectId: string | undefined,
  routingData: SchedulerRoutingResponse | null,
  canWrite: boolean,
): StageContext | null {
  if (!canWrite || !isVerifiedNonViewerForProject(snapshot, activeProjectId)) return null;
  const projectId = typeof activeProjectId === 'string' ? activeProjectId.trim() : '';
  if (!projectId || !routingData || routingData.viewer_redacted === true) return null;
  if (routingData.actor_verifiable !== true || routingData.is_owner === false) return null;
  const routingRole = typeof routingData.role === 'string'
    ? routingData.role.trim().toLowerCase()
    : (typeof routingData.actor_role === 'string' ? routingData.actor_role.trim().toLowerCase() : '');
  if (routingRole && routingRole !== 'owner') return null;
  if (snapshot?.is_owner === false) return null;
  const snapshotRole = typeof snapshot?.role === 'string' ? snapshot.role.trim().toLowerCase() : '';
  if (snapshotRole && snapshotRole !== 'owner') return null;
  const actorId = typeof routingData.actor_id === 'string' ? routingData.actor_id.trim() : '';
  const routingProjectId = typeof routingData.project_id === 'string' ? routingData.project_id.trim() : '';
  if (!actorId || routingProjectId !== projectId) return null;
  return { key: `${projectId}|${actorId}`, projectId, actorId };
}

interface StageFeaturePanelProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  routingData: SchedulerRoutingResponse | null;
  canWrite: boolean;
}

const STAGE_LABELS: Record<string, string> = {
  active: '进行中', paused: '已登记暂停', plan_bound: '已绑定，待核验', acceptance_requested: '等待验收',
};
const EVENT_LABELS: Record<string, string> = {
  create: '创建任务', bind_plan: '绑定父方案', pause: '登记暂停', resume: '登记恢复', request_acceptance: '提交验收申请',
};

function stageMessage(err: unknown): string {
  if (err instanceof ApiError && err.status === 403) return '请使用项目所有者身份访问。';
  if (err instanceof ApiError && err.status === 409) return '项目或身份已变化，请刷新后重新查询。';
  return '未能确认最新结果，请先重新查询。';
}

function useFeatureSession(context: StageContext) {
  const [input, setInput] = React.useState('');
  const [feature, setFeature] = React.useState<StageFeatureState | null>(null);
  const [notice, setNotice] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const request = React.useRef<AbortController | null>(null);
  const taskId = input.trim();
  React.useEffect(() => () => request.current?.abort(), []);

  const changeTask = (value: string) => {
    request.current?.abort();
    request.current = null;
    setBusy(false);
    setInput(value);
    setFeature(null);
    setNotice('');
  };

  const run = async (action?: SchedulerFeatureAction, digest = '') => {
    if (request.current || !STAGE_TASK_ID_RE.test(taskId)) return;
    if (action && (!feature || !featureActionAllowed(feature, action))) return;
    if (action === 'bind_plan' && !STAGE_PLAN_SHA_RE.test(digest)) return;
    const ctl = new AbortController();
    request.current = ctl;
    setBusy(true);
    setNotice('');
    const previous = feature?.revision ?? 0;
    let error = '';
    let expected = previous;
    try {
      if (action) {
        const payload = action === 'bind_plan' ? { plan_id: taskId, plan_sha256: digest } : {};
        const command: SchedulerFeatureCommandBody = {
          expected_actor_id: context.actorId, project_id: context.projectId, task_id: taskId,
          command_id: buildFeatureCommandId(context.projectId, taskId, previous, action, payload),
          expected_revision: previous, action, payload,
        };
        const reply = await sendSchedulerFeatureCommand(command, context.projectId, ctl.signal);
        if (ctl.signal.aborted) return;
        if (reply.ok === true && reply.revision === previous + 1) expected = reply.revision;
        else error = reply.code === 'feature_revision_conflict'
          ? '其他窗口已更新此任务。已重新读取，请确认后操作。'
          : '未确认命令成功，请核对最新状态。';
      }
      const result = await fetchSchedulerFeature(context.projectId, taskId, previous, ctl.signal);
      if (ctl.signal.aborted) return;
      const next = featureReadOutcome(result, taskId, feature?.events ?? [], previous > 0);
      if (!next.state || next.state.revision < expected) {
        setFeature(null);
        setNotice(next.error ?? '版本回读不一致，请重新查询。');
        return;
      }
      setFeature(next.state);
      setNotice(error);
    } catch (err) {
      if (!ctl.signal.aborted) {
        setFeature(null);
        setNotice(stageMessage(err));
      }
    } finally {
      if (request.current === ctl) {
        request.current = null;
        setBusy(false);
      }
    }
  };
  return { input, changeTask, taskId, feature, notice, busy, run };
}

type StageSession = ReturnType<typeof useFeatureSession>;

function StagePlan({ session }: { session: StageSession }) {
  const { busy, feature, run } = session;
  const [digest, setDigest] = React.useState('');
  const pinned = feature?.snapshot?.plan?.plan_sha256;
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <h4 className="text-sm font-semibold">方案绑定</h4>
      {pinned ? (
        <code className="break-all rounded-md bg-surface-muted px-2 py-1.5 text-xs">{pinned}</code>
      ) : (
        <div className="flex flex-wrap gap-2">
          <input className={cn(FORM_CONTROL_CLASS, 'min-w-0 flex-1 basis-40 font-mono text-xs')}
            data-testid="f3-feature-plan-sha-input" aria-label="父方案 SHA-256 摘要"
            placeholder="父方案 SHA-256 摘要" autoComplete="off" spellCheck={false}
            disabled={busy || !featureActionAllowed(feature, 'bind_plan')}
            value={digest} onChange={e => setDigest(e.target.value.trim().toLowerCase())} />
          <Button variant="outline" size="sm" data-testid="f3-feature-bind-btn"
            disabled={busy || !featureActionAllowed(feature, 'bind_plan') || !STAGE_PLAN_SHA_RE.test(digest)}
            onClick={() => void run('bind_plan', digest)}>绑定</Button>
        </div>
      )}
      <p className="text-xs leading-5 text-muted">父方案与任务使用同一 ID。派发前由 Scheduler 核验批准范围。</p>
    </div>
  );
}

function StageControls({ session }: { session: StageSession }) {
  const { busy, feature, run } = session;
  const paused = feature?.snapshot?.state === 'paused';
  const action = paused ? 'resume' : 'pause';
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <h4 className="text-sm font-semibold">执行控制</h4>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="outline" disabled={busy || !featureActionAllowed(feature, action)}
          data-testid={paused ? 'f3-feature-resume-btn' : 'f3-feature-pause-btn'}
          onClick={() => void run(action)}>
          {paused ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
          {paused ? '请求恢复' : '请求暂停'}
        </Button>
        <Button size="sm" variant="outline" data-testid="f3-feature-request-acceptance-btn"
          disabled={busy || !featureActionAllowed(feature, 'request_acceptance')}
          onClick={() => void run('request_acceptance')}>申请验收</Button>
      </div>
      <p className="text-xs leading-5 text-muted">暂停只登记请求，正在执行的进程会继续运行。验收申请需另行核验。</p>
    </div>
  );
}

function StageContent({ context }: { context: StageContext }) {
  const session = useFeatureSession(context);
  const { input, changeTask, taskId, busy, feature, notice, run } = session;
  const panelClass = 'min-w-0 rounded-lg border border-border-subtle p-3';
  return (
    <div data-testid="f3-feature-content" className="flex flex-col gap-3">
      <form data-testid="f3-feature-query-form" className="flex flex-wrap gap-2"
        onSubmit={e => { e.preventDefault(); void run(); }}>
        <input className={cn(FORM_CONTROL_CLASS, 'min-w-0 flex-1 basis-48 font-mono text-sm')}
          data-testid="f3-feature-task-id-input" aria-label="任务 ID" spellCheck={false}
          placeholder="输入任务 ID" value={input} onChange={e => changeTask(e.target.value)} />
        <Button type="submit" size="sm" data-testid="f3-feature-query-btn"
          disabled={busy || !STAGE_TASK_ID_RE.test(taskId)}>{busy ? '处理中…' : '查询任务'}</Button>
      </form>
      <div role="status" aria-live="polite" data-testid="f3-feature-status" className="break-words text-xs text-muted">
        {notice || (taskId && !STAGE_TASK_ID_RE.test(taskId) ? '使用 1–64 位字母、数字、下划线或短横线，以字母或数字开头。'
          : feature ? (feature.phase === 'absent' ? '当前项目没有此任务，可以创建。' : '已同步至版本 ' + feature.revision)
          : '查询已有任务，或使用新的 ID 创建任务。')}
      </div>
      {feature && <div className="grid min-w-0 grid-cols-1 gap-3 lg:grid-cols-2">
        <div className={panelClass}>
          <h4 className="mb-2 text-sm font-semibold">任务与状态</h4>
          <p className="mb-2 break-all font-mono text-xs">{feature.taskId}</p>
          {feature.phase === 'absent'
            ? <Button size="sm" disabled={busy} data-testid="f3-feature-create-btn"
                onClick={() => void run('create')}>创建任务</Button>
            : <Badge variant={stageStateVariant(feature.snapshot?.state)}>
                {STAGE_LABELS[feature.snapshot?.state ?? ''] ?? UNKNOWN}</Badge>}
        </div>
        <div className={panelClass}><StagePlan key={feature.taskId} session={session} /></div>
        <div className={panelClass}><StageControls session={session} /></div>
        <div className={panelClass}>
          <h4 className="mb-2 text-sm font-semibold">验收与事件</h4>
          {feature.gap && <p className="text-xs text-muted">事件已归档，已同步最新快照。</p>}
          <ol data-testid="f3-feature-events-list" className="flex max-h-36 flex-col gap-1.5 overflow-y-auto">
            {feature.events.slice().reverse().map(event => (
              <li key={event.revision} data-testid="f3-feature-event-row" className="flex items-center gap-2 text-xs">
                <span className="font-mono text-muted">#{event.revision}</span>
                <span>{EVENT_LABELS[event.action ?? ''] ?? UNKNOWN}</span>
              </li>
            ))}
          </ol>
        </div>
      </div>}
    </div>
  );
}

export function StageFeaturePanel(props: StageFeaturePanelProps) {
  const [expanded, setExpanded] = React.useState(false);
  const context = resolveStageContext(props.snapshot, props.activeProjectId, props.routingData, props.canWrite);
  return (
    <Card data-testid="f3-stage-feature-panel" className="overflow-hidden">
      <button type="button" data-testid="f3-feature-toggle-btn" aria-expanded={expanded}
        className="flex w-full items-center justify-between gap-3 px-4 py-3 text-left hover:bg-surface-muted/35"
        onClick={() => setExpanded(value => !value)}>
        <span className="flex items-center gap-2 text-sm font-semibold">
          <ClipboardList className="h-4 w-4 text-accent" />阶段任务
        </span>
        <span className="flex items-center gap-1 text-xs text-muted">
          {expanded ? '收起' : '展开'}
          {expanded ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
        </span>
      </button>
      {expanded && <CardContent className="border-t border-border-subtle pt-3">
        {context ? <StageContent key={context.key} context={context} /> :
          <p className="text-xs text-muted">请以项目所有者身份打开已核验的项目。</p>}
      </CardContent>}
    </Card>
  );
}
