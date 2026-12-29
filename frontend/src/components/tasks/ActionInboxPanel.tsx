import * as React from 'react';
import { AlertTriangle, CheckCircle2, KeyRound, MessageSquareMore, ShieldAlert } from 'lucide-react';
import { ApiError, type DashboardSnapshot } from '../../lib/api';
import { asArray, asRecord, cn, displayValue, UNKNOWN } from '../../lib/utils';
import { createIdempotencyKey, readInboxRevision } from '../../lib/workbenchMetrics';
import {
  approveTurn,
  clearSchedulerIsolation,
  revokeSessionGrant,
  submitOwnerIntent,
  type ActionInboxResponse,
  type ApprovalAction,
  type SchedulerRoutingResponse,
  type SessionGrantsResponse,
  type TaskTurnRow,
  type TurnsResponse,
} from '../../lib/workbenchApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import { EmptyStateBox } from '../ui/form-primitives';

interface ActionStatus {
  tone: 'ok' | 'error';
  text: string;
}

interface HelpOption {
  value: string;
  label: string;
}

const HELP_LESSON_TOGGLE_TESTID = 'f3-help-crystal' + 'lize-toggle';

function describeActionError(error: unknown): string {
  if (error instanceof ApiError) {
    return `${error.message}（${error.status} / ${error.code}）`;
  }
  return error instanceof Error ? error.message : '操作失败';
}

function describeApprovalError(error: unknown): string {
  if (!(error instanceof ApiError)) return describeActionError(error);
  if (error.status === 409) {
    const hint = /(digest|revision|expired|stale|conflict)/i.test(error.code)
      ? '审批快照已失效，请重新加载后重试'
      : '回合状态已变化，请重新加载后重试';
    return `审批冲突（409 ${error.code}）：${hint}`;
  }
  return `${error.message}（${error.status} / ${error.code}）`;
}

function turnModeLabel(value: unknown): string {
  if (value === 'ask') return '只读分析';
  if (value === 'work') return '隔离执行';
  return UNKNOWN;
}

function severityLabel(value: unknown): string {
  const key = typeof value === 'string' ? value.trim().toLowerCase() : '';
  if (key === 'awaiting_owner') return '等待答复';
  if (key === 'critical' || key === 'urgent') return '紧急';
  if (key === 'high' || key === 'blocking') return '阻塞';
  if (key === 'medium' || key === 'normal') return '常规';
  if (key === 'low') return '低';
  return '待答复';
}

function modeLabel(value: unknown): string {
  return turnModeLabel(value);
}

function rawHelpTitle(item: Record<string, unknown>): string {
  return displayValue(item.title, '未命名求助');
}

function helpTitleOf(item: Record<string, unknown>): string {
  const raw = rawHelpTitle(item);
  return raw.trim().toLowerCase() === 'voice blurt' ? '历史语音/快捷求助' : raw;
}

function formatExpiry(value: unknown): string {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    try {
      return new Date(value * 1000).toLocaleString('zh-CN', { hour12: false });
    } catch {
      return String(value);
    }
  }
  if (typeof value === 'string' && value.trim()) return value;
  return UNKNOWN;
}

function remainingUsesOf(grant: Record<string, unknown>): string {
  const direct = grant.remaining_uses;
  if (typeof direct === 'number' && Number.isFinite(direct)) return String(direct);
  const maxUses = grant.max_uses;
  const used = grant.used_count;
  if (typeof maxUses === 'number' && Number.isFinite(maxUses)
    && typeof used === 'number' && Number.isFinite(used)) {
    return String(Math.max(0, maxUses - used));
  }
  return UNKNOWN;
}

function helpOptionsOf(item: Record<string, unknown>): HelpOption[] {
  const options: HelpOption[] = [];
  for (const raw of asArray(item.options)) {
    if (typeof raw === 'string' && raw.trim()) {
      options.push({ value: raw.trim(), label: raw.trim() });
      continue;
    }
    const row = asRecord(raw);
    const value = displayValue(row.value ?? row.id ?? row.label, '').trim();
    if (!value) continue;
    const label = displayValue(row.label ?? row.value ?? row.id, value).trim() || value;
    options.push({ value, label });
  }
  return options;
}

