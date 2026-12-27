import * as React from 'react';
import { Loader2 } from 'lucide-react';
import { ApiError } from '../../lib/api';
import { isAbortError } from '../../lib/interconnectApi';
import { asArray, asRecord, cn, displayValue, UNKNOWN } from '../../lib/utils';
import { createIdempotencyKey } from '../../lib/workbenchMetrics';
import {
  continueSession,
  fetchSessionDetail,
  recoverSessionRotation,
  rotateSession,
  type ContinueSessionBody,
  type RecoverSessionRotationBody,
  type RotateSessionBody,
  type SessionDetailResponse,
} from '../../lib/workbenchApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';

interface ActionStatus {
  tone: 'ok' | 'error';
  text: string;
}

interface KeyValueRow {
  label: string;
  value: React.ReactNode;
}

function isValidLiveRevision(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{40}$/.test(value);
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function formatTime(value: unknown): string {
  if (typeof value === 'string' && value.trim()) return value.trim();
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    try {
      const stamp = value < 1e12 ? value * 1000 : value;
      return new Date(stamp).toLocaleString('zh-CN', { hour12: false });
    } catch {
      return String(value);
    }
  }
  return UNKNOWN;
}

function bucketLabel(value: unknown): string {
  const key = asString(value);
  if (key === 'active') return '活跃';
  if (key === 'resumable') return '可续作';
  if (key === 'gc_candidate') return '待回收';
  return '未知';
}

function bucketVariant(value: unknown): 'success' | 'accent' | 'warning' | 'outline' {
  const key = asString(value);
  if (key === 'active') return 'success';
  if (key === 'resumable') return 'accent';
  if (key === 'gc_candidate') return 'warning';
  return 'outline';
}

function turnStatusLabel(value: unknown): string {
  const key = asString(value);
  if (key === 'queued') return '排队中';
  if (key === 'running') return '执行中';
  if (key === 'awaiting_approval') return '待审批';
  if (key === 'completed' || key === 'succeeded') return '已完成';
  if (key === 'failed') return '失败';
  if (key === 'cancelled' || key === 'canceled') return '已取消';
  if (key === 'paused') return '已暂停';
  if (key === 'blocked') return '已阻塞';
  return '未知';
}

function turnModeLabel(value: unknown): string {
  if (value === 'ask') return '只读分析';
  if (value === 'work') return '隔离执行';
  return UNKNOWN;
}

function formatDuration(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return UNKNOWN;
  if (value < 1000) return `${Math.round(value)} 毫秒`;
  return `${(value / 1000).toFixed(1)} 秒`;
}

function leaseStateLabel(value: unknown): string {
  const key = asString(value);
  if (key === 'active') return '活跃';
  if (key === 'released') return '已释放';
  if (key === 'disabled') return '未启用';
  if (key === 'epoch_diverged_stale') return '纪元分歧过期';
  return '未知';
}

function rotationDecisionLabel(value: unknown): string {
  const key = asString(value);
  if (key === 'superseded') return '已被替代';
  if (key === 'aborted_conflict') return '轮转中止冲突';
  if (key === 'resumable') return '可续作';
  if (key === 'active') return '活跃';
  if (key === 'gc_candidate') return '待回收';
  return '未知';
}

function remainingUsesText(grant: Record<string, unknown>): string {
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

function rotationIdOf(lineage: Record<string, unknown>): string {
  const direct = asString(lineage.rotation_id);
  if (direct) return direct;
  return asString(asRecord(lineage.rotation_meta).rotation_id);
}

function isAbortedRotation(detail: SessionDetailResponse): boolean {
  const lineage = asRecord(detail.rotation_lineage);
  if (lineage.redacted === true) return false;
  if (!rotationIdOf(lineage)) return false;
  const compensation = asString(lineage.compensation_reason);
  const meta = asRecord(lineage.rotation_meta);
  const stage = asString(meta.stage) || asString(meta.status);
  const decision = asRecord(detail.rotation_decision);
  return Boolean(compensation) || decision.status === 'aborted_conflict' || stage === 'aborted_conflict';
}

function describeLoadError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return `会话不存在（404 ${error.code}）`;
    if (error.status === 403) return `无权限查看该会话（403 ${error.code}）`;
    return `${error.message}（${error.status} / ${error.code}）`;
  }
  return error instanceof Error ? error.message : '加载失败';
}