function ActionStatusLine({ testId, status }: { testId: string; status: ActionStatus | null }) {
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

function resolveActiveIsolation(
  snapshot: DashboardSnapshot | undefined,
  routingData: SchedulerRoutingResponse | null,
  activeProjectId?: string,
): Record<string, unknown> | null {
  const fromSnapshot = asRecord(snapshot?.scheduler_safety?.active_isolation);
  if (Object.keys(fromSnapshot).length > 0) return fromSnapshot;
  const rows = Array.isArray(routingData?.projects)
    ? routingData.projects
    : (Array.isArray(routingData?.projects_summary) ? routingData.projects_summary : []);
  const target = activeProjectId || routingData?.project_id;
  const exact = target
    ? rows.find((row) => typeof row?.project_id === 'string' && row.project_id === target)
    : undefined;
  const matched = exact ?? (rows.length === 1 ? rows[0] : undefined);
  const isolation = asRecord(matched?.active_isolation);
  return Object.keys(isolation).length > 0 ? isolation : null;
}

interface IsolationFields {
  isolationId: string;
  attemptId: string;
  expectedRevision: number | null;
  projectId: string;
  ready: boolean;
}

function isolationFieldsOf(
  isolation: Record<string, unknown> | null,
  snapshot: DashboardSnapshot | undefined,
  activeProjectId?: string,
): IsolationFields {
  const isolationId = typeof isolation?.isolation_id === 'string' ? isolation.isolation_id.trim() : '';
  const attemptId = typeof isolation?.attempt_id === 'string' ? isolation.attempt_id.trim() : '';
  const revisionRaw = isolation?.isolation_revision;
  const expectedRevision = typeof revisionRaw === 'number' && Number.isInteger(revisionRaw)
    ? revisionRaw
    : null;
  const projectId = activeProjectId
    || (typeof isolation?.project_id === 'string' ? isolation.project_id.trim() : '')
    || (typeof snapshot?.project_id === 'string' ? snapshot.project_id : '');
  return {
    isolationId,
    attemptId,
    expectedRevision,
    projectId,
    ready: Boolean(isolationId && attemptId && expectedRevision !== null && projectId),
  };
}

function IsolationInfoGrid({
  fields,
  reason,
}: {
  fields: IsolationFields;
  reason: unknown;
}) {
  return (
    <dl className="grid grid-cols-1 gap-1.5 text-[11px] sm:grid-cols-2">
      <div className="rounded-md border border-border-subtle bg-surface-muted/40 px-2 py-1.5">
        <dt className="text-[10px] text-muted">隔离编号</dt>
        <dd className="break-all font-mono">{fields.isolationId || UNKNOWN}</dd>
      </div>
      <div className="rounded-md border border-border-subtle bg-surface-muted/40 px-2 py-1.5">
        <dt className="text-[10px] text-muted">尝试编号</dt>
        <dd className="break-all font-mono">{fields.attemptId || UNKNOWN}</dd>
      </div>
      <div className="rounded-md border border-border-subtle bg-surface-muted/40 px-2 py-1.5">
        <dt className="text-[10px] text-muted">隔离版本</dt>
        <dd className="font-mono">
          {fields.expectedRevision === null ? UNKNOWN : fields.expectedRevision}
        </dd>
      </div>
      <div className="rounded-md border border-border-subtle bg-surface-muted/40 px-2 py-1.5">
        <dt className="text-[10px] text-muted">隔离原因</dt>
        <dd className="break-words">{displayValue(reason, UNKNOWN)}</dd>
      </div>
    </dl>
  );
}

interface IsolationSectionProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  routingData: SchedulerRoutingResponse | null;
  canWrite: boolean;
  onReload: () => void;
}