const ACTION_CONFLICT_HINTS: Record<string, string> = {
  head_drift: '版本已漂移，请重新加载会话详情后重试',
  rotation_intent_conflict: '轮转意图冲突，请重新加载会话详情后重试',
  stop_proof_unproven: '停止证明未通过，暂不可轮转',
  rotation_not_aborted: '该轮转未处于中止冲突状态，无需恢复',
  old_session_mismatch: '旧会话不匹配，无法恢复该轮转',
  idempotency_payload_conflict: '幂等键对应载荷冲突，请重试',
  session_superseded: '会话已被替代，无法继续写入',
};

function describeActionError(error: unknown): string {
  if (!(error instanceof ApiError)) {
    return error instanceof Error ? error.message : '操作失败';
  }
  if (error.status === 409) {
    const hint = ACTION_CONFLICT_HINTS[error.code] ?? error.message;
    return `操作冲突（409 ${error.code}）：${hint}`;
  }
  if (error.status === 403) return `需要所有者权限（403 ${error.code}）`;
  return `${error.message}（${error.status} / ${error.code}）`;
}

function SessionStatusLine({ testId, status }: { testId: string; status: ActionStatus | null }) {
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

function DetailList({ rows }: { rows: KeyValueRow[] }) {
  return (
    <dl className="grid grid-cols-1 gap-1.5 text-[11px] sm:grid-cols-2">
      {rows.map((row) => (
        <div
          key={row.label}
          className="flex flex-col gap-0.5 rounded-md border border-border-subtle bg-surface-muted/40 px-2 py-1.5"
        >
          <dt className="text-[10px] text-muted">{row.label}</dt>
          <dd className="break-all font-medium">{row.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function SheetSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="flex flex-col gap-1.5">
      <h4 className="text-xs font-semibold">{title}</h4>
      {children}
    </section>
  );
}

function StringList({ items }: { items: unknown[] }) {
  if (items.length === 0) return <span className="text-[11px] text-muted">无</span>;
  return (
    <ul className="mt-0.5 flex list-disc flex-col gap-0.5 pl-4 text-[11px]">
      {items.map((item, index) => (
        <li key={index} className="break-words">{displayValue(item, UNKNOWN)}</li>
      ))}
    </ul>
  );
}

function SheetHeader({
  sessionId,
  bucket,
  redacted,
}: {
  sessionId: string;
  bucket: unknown;
  redacted: boolean;
}) {
  return (
    <div className="flex flex-col gap-1.5 pr-8">
      <div className="flex flex-wrap items-center gap-2">
        <DialogTitle className="text-sm font-semibold">会话详情</DialogTitle>
        <Badge variant={bucketVariant(bucket)}>{bucketLabel(bucket)}</Badge>
        {redacted && <Badge variant="warning">只读脱敏</Badge>}
      </div>
      <DialogDescription className="break-all text-xs text-muted">
        会话编号：{sessionId}
      </DialogDescription>
    </div>
  );
}

function MessageItem({ msg, redacted }: { msg: Record<string, unknown>; redacted: boolean }) {
  const bodyRedacted = redacted || msg.body_redacted === true
    || msg.content_redacted === true || msg.redacted === true;
  const body = bodyRedacted
    ? '只读脱敏：正文已按权限隐藏'
    : displayValue(msg.content ?? msg.body ?? msg.text, UNKNOWN);
  const sender = displayValue(msg.from_session_id ?? msg.sender ?? msg.role, UNKNOWN);
  const status = displayValue(msg.delivery_status ?? msg.status, UNKNOWN);
  return (
    <li className="rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-2 text-[11px]">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-muted">
        <span>发送方：{sender}</span>
        <span>状态：{status}</span>
        <span>时间：{formatTime(msg.created_at ?? msg.timestamp)}</span>
      </div>
      <p className="mt-1 whitespace-pre-wrap break-words">{body}</p>
    </li>
  );
}

function MessagesSection({ messages, redacted }: { messages: unknown[]; redacted: boolean }) {
  return (
    <SheetSection title={`消息快照（${messages.length}）`}>
      {messages.length === 0 ? (
        <p className="text-[11px] text-muted">暂无消息快照</p>
      ) : (
        <ul className="flex flex-col gap-1.5">
          {messages.map((raw, index) => (
            <MessageItem key={`message-${index}`} msg={asRecord(raw)} redacted={redacted} />
          ))}
        </ul>
      )}
    </SheetSection>
  );
}

function DetailTurnRow({ turn, redacted }: { turn: Record<string, unknown>; redacted: boolean }) {
  const promptRedacted = redacted || turn.redacted === true;
  const prompt = typeof turn.prompt === 'string' ? turn.prompt.trim() : '';
  return (
    <li className="flex flex-col gap-1 rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-2 text-[11px]">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <code className="break-all">{displayValue(turn.turn_id ?? turn.task_id, UNKNOWN)}</code>
        <Badge variant="outline">{turnStatusLabel(turn.status)}</Badge>
      </div>
      <div className="flex flex-wrap gap-x-3 gap-y-1 text-[10px] text-muted">
        <span>模式：{turnModeLabel(turn.mode)}</span>
        <span>耗时：{formatDuration(turn.duration_ms)}</span>
        <span>时间：{formatTime(turn.created_at)}</span>
      </div>
      {promptRedacted ? (
        <p className="text-warning">只读脱敏</p>
      ) : prompt ? (
        <p className="break-words">提示词：{prompt}</p>
      ) : null}
    </li>
  );
}

function TurnsSection({ turns, redacted }: { turns: unknown[]; redacted: boolean }) {
  return (
    <SheetSection title={`关联回合（${turns.length}）`}>
      {turns.length === 0 ? (
        <p className="text-[11px] text-muted">暂无关联回合</p>
      ) : (
        <ul className="flex flex-col gap-1.5">
          {turns.map((raw, index) => (
            <DetailTurnRow key={`turn-${index}`} turn={asRecord(raw)} redacted={redacted} />
          ))}
        </ul>
      )}
    </SheetSection>
  );
}

function DetailGrantRow({ grant }: { grant: Record<string, unknown> }) {
  return (
    <li className="flex flex-col gap-0.5 rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-1.5 text-[11px]">
      <code className="break-all font-mono">{displayValue(grant.grant_id, UNKNOWN)}</code>
      <span className="text-muted">
        模式：{turnModeLabel(grant.mode)} · 剩余次数：{remainingUsesText(grant)} · 过期时间：{formatTime(grant.expires_at)}
      </span>
    </li>
  );
}

function GrantsSection({ grants }: { grants: unknown[] }) {
  return (
    <SheetSection title={`会话授权（${grants.length}）`}>
      {grants.length === 0 ? (
        <p className="text-[11px] text-muted">暂无授权记录</p>
      ) : (
        <ul className="flex flex-col gap-1.5">
          {grants.map((raw, index) => (
            <DetailGrantRow key={`grant-${index}`} grant={asRecord(raw)} />
          ))}
        </ul>
      )}
    </SheetSection>
  );
}

function LeaseBody({ lease }: { lease: Record<string, unknown> }) {
  if (Object.keys(lease).length === 0) {
    return <p className="text-[11px] text-muted">暂无租约信息</p>;
  }
  const rows: KeyValueRow[] = [
    { label: '是否启用', value: lease.enabled === true ? '是' : (lease.enabled === false ? '否' : UNKNOWN) },
    { label: '租约状态', value: leaseStateLabel(lease.state) },
    { label: '纪元', value: displayValue(lease.epoch, UNKNOWN) },
    { label: '持有进程', value: displayValue(lease.owner_pid, UNKNOWN) },
    { label: '认领编号', value: displayValue(lease.claim_id, UNKNOWN) },
    { label: '租约到期', value: formatTime(lease.lease_expires_at) },
  ];
  return <DetailList rows={rows} />;
}

function CheckpointSection({
  checkpoint,
  redacted,
}: {
  checkpoint: Record<string, unknown>;
  redacted: boolean;
}) {
  const status = asString(checkpoint.status) || 'not_produced_yet';
  if (status === 'store_corrupt') {
    return (
      <SheetSection title="语义检查点">
        <p className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
          语义检查点存储损坏，已按失败即关闭处理，绝不伪造完成状态。
        </p>
      </SheetSection>
    );
  }
  if (status !== 'ready') {
    return (
      <SheetSection title="语义检查点">
        <p className="rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-2 text-[11px] text-muted">
          语义检查点尚未生成，绝不伪造完成状态。
        </p>
      </SheetSection>
    );
  }
  const isRedacted = redacted || checkpoint.redacted === true;
  const rows: KeyValueRow[] = [
    { label: '检查点状态', value: '已生成' },
    { label: '检查点编号', value: displayValue(checkpoint.checkpoint_id, UNKNOWN) },
  ];
  if (isRedacted) {
    rows.push({ label: '已满足条目数', value: displayValue(checkpoint.satisfied_count, UNKNOWN) });
    rows.push({ label: '未闭合缺口数', value: displayValue(checkpoint.open_gap_count, UNKNOWN) });
    rows.push({ label: '未闭合发现数', value: displayValue(checkpoint.open_finding_count, UNKNOWN) });
  } else {
    rows.push({ label: '锚点编号', value: displayValue(checkpoint.anchor_id, UNKNOWN) });
    rows.push({ label: '工作区版本', value: displayValue(checkpoint.workspace_head, UNKNOWN) });
    rows.push({ label: '验证时间', value: formatTime(checkpoint.verified_at ?? checkpoint.created_at) });
    rows.push({ label: '检查点摘要', value: displayValue(checkpoint.summary_text, UNKNOWN) });
    rows.push({ label: '建议下一步', value: displayValue(checkpoint.next_recommended_action, UNKNOWN) });
  }
  return (
    <SheetSection title="语义检查点">
      {isRedacted && (
        <p className="text-[11px] text-warning">只读脱敏：仅展示检查点计数摘要</p>
      )}
      <DetailList rows={rows} />
      {!isRedacted && (
        <div className="grid grid-cols-1 gap-2 text-[11px] sm:grid-cols-3">
          <div>
            <span className="text-[10px] text-muted">已满足条件</span>
            <StringList items={asArray(checkpoint.satisfied_criteria)} />
          </div>
          <div>
            <span className="text-[10px] text-muted">未闭合缺口</span>
            <StringList items={asArray(checkpoint.open_gaps)} />
          </div>
          <div>
            <span className="text-[10px] text-muted">未闭合发现</span>
            <StringList items={asArray(checkpoint.open_findings)} />
          </div>
        </div>
      )}
    </SheetSection>
  );
}

function RotationSection({
  lineage,
  decision,
  redacted,
}: {
  lineage: Record<string, unknown>;
  decision: Record<string, unknown>;
  redacted: boolean;
}) {
  const isRedacted = redacted || lineage.redacted === true;
  const hasAny = Object.keys(lineage).length > 0
    && ['supersedes_session_id', 'superseded_by', 'rotation_id', 'rotation_meta', 'compensation_reason', 'has_rotation']
      .some((key) => lineage[key] !== undefined && lineage[key] !== null && lineage[key] !== '');
  if (!hasAny) {
    return (
      <SheetSection title="轮换血缘">
        <p className="text-[11px] text-muted">暂无会话轮换记录</p>
      </SheetSection>
    );
  }
  if (isRedacted) {
    const hasRotation = lineage.has_rotation === true ? '是' : (lineage.has_rotation === false ? '否' : UNKNOWN);
    return (
      <SheetSection title="轮换血缘">
        <p className="text-[11px] text-warning">只读脱敏：轮换血缘明细已隐藏</p>
        <DetailList rows={[{ label: '是否包含轮换', value: hasRotation }]} />
      </SheetSection>
    );
  }
  const meta = asRecord(lineage.rotation_meta);
  const rows: KeyValueRow[] = [
    { label: '继承自会话', value: displayValue(lineage.supersedes_session_id, '无') },
    { label: '已被会话替代', value: displayValue(lineage.superseded_by, '无') },
    { label: '轮换编号', value: displayValue(lineage.rotation_id ?? meta.rotation_id, '无') },
    { label: '补偿原因', value: displayValue(lineage.compensation_reason, '无') },
    { label: '轮换决策', value: rotationDecisionLabel(decision.status) },
  ];
  if (Object.keys(meta).length > 0) {
    rows.push({ label: '轮换阶段', value: displayValue(meta.stage ?? meta.status, UNKNOWN) });
    rows.push({ label: '新会话编号', value: displayValue(meta.new_session_id, UNKNOWN) });
    rows.push({ label: '新回合编号', value: displayValue(meta.new_turn_id, UNKNOWN) });
  }
  return (
    <SheetSection title="轮换血缘">
      <DetailList rows={rows} />
    </SheetSection>
  );
}

interface ContinueActionProps {
  sessionId: string;
  activeProjectId?: string;
  canWrite: boolean;
  liveRevision: string | null;
  onChanged: () => void;
}

function ContinueAction({
  sessionId,
  activeProjectId,
  canWrite,
  liveRevision,
  onChanged,
}: ContinueActionProps) {
  const [summary, setSummary] = React.useState('');
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const ready = isValidLiveRevision(liveRevision);
  const disabled = !canWrite || !ready || submitting;
  const handleContinue = async () => {
    if (disabled || !isValidLiveRevision(liveRevision)) return;
    setSubmitting(true);
    setStatus(null);
    try {
      const trimmed = summary.trim();
      const body: ContinueSessionBody = {
        session_id: sessionId,
        idempotency_key: createIdempotencyKey('cont'),
        expected_head: liveRevision,
        project_id: activeProjectId,
      };
      if (trimmed) body.prompt_summary = trimmed;
      const result = asRecord(await continueSession(body, activeProjectId));
      const intentId = displayValue(result.intent_id, '');
      setStatus({
        tone: 'ok',
        text: intentId ? `已提交续作会话意图（${intentId}）` : '已提交续作会话意图',
      });
      onChanged();
    } catch (error) {
      setStatus({ tone: 'error', text: describeActionError(error) });
    } finally {
      setSubmitting(false);
    }
  };
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <input
          type="text"
          data-testid="f3-session-continue-summary"
          value={summary}
          disabled={!canWrite || submitting}
          placeholder="续作摘要（可选）"
          onChange={(event) => setSummary(event.target.value)}
          className="h-7 min-w-[200px] flex-1 rounded-md border border-border-subtle bg-surface px-2 text-[11px] disabled:cursor-not-allowed disabled:opacity-60"
        />
        <Button
          data-testid="f3-session-continue-btn"
          size="sm"
          disabled={disabled}
          onClick={() => { void handleContinue(); }}
        >
          {submitting ? '提交中…' : '续作会话'}
        </Button>
      </div>
      {!ready && <p className="text-[10px] text-muted">缺少有效的 40 位版本号，续作已禁用。</p>}
      <SessionStatusLine testId="f3-session-continue-status" status={status} />
    </div>
  );
}

interface RotateActionProps {
  sessionId: string;
  activeProjectId?: string;
  canWrite: boolean;
  liveRevision: string | null;
  checkpointId: string;
  anchorId: string;
  onChanged: () => void;
}

function RotateAction({
  sessionId,
  activeProjectId,
  canWrite,
  liveRevision,
  checkpointId,
  anchorId,
  onChanged,
}: RotateActionProps) {
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const ready = isValidLiveRevision(liveRevision) && Boolean(checkpointId) && Boolean(anchorId);
  const disabled = !canWrite || !ready || submitting;
  const handleRotate = async () => {
    if (disabled || !isValidLiveRevision(liveRevision)) return;
    setSubmitting(true);
    setStatus(null);
    try {
      const body: RotateSessionBody = {
        session_id: sessionId,
        anchor_id: anchorId,
        checkpoint_id: checkpointId,
        expected_head: liveRevision,
        project_id: activeProjectId,
      };
      const result = asRecord(await rotateSession(body, activeProjectId));
      const rotationId = displayValue(result.rotation_id, '');
      setStatus({
        tone: 'ok',
        text: rotationId ? `已提交轮转会话（${rotationId}）` : '已提交轮转会话',
      });
      onChanged();
    } catch (error) {
      setStatus({ tone: 'error', text: describeActionError(error) });
    } finally {
      setSubmitting(false);
    }
  };
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <Button
          data-testid="f3-session-rotate-btn"
          size="sm"
          variant="outline"
          disabled={disabled}
          onClick={() => { void handleRotate(); }}
        >
          {submitting ? '提交中…' : '轮转会话'}
        </Button>
        {!ready && (
          <span className="text-[10px] text-muted">需要有效版本号、检查点编号与锚点编号方可轮转</span>
        )}
      </div>
      <SessionStatusLine testId="f3-session-rotate-status" status={status} />
    </div>
  );
}

interface RecoverActionProps {
  rotationId: string;
  sessionId: string;
  activeProjectId?: string;
  canWrite: boolean;
  onChanged: () => void;
}

function RecoverAction({
  rotationId,
  sessionId,
  activeProjectId,
  canWrite,
  onChanged,
}: RecoverActionProps) {
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const disabled = !canWrite || !rotationId || submitting;
  const handleRecover = async () => {
    if (disabled) return;
    setSubmitting(true);
    setStatus(null);
    try {
      const body: RecoverSessionRotationBody = {
        rotation_id: rotationId,
        expected_old_session_id: sessionId,
        project_id: activeProjectId,
      };
      const result = asRecord(await recoverSessionRotation(body, activeProjectId));
      const oldStatus = typeof result.old_session_status === 'string'
        ? `，旧会话状态：${bucketLabel(result.old_session_status)}`
        : '';
      setStatus({ tone: 'ok', text: `已恢复异常轮转${oldStatus}` });
      onChanged();
    } catch (error) {
      setStatus({ tone: 'error', text: describeActionError(error) });
    } finally {
      setSubmitting(false);
    }
  };
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <Button
          data-testid="f3-session-recover-btn"
          size="sm"
          variant="destructive"
          disabled={disabled}
          onClick={() => { void handleRecover(); }}
        >
          {submitting ? '提交中…' : '恢复异常轮转'}
        </Button>
        <code className="break-all text-[10px] text-muted">{rotationId}</code>
      </div>
      <SessionStatusLine testId="f3-session-recover-status" status={status} />
    </div>
  );
}

interface OwnerActionBarProps {
  detail: SessionDetailResponse;
  sessionId: string;
  activeProjectId?: string;
  canWrite: boolean;
  liveRevision: string | null;
  onReload: () => void;
  onDetailRefresh: () => void;
}

function OwnerActionBar({
  detail,
  sessionId,
  activeProjectId,
  canWrite,
  liveRevision,
  onReload,
  onDetailRefresh,
}: OwnerActionBarProps) {
  const checkpoint = asRecord(detail.semantic_checkpoint);
  const lineage = asRecord(detail.rotation_lineage);
  const checkpointId = asString(checkpoint.checkpoint_id);
  const anchorId = asString(checkpoint.anchor_id);
  const workspaceHead = isValidLiveRevision(checkpoint.workspace_head) ? checkpoint.workspace_head : null;
  const routingHead = isValidLiveRevision(liveRevision) ? liveRevision : null;
  const effectiveHead = routingHead ?? workspaceHead;
  const rotateHead = workspaceHead ?? effectiveHead;
  const aborted = isAbortedRotation(detail);
  const rotationId = aborted ? rotationIdOf(lineage) : '';
  const handleChanged = () => {
    onDetailRefresh();
    onReload();
  };
  return (
    <Card>
      <CardHeader>
        <CardTitle>所有者操作</CardTitle>
        <CardDescription>按当前会话前置条件执行续作、轮转或恢复异常轮转</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        {!canWrite && (
          <p className="text-[11px] text-muted">当前为只读视图或身份未确认，全部写操作已禁用。</p>
        )}
        <ContinueAction
          sessionId={sessionId}
          activeProjectId={activeProjectId}
          canWrite={canWrite}
          liveRevision={effectiveHead}
          onChanged={handleChanged}
        />
        <RotateAction
          sessionId={sessionId}
          activeProjectId={activeProjectId}
          canWrite={canWrite}
          liveRevision={rotateHead}
          checkpointId={checkpointId}
          anchorId={anchorId}
          onChanged={handleChanged}
        />
        {aborted && rotationId && (
          <RecoverAction
            rotationId={rotationId}
            sessionId={sessionId}
            activeProjectId={activeProjectId}
            canWrite={canWrite}
            onChanged={handleChanged}
          />
        )}
      </CardContent>
    </Card>
  );
}

function lifecycleRows(
  detail: SessionDetailResponse,
  session: Record<string, unknown>,
  redacted: boolean,
  bucket: unknown,
): KeyValueRow[] {
  const rows: KeyValueRow[] = [
    { label: '生命周期', value: bucketLabel(bucket) },
    { label: '项目编号', value: displayValue(session.project_id ?? detail.project_id, UNKNOWN) },
    { label: '注册时间', value: formatTime(session.registered_at) },
  ];
  if (redacted) {
    rows.push({ label: '内容授权', value: '只读脱敏' });
    return rows;
  }
  rows.push({ label: '状态', value: displayValue(session.status ?? session.state ?? session.lifecycle_state, UNKNOWN) });
  rows.push({ label: '源池', value: displayValue(session.pool, UNKNOWN) });
  rows.push({ label: '模型', value: displayValue(session.model, UNKNOWN) });
  rows.push({ label: '权限集', value: displayValue(session.permission_set, UNKNOWN) });
  rows.push({ label: '版本', value: displayValue(session.revision, UNKNOWN) });
  rows.push({ label: '原生会话编号', value: displayValue(session.native_session_id, UNKNOWN) });
  rows.push({ label: '持有者', value: displayValue(session.owner_actor_id, UNKNOWN) });
  const actors = asArray(session.authorized_actors);
  rows.push({ label: '已授权成员', value: actors.length > 0 ? actors.map((item) => displayValue(item, UNKNOWN)).join('、') : UNKNOWN });
  rows.push({ label: '已被会话替代', value: displayValue(session.superseded_by, '无') });
  return rows;
}

interface SheetContentProps {
  detail: SessionDetailResponse;
  sessionId: string;
  activeProjectId?: string;
  canWrite: boolean;
  liveRevision: string | null;
  onReload: () => void;
  onDetailRefresh: () => void;
}

function SheetContent({
  detail,
  sessionId,
  activeProjectId,
  canWrite,
  liveRevision,
  onReload,
  onDetailRefresh,
}: SheetContentProps) {
  const redacted = detail.content_redacted === true;
  const session = asRecord(detail.session);
  const bucket = detail.lifecycle_bucket ?? session.lifecycle_bucket;
  const messages = Array.isArray(detail.messages) ? detail.messages : [];
  const turns = Array.isArray(detail.turns)
    ? detail.turns
    : (Array.isArray(detail.linked_turns) ? detail.linked_turns : []);
  const grants = Array.isArray(detail.grants)
    ? detail.grants
    : (Array.isArray(detail.active_grants) ? detail.active_grants : []);
  const lease = asRecord(detail.lease);
  return (
    <div className="flex flex-col gap-4">
      {redacted && (
        <div
          role="status"
          className="rounded-md border border-warning/30 bg-warning/10 px-2.5 py-2 text-[11px] text-muted"
        >
          只读脱敏：当前调用方无权查看消息正文，相关敏感内容已按权限隐藏。
        </div>
      )}
      <SheetSection title="生命周期与元数据">
        <DetailList rows={lifecycleRows(detail, session, redacted, bucket)} />
      </SheetSection>
      <OwnerActionBar
        detail={detail}
        sessionId={sessionId}
        activeProjectId={activeProjectId}
        canWrite={canWrite}
        liveRevision={liveRevision}
        onReload={onReload}
        onDetailRefresh={onDetailRefresh}
      />
      <MessagesSection messages={messages} redacted={redacted} />
      <TurnsSection turns={turns} redacted={redacted} />
      <GrantsSection grants={grants} />
      <SheetSection title="租约状态">
        <LeaseBody lease={lease} />
      </SheetSection>
      <CheckpointSection checkpoint={asRecord(detail.semantic_checkpoint)} redacted={redacted} />
      <RotationSection
        lineage={asRecord(detail.rotation_lineage)}
        decision={asRecord(detail.rotation_decision)}
        redacted={redacted}
      />
    </div>
  );
}

export interface SessionDetailSheetProps {
  sessionId: string;
  activeProjectId?: string;
  canWrite: boolean;
  liveRevision: string | null;
  onClose: () => void;
  onReload: () => void;
}

export function SessionDetailSheet({
  sessionId,
  activeProjectId,
  canWrite,
  liveRevision,
  onClose,
  onReload,
}: SessionDetailSheetProps) {
  const [detail, setDetail] = React.useState<SessionDetailResponse | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const [tick, setTick] = React.useState(0);

  React.useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    fetchSessionDetail(sessionId, activeProjectId, controller.signal)
      .then((payload) => {
        if (!controller.signal.aborted) setDetail(payload);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || isAbortError(err)) return;
        setDetail(null);
        setError(describeLoadError(err));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [sessionId, activeProjectId, tick]);

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent
        data-testid="f3-session-sheet"
        placement="left"
        className="left-auto right-0 w-[min(94vw,760px)] rounded-l-xl rounded-r-none border-l border-border-subtle bg-surface"
      >
        <div className="flex max-h-[92vh] flex-col gap-4 overflow-y-auto p-4">
          <SheetHeader
            sessionId={sessionId}
            bucket={detail?.lifecycle_bucket}
            redacted={detail?.content_redacted === true}
          />
          {loading && !detail && (
            <p className="flex items-center gap-2 text-xs text-muted">
              <Loader2 className="h-4 w-4 animate-spin" />正在加载会话详情…
            </p>
          )}
          {error && (
            <div
              role="alert"
              className="flex flex-wrap items-center gap-2 rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger"
            >
              <span className="min-w-0 flex-1 break-words">会话详情加载失败：{error}</span>
              <Button size="sm" variant="outline" onClick={() => setTick((value) => value + 1)}>
                重试
              </Button>
            </div>
          )}
          {detail && (
            <SheetContent
              detail={detail}
              sessionId={sessionId}
              activeProjectId={activeProjectId}
              canWrite={canWrite}
              liveRevision={liveRevision}
              onReload={onReload}
              onDetailRefresh={() => setTick((value) => value + 1)}
            />
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