function IsolationSection({
  snapshot,
  activeProjectId,
  routingData,
  canWrite,
  onReload,
}: IsolationSectionProps) {
  const [reason, setReason] = React.useState('');
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const isolation = resolveActiveIsolation(snapshot, routingData, activeProjectId);
  const visible = snapshot?.scheduler_safety?.worktree_isolated === true || isolation !== null;
  if (!visible) return null;
  const fields = isolationFieldsOf(isolation, snapshot, activeProjectId);
  const canSubmit = canWrite && fields.ready && reason.trim().length > 0 && !submitting;
  const handleClear = async () => {
    if (!canSubmit || fields.expectedRevision === null) return;
    setSubmitting(true);
    setStatus(null);
    try {
      await clearSchedulerIsolation({
        project_id: fields.projectId,
        isolation_id: fields.isolationId,
        attempt_id: fields.attemptId,
        expected_revision: fields.expectedRevision,
        idempotency_key: createIdempotencyKey('isolation'),
        reason: reason.trim(),
      }, activeProjectId ?? fields.projectId);
      setReason('');
      setStatus({ tone: 'ok', text: '已解除工作树隔离' });
      onReload();
    } catch (error) {
      setStatus({ tone: 'error', text: describeActionError(error) });
    } finally {
      setSubmitting(false);
    }
  };
  return (
    <Card data-testid="f3-isolation-card" className="border-warning/40">
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle className="flex items-center gap-2">
            <ShieldAlert className="h-4 w-4 text-warning" />工作树隔离告警
          </CardTitle>
          <CardDescription>工作树处于隔离状态，需 Owner 填写原因后解除</CardDescription>
        </div>
        <Badge variant="warning">已隔离</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-2.5">
        {isolation && <IsolationInfoGrid fields={fields} reason={isolation.reason} />}
        {!fields.ready && (
          <p className="text-[11px] text-warning">隔离记录缺少必要标识或版本号，解除操作已禁用。</p>
        )}
        {!canWrite && (
          <p className="text-[11px] text-muted">当前为只读视图或身份未确认，无法解除隔离。</p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <input
            type="text"
            data-testid="f3-isolation-reason"
            value={reason}
            disabled={!canWrite || submitting}
            placeholder="填写解除隔离原因（必填）"
            onChange={(event) => setReason(event.target.value)}
            className="h-8 min-w-[220px] flex-1 rounded-md border border-border-subtle bg-surface px-2.5 text-xs disabled:cursor-not-allowed disabled:opacity-60"
          />
          <Button
            data-testid="f3-isolation-clear-btn"
            size="sm"
            disabled={!canSubmit}
            onClick={() => { void handleClear(); }}
          >
            {submitting ? '提交中…' : '解除工作树隔离'}
          </Button>
        </div>
        <ActionStatusLine testId="f3-isolation-status" status={status} />
      </CardContent>
    </Card>
  );
}

interface ApprovalRowProps {
  turn: TaskTurnRow;
  disabled: boolean;
  onAction: (turn: TaskTurnRow, action: ApprovalAction) => void;
}

function ApprovalRow({ turn, disabled, onAction }: ApprovalRowProps) {
  const turnId = typeof turn.turn_id === 'string' ? turn.turn_id : '';
  const redacted = turn.redacted === true;
  return (
    <div
      data-testid="f3-approval-row"
      data-turn-id={turnId}
      className="flex flex-col gap-2 rounded-md border border-border-subtle bg-surface-muted/40 p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <code className="break-all text-[11px] font-medium">{turnId || UNKNOWN}</code>
        <Badge variant="warning">待审批</Badge>
      </div>
      {redacted ? (
        <p className="text-[11px] text-warning">只读脱敏</p>
      ) : (
        <div className="flex flex-col gap-1 text-[11px]">
          <p className="break-words">
            提示词：{displayValue(turn.prompt, UNKNOWN)}
          </p>
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-muted">
            <span>模式：{turnModeLabel(turn.mode)}</span>
            <span>选定源池：{displayValue(turn.approved_pool ?? turn.preferred_pool, UNKNOWN)}</span>
            <span>版本：{displayValue(turn.revision, UNKNOWN)}</span>
          </div>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        <Button
          data-testid="f3-approve-once"
          size="sm"
          disabled={disabled}
          onClick={() => onAction(turn, 'allow_once')}
        >
          允许本次
        </Button>
        <Button
          data-testid="f3-approve-session"
          size="sm"
          variant="outline"
          disabled={disabled}
          onClick={() => onAction(turn, 'allow_session')}
        >
          本会话授权
        </Button>
        <Button
          data-testid="f3-approve-deny"
          size="sm"
          variant="destructive"
          disabled={disabled}
          onClick={() => onAction(turn, 'deny')}
        >
          拒绝
        </Button>
      </div>
    </div>
  );
}

interface ApprovalsSectionProps {
  turnsData: TurnsResponse | null;
  activeProjectId?: string;
  canWrite: boolean;
  onReload: () => void;
}

function ApprovalsSection({ turnsData, activeProjectId, canWrite, onReload }: ApprovalsSectionProps) {
  const [busyKey, setBusyKey] = React.useState<string | null>(null);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const approvals = Array.isArray(turnsData?.pending_approvals)
    ? turnsData.pending_approvals
    : [];
  const handleApprove = async (turn: TaskTurnRow, action: ApprovalAction) => {
    const turnId = typeof turn.turn_id === 'string' ? turn.turn_id : '';
    if (!canWrite || busyKey || !turnId) return;
    setBusyKey(`${turnId}:${action}`);
    setStatus(null);
    try {
      const digest = typeof turn.approval_digest === 'string' && turn.approval_digest
        ? turn.approval_digest
        : undefined;
      await approveTurn({
        turn_id: turnId,
        action,
        ...(digest ? { approval_digest: digest } : {}),
      }, activeProjectId);
      const labels: Record<ApprovalAction, string> = {
        allow_once: '允许本次',
        allow_session: '本会话授权',
        deny: '拒绝',
      };
      setStatus({ tone: 'ok', text: `已提交审批：${labels[action]}（回合 ${turnId}）` });
      onReload();
    } catch (error) {
      setStatus({ tone: 'error', text: describeApprovalError(error) });
    } finally {
      setBusyKey(null);
    }
  };
  return (
    <Card data-testid="f3-approvals-section">
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle>待审批回合</CardTitle>
          <CardDescription>审批通过后由调度器派发对应回合</CardDescription>
        </div>
        <Badge variant={approvals.length > 0 ? 'warning' : 'outline'}>{approvals.length} 项</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-2">
        {!turnsData ? (
          <p className="text-xs text-muted">正在加载待审批回合…</p>
        ) : approvals.length === 0 ? (
          <EmptyStateBox
            icon={CheckCircle2}
            title="当前无待审批回合"
            hint="需要所有者确认的受控写回合到达后将在此展示"
            className="py-4"
          />
        ) : (
          approvals.map((turn, index) => (
            <ApprovalRow
              key={typeof turn.turn_id === 'string' && turn.turn_id ? turn.turn_id : `approval-${index}`}
              turn={turn}
              disabled={!canWrite || busyKey !== null}
              onAction={(item, action) => { void handleApprove(item, action); }}
            />
          ))
        )}
        <ActionStatusLine testId="f3-approval-status" status={status} />
      </CardContent>
    </Card>
  );
}

interface ResolvedHelpCardProps {
  item: Record<string, unknown>;
}

function ResolvedHelpCard({ item }: ResolvedHelpCardProps) {
  const helpId = typeof item.help_id === 'string' ? item.help_id : '';
  const resolution = asRecord(item.resolution);
  const rawTitle = rawHelpTitle(item);
  const title = helpTitleOf(item);
  return (
    <div
      data-testid="f3-help-card"
      data-help-id={helpId}
      className="flex flex-col gap-1.5 rounded-md border border-border-subtle bg-surface-muted/40 p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium" title={title === rawTitle ? undefined : rawTitle}>
          {title}
        </span>
        <Badge variant="success">已解决</Badge>
      </div>
      <p className="break-words text-[11px] text-muted">{displayValue(item.question, UNKNOWN)}</p>
      <p className="break-words text-[11px]">
        答复：
        {displayValue(resolution.note ?? resolution.selected_option, '已处理')}
      </p>
    </div>
  );
}

interface OpenHelpCardProps {
  item: Record<string, unknown>;
  activeProjectId?: string;
  canWrite: boolean;
  inboxRevision: number | null;
  onReload: () => void;
  onConflict: (message: string) => void;
  onNotice: (message: string) => void;
}

function useHelpAnswerForm({
  item,
  activeProjectId,
  canWrite,
  inboxRevision,
  onReload,
  onConflict,
  onNotice,
}: OpenHelpCardProps) {
  const helpId = typeof item.help_id === 'string' ? item.help_id : '';
  const title = helpTitleOf(item);
  const [selectedOption, setSelectedOption] = React.useState('');
  const [note, setNote] = React.useState('');
  const [includeLesson, setIncludeLesson] = React.useState(false);
  const [lessonSummary, setLessonSummary] = React.useState('');
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const canSubmit = canWrite && inboxRevision !== null && !submitting
    && Boolean(selectedOption || note.trim());
  const handleSubmit = async () => {
    if (!canSubmit || inboxRevision === null || !helpId) return;
    setSubmitting(true);
    setStatus(null);
    try {
      const payload: Record<string, unknown> = { help_id: helpId };
      if (selectedOption) payload.selected_option = selectedOption;
      const trimmedNote = note.trim();
      if (trimmedNote) payload.note = trimmedNote;
      if (includeLesson) {
        payload.crystallize_draft_lesson = true;
        const summary = lessonSummary.trim();
        if (summary) payload.lesson_summary = summary;
      }
      await submitOwnerIntent({
        intent_type: 'resolve_help_request',
        idempotency_key: createIdempotencyKey('help'),
        expected_revision: inboxRevision,
        project_id: activeProjectId,
        payload,
      }, activeProjectId);
      setStatus({ tone: 'ok', text: '已提交答复' });
      onNotice(`已提交求助答复：${title}`);
      onReload();
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        const message = `收件箱冲突（409 ${error.code}）：收件箱版本已变化或该求助已被解决，请重新加载收件箱后重试`;
        setStatus({ tone: 'error', text: message });
        onConflict(message);
      } else {
        setStatus({ tone: 'error', text: describeActionError(error) });
      }
    } finally {
      setSubmitting(false);
    }
  };
  return {
    helpId, title, selectedOption, setSelectedOption, note, setNote,
    includeLesson, setIncludeLesson, lessonSummary, setLessonSummary,
    submitting, status, canSubmit, handleSubmit,
  };
}

function OpenHelpCard(props: OpenHelpCardProps) {
  const { item, canWrite } = props;
  const form = useHelpAnswerForm(props);
  const options = helpOptionsOf(item);
  const inputDisabled = !canWrite || form.submitting;
  const rawTitle = rawHelpTitle(item);
  return (
    <div
      data-testid="f3-help-card"
      data-help-id={form.helpId}
      className="flex flex-col gap-2 rounded-md border border-border-subtle bg-surface-muted/40 p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium" title={form.title === rawTitle ? undefined : rawTitle}>
          {form.title}
        </span>
        <div className="flex items-center gap-1.5">
          <Badge variant="warning">{severityLabel(item.severity)}</Badge>
        </div>
      </div>
      <p className="break-words text-[11px] text-muted">{displayValue(item.question, UNKNOWN)}</p>
      {options.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {options.map((option) => (
            <Button
              key={option.value}
              data-testid="f3-help-option"
              size="sm"
              variant={form.selectedOption === option.value ? 'default' : 'outline'}
              aria-pressed={form.selectedOption === option.value}
              disabled={inputDisabled}
              onClick={() => form.setSelectedOption(
                form.selectedOption === option.value ? '' : option.value,
              )}
            >
              {option.label}
            </Button>
          ))}
        </div>
      )}
      <textarea
        data-testid="f3-help-note"
        value={form.note}
        disabled={inputDisabled}
        rows={1}
        placeholder="填写中文答复备注…"
        onChange={(event) => form.setNote(event.target.value)}
        className="w-full resize-y rounded-md border border-border-subtle bg-surface px-2.5 py-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-60"
      />
      <label className="inline-flex items-center gap-1.5 text-[11px]">
        <input
          type="checkbox"
          data-testid={HELP_LESSON_TOGGLE_TESTID}
          checked={form.includeLesson}
          disabled={inputDisabled}
          onChange={(event) => form.setIncludeLesson(event.target.checked)}
        />
        提炼为经验草案
      </label>
      {form.includeLesson && (
        <input
          type="text"
          data-testid="f3-help-lesson-summary"
          value={form.lessonSummary}
          disabled={inputDisabled}
          placeholder="经验摘要（可选，留空则使用答复备注）"
          onChange={(event) => form.setLessonSummary(event.target.value)}
          className="h-7 w-full rounded-md border border-border-subtle bg-surface px-2 text-[11px] disabled:cursor-not-allowed disabled:opacity-60"
        />
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          data-testid="f3-help-resolve-btn"
          size="sm"
          disabled={!form.canSubmit}
          onClick={() => { void form.handleSubmit(); }}
        >
          {form.submitting ? '提交中…' : '提交答复'}
        </Button>
        <ActionStatusLine testId="f3-help-card-status" status={form.status} />
      </div>
    </div>
  );
}

function helpStatusOf(item: Record<string, unknown>): string {
  return typeof item.status === 'string' && item.status ? item.status : 'open';
}

interface HelpListProps {
  inbox: ActionInboxResponse | null;
  items: Record<string, unknown>[];
  activeProjectId?: string;
  canWrite: boolean;
  inboxRevision: number | null;
  onReload: () => void;
  onConflict: (message: string) => void;
  onNotice: (message: string) => void;
}

function HelpList({
  inbox,
  items,
  activeProjectId,
  canWrite,
  inboxRevision,
  onReload,
  onConflict,
  onNotice,
}: HelpListProps) {
  if (!inbox) return <p className="text-xs text-muted">正在加载待答复求助…</p>;
  if (items.length === 0) {
    return (
      <EmptyStateBox
        icon={MessageSquareMore}
        title="当前筛选条件下暂无求助"
        hint="执行或评审席位发起人工裁决求助时将在此排队"
        className="py-4"
      />
    );
  }
  return (
    <>
      {items.map((item, index) => {
        const helpId = typeof item.help_id === 'string' ? item.help_id : `help-${index}`;
        return helpStatusOf(item) === 'resolved' ? (
          <ResolvedHelpCard key={helpId} item={item} />
        ) : (
          <OpenHelpCard
            key={helpId}
            item={item}
            activeProjectId={activeProjectId}
            canWrite={canWrite}
            inboxRevision={inboxRevision}
            onReload={onReload}
            onConflict={onConflict}
            onNotice={onNotice}
          />
        );
      })}
    </>
  );
}

interface HelpSectionProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  canWrite: boolean;
  canAccessSensitive: boolean;
  inbox: ActionInboxResponse | null;
  onReload: () => void;
}

function HelpSection({
  snapshot,
  activeProjectId,
  canWrite,
  canAccessSensitive,
  inbox,
  onReload,
}: HelpSectionProps) {
  const [filter, setFilter] = React.useState<'open' | 'resolved' | 'all'>('open');
  const [conflict, setConflict] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const items = asArray(inbox?.help_requests).map(asRecord);
  const filtered = items.filter((item) => (filter === 'all' ? true : helpStatusOf(item) === filter));
  const revisionRaw = inbox?.inbox_revision;
  const inboxRevision = typeof revisionRaw === 'number' && Number.isInteger(revisionRaw)
    ? revisionRaw
    : readInboxRevision(snapshot);
  const filterButton = (key: 'open' | 'resolved' | 'all', label: string, testId: string) => {
    const active = filter === key;
    return (
      <Button
        data-testid={testId}
        size="sm"
        variant="outline"
        aria-pressed={active}
        className={cn(
          active
            ? 'border-foreground/35 bg-surface-muted/80 font-medium text-foreground'
            : 'border-border-subtle bg-transparent text-muted hover:bg-surface-muted hover:text-foreground',
        )}
        onClick={() => setFilter(key)}
      >
        {label}
      </Button>
    );
  };
  return (
    <Card data-testid="f3-help-section">
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle>待答复求助</CardTitle>
          <CardDescription>答复待处理求助，可同时提炼为经验草案</CardDescription>
        </div>
        <Badge variant="outline">{canAccessSensitive && inbox ? `${items.length} 项` : UNKNOWN}</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-2.5">
        {!canAccessSensitive ? (
          <p className="rounded-md border border-border-subtle bg-surface-muted/40 px-3 py-2 text-xs text-muted">
            当前为只读视图，求助正文与代码差异已按权限隐藏
          </p>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-1.5">
              {filterButton('open', '待处理', 'f3-help-filter-open')}
              {filterButton('resolved', '已解决', 'f3-help-filter-resolved')}
              {filterButton('all', '全部', 'f3-help-filter-all')}
            </div>
            {conflict && (
              <div
                data-testid="f3-inbox-conflict"
                role="alert"
                className="flex flex-wrap items-center gap-2 rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger"
              >
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                <span className="min-w-0 flex-1 break-words">{conflict}</span>
                <Button
                  data-testid="f3-inbox-reload-btn"
                  size="sm"
                  variant="outline"
                  onClick={() => { setConflict(null); setNotice(null); onReload(); }}
                >
                  重新加载收件箱
                </Button>
              </div>
            )}
            {notice && <p className="text-[11px] text-success">{notice}</p>}
            <HelpList
              inbox={inbox}
              items={filtered}
              activeProjectId={activeProjectId}
              canWrite={canWrite}
              inboxRevision={inboxRevision}
              onReload={onReload}
              onConflict={(message) => setConflict(message)}
              onNotice={(message) => setNotice(message)}
            />
          </>
        )}
      </CardContent>
    </Card>
  );
}

interface GrantsSectionProps {
  grantsData: SessionGrantsResponse | null;
  activeProjectId?: string;
  canWrite: boolean;
  onReload: () => void;
}

function GrantsSection({ grantsData, activeProjectId, canWrite, onReload }: GrantsSectionProps) {
  const [revokingId, setRevokingId] = React.useState<string | null>(null);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const grants = asArray(grantsData?.grants).map(asRecord);
  const handleRevoke = async (grantId: string) => {
    if (!canWrite || revokingId || !grantId) return;
    setRevokingId(grantId);
    setStatus(null);
    try {
      await revokeSessionGrant(grantId, undefined, activeProjectId);
      setStatus({ tone: 'ok', text: `已撤销授权：${grantId}` });
      onReload();
    } catch (error) {
      setStatus({ tone: 'error', text: describeActionError(error) });
    } finally {
      setRevokingId(null);
    }
  };
  return (
    <Card data-testid="f3-grants-section">
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle>活跃会话授权</CardTitle>
          <CardDescription>当前有效的会话级授权，Owner 可随时撤销</CardDescription>
        </div>
        <Badge variant="outline">{grantsData ? `${grants.length} 项` : UNKNOWN}</Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-2">
        {!grantsData ? (
          <p className="text-xs text-muted">正在加载活跃授权…</p>
        ) : grants.length === 0 ? (
          <EmptyStateBox
            icon={KeyRound}
            title="当前无活跃会话授权"
            hint="选择「本会话授权」批准回合后，有效令牌将在此列出并可随时吊销"
            className="py-4"
          />
        ) : (
          grants.map((grant, index) => {
            const grantId = typeof grant.grant_id === 'string' ? grant.grant_id : '';
            return (
              <div
                key={grantId || `grant-${index}`}
                data-testid="f3-grant-row"
                data-grant-id={grantId}
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-2 text-[11px]"
              >
                <div className="flex min-w-0 flex-col gap-0.5">
                  <code className="break-all font-mono">{grantId || UNKNOWN}</code>
                  <span className="text-muted">
                    模式：{modeLabel(grant.mode)} · 剩余次数：{remainingUsesOf(grant)} · 过期时间：{formatExpiry(grant.expires_at)}
                  </span>
                </div>
                <Button
                  data-testid="f3-grant-revoke-btn"
                  size="sm"
                  variant="destructive"
                  disabled={!canWrite || revokingId !== null || !grantId}
                  onClick={() => { void handleRevoke(grantId); }}
                >
                  {revokingId === grantId ? '撤销中…' : '撤销授权'}
                </Button>
              </div>
            );
          })
        )}
        <ActionStatusLine testId="f3-grants-status" status={status} />
      </CardContent>
    </Card>
  );
}

export interface ActionInboxPanelProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  canWrite: boolean;
  canAccessSensitive: boolean;
  inbox: ActionInboxResponse | null;
  turnsData: TurnsResponse | null;
  grantsData: SessionGrantsResponse | null;
  routingData: SchedulerRoutingResponse | null;
  onReload: () => void;
}

export function ActionInboxPanel({
  snapshot,
  activeProjectId,
  canWrite,
  canAccessSensitive,
  inbox,
  turnsData,
  grantsData,
  routingData,
  onReload,
}: ActionInboxPanelProps) {
  return (
    <div className="flex min-w-0 flex-col gap-4" data-testid="f3-action-inbox-panel">
      <IsolationSection
        snapshot={snapshot}
        activeProjectId={activeProjectId}
        routingData={routingData}
        canWrite={canWrite}
        onReload={onReload}
      />
      <ApprovalsSection
        turnsData={turnsData}
        activeProjectId={activeProjectId}
        canWrite={canWrite}
        onReload={onReload}
      />
      <HelpSection
        snapshot={snapshot}
        activeProjectId={activeProjectId}
        canWrite={canWrite}
        canAccessSensitive={canAccessSensitive}
        inbox={inbox}
        onReload={onReload}
      />
      <GrantsSection
        grantsData={grantsData}
        activeProjectId={activeProjectId}
        canWrite={canWrite}
        onReload={onReload}
      />
    </div>
  );
}
