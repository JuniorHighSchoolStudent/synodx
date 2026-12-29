import * as React from 'react';
import { Layers } from 'lucide-react';
import { ApiError } from '../../lib/api';
import { asArray, asRecord, cn, displayCount, displayValue, UNKNOWN } from '../../lib/utils';
import {
  cancelTurn,
  type SessionsListResponse,
  type TaskTurnRow,
  type TurnsResponse,
} from '../../lib/workbenchApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import { EmptyStateBox } from '../ui/form-primitives';
import { SessionDetailSheet } from './SessionDetailSheet';

export type BucketKey = 'all' | 'active' | 'resumable' | 'gc_candidate' | 'unknown';

interface ActionStatus {
  tone: 'ok' | 'error';
  text: string;
}

const BUCKETS: Array<{ key: BucketKey; label: string; testId: string }> = [
  { key: 'all', label: '全部', testId: 'f3-bucket-all' },
  { key: 'active', label: '活跃', testId: 'f3-bucket-active' },
  { key: 'resumable', label: '可续作', testId: 'f3-bucket-resumable' },
  { key: 'gc_candidate', label: '待回收', testId: 'f3-bucket-gc_candidate' },
  { key: 'unknown', label: '未知', testId: 'f3-bucket-unknown' },
];

function asString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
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

function turnStatusVariant(value: unknown): 'default' | 'success' | 'warning' | 'danger' | 'outline' {
  const key = asString(value);
  if (key === 'completed' || key === 'succeeded') return 'success';
  if (key === 'running') return 'default';
  if (key === 'awaiting_approval' || key === 'queued' || key === 'paused') return 'warning';
  if (key === 'failed' || key === 'blocked') return 'danger';
  return 'outline';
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

function describeCancelError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 409) return `取消冲突（409 ${error.code}）：回合状态已变化，请刷新后重试`;
    if (error.status === 403) return `无权限取消回合（403 ${error.code}）`;
    return `${error.message}（${error.status} / ${error.code}）`;
  }
  return error instanceof Error ? error.message : '取消失败';
}

function bucketOf(row: Record<string, unknown>): string {
  const direct = asString(row.lifecycle_bucket) || asString(row.bucket);
  return direct || 'unknown';
}

function bucketCountText(sessionsData: SessionsListResponse | null, bucket: BucketKey): string {
  if (!sessionsData) return UNKNOWN;
  if (bucket === 'all') {
    return typeof sessionsData.total === 'number' && Number.isFinite(sessionsData.total)
      ? String(sessionsData.total)
      : UNKNOWN;
  }
  const counts = sessionsData.bucket_counts;
  if (counts && typeof counts[bucket] === 'number' && Number.isFinite(counts[bucket])) {
    return String(counts[bucket]);
  }
  return '0';
}

function SessionStatusLine({ status }: { status: ActionStatus | null }) {
  return (
    <div
      data-testid="f3-turn-status"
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

function SessionRow({
  row,
  onOpen,
}: {
  row: Record<string, unknown>;
  onOpen: (sessionId: string) => void;
}) {
  const sessionId = asString(row.session_id);
  const bucket = bucketOf(row);
  const redacted = row.content_redacted === true;
  const poolModel = redacted
    ? '脱敏'
    : `${displayValue(row.pool, UNKNOWN)} / ${displayValue(row.model, UNKNOWN)}`;
  const turnCount = redacted && row.turn_count === undefined
    ? '脱敏'
    : displayCount(row.turn_count);
  return (
    <div
      data-testid="f3-session-row"
      data-session-id={sessionId}
      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border-subtle bg-surface-muted/40 px-3 py-2.5"
    >
      <div className="flex min-w-0 flex-col gap-1">
        <div className="flex flex-wrap items-center gap-1.5">
          <code className="break-all text-xs font-medium">{sessionId || UNKNOWN}</code>
          <Badge variant={bucketVariant(bucket)}>{bucketLabel(bucket)}</Badge>
          {redacted && <Badge variant="warning">只读脱敏</Badge>}
        </div>
        <div className="flex flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-muted">
          <span>源池 / 模型：{poolModel}</span>
          <span>回合数：{turnCount}</span>
        </div>
      </div>
      <Button
        data-testid="f3-session-open-btn"
        size="sm"
        variant="outline"
        disabled={!sessionId}
        onClick={() => onOpen(sessionId)}
      >
        查看详情
      </Button>
    </div>
  );
}

function TurnRow({
  turn,
  cancelDisabled,
  onCancel,
}: {
  turn: TaskTurnRow;
  cancelDisabled: boolean;
  onCancel: (turnId: string) => void;
}) {
  const turnId = asString(turn.turn_id);
  const status = asString(turn.status);
  const canCancel = status === 'queued' || status === 'running' || status === 'awaiting_approval';
  return (
    <tr data-testid="f3-turn-row" data-turn-id={turnId} className="border-t border-border-subtle">
      <td className="max-w-[220px] break-all px-2 py-1.5 font-mono text-[11px]">{turnId || UNKNOWN}</td>
      <td className="px-2 py-1.5">
        <Badge variant={turnStatusVariant(status)}>{turnStatusLabel(status)}</Badge>
      </td>
      <td className="whitespace-nowrap px-2 py-1.5 text-[11px]">{turnModeLabel(turn.mode)}</td>
      <td className="whitespace-nowrap px-2 py-1.5 text-[11px] text-muted">
        {formatDuration(turn.duration_ms)}
      </td>
      <td className="whitespace-nowrap px-2 py-1.5 text-right">
        {canCancel ? (
          <Button
            data-testid="f3-turn-cancel-btn"
            size="sm"
            variant="destructive"
            disabled={cancelDisabled || !turnId}
            onClick={() => onCancel(turnId)}
          >
            取消回合
          </Button>
        ) : (
          <span className="text-[11px] text-muted">—</span>
        )}
      </td>
    </tr>
  );
}

function TurnsTable({
  turnsData,
  canWrite,
  cancellingId,
  onCancel,
}: {
  turnsData: TurnsResponse | null;
  canWrite: boolean;
  cancellingId: string | null;
  onCancel: (turnId: string) => void;
}) {
  if (!turnsData) return <p className="text-xs text-muted">正在加载近期回合…</p>;
  const turns = Array.isArray(turnsData.turns) ? turnsData.turns : [];
  return (
    <div className="overflow-x-auto rounded-md border border-border-subtle">
      <table data-testid="f3-turns-table" className="w-full text-left text-xs">
        <thead>
          <tr className="bg-surface-muted text-[10px] text-muted">
            <th className="px-2 py-1.5 font-medium">回合编号</th>
            <th className="px-2 py-1.5 font-medium">状态</th>
            <th className="px-2 py-1.5 font-medium">模式</th>
            <th className="px-2 py-1.5 font-medium">耗时</th>
            <th className="px-2 py-1.5 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          {turns.length === 0 ? (
            <tr className="border-t border-border-subtle">
              <td colSpan={5} className="px-3 py-6 text-center text-xs text-muted">
                暂无近期回合记录
              </td>
            </tr>
          ) : (
            turns.map((turn, index) => (
              <TurnRow
                key={asString(turn.turn_id) || `turn-${index}`}
                turn={turn}
                cancelDisabled={!canWrite || cancellingId !== null}
                onCancel={onCancel}
              />
            ))
          )}
        </tbody>
      </table>
    </div>
  );
}

function BucketStrip({
  bucket,
  sessionsData,
  onChange,
}: {
  bucket: BucketKey;
  sessionsData: SessionsListResponse | null;
  onChange: (bucket: BucketKey) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {BUCKETS.map((item) => {
        const active = bucket === item.key;
        return (
          <Button
            key={item.key}
            data-testid={item.testId}
            size="sm"
            variant="outline"
            aria-pressed={active}
            className={cn(
              active
                ? 'border-foreground/35 bg-surface-muted/80 font-medium text-foreground'
                : 'border-border-subtle bg-transparent text-muted hover:bg-surface-muted hover:text-foreground',
            )}
            onClick={() => onChange(item.key)}
          >
            {item.label} {bucketCountText(sessionsData, item.key)}
          </Button>
        );
      })}
    </div>
  );
}

function SessionsPaginationFooter({
  rows,
  sessionsData,
  hasMoreSessions,
  loadingMoreSessions,
  onLoadMore,
}: {
  rows: Array<Record<string, unknown>>;
  sessionsData: SessionsListResponse | null;
  hasMoreSessions: boolean;
  loadingMoreSessions: boolean;
  onLoadMore?: () => void;
}) {
  if (!sessionsData) return null;
  const total = typeof sessionsData.total === 'number' && Number.isFinite(sessionsData.total)
    ? String(sessionsData.total)
    : UNKNOWN;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle pt-2">
      <span data-testid="f3-sessions-loaded-count" className="text-[11px] text-muted">
        已加载 {rows.length} / 共 {total} 条
      </span>
      {hasMoreSessions && (
        <Button
          data-testid="f3-sessions-load-more"
          size="sm"
          variant="outline"
          disabled={loadingMoreSessions}
          aria-busy={loadingMoreSessions}
          onClick={() => onLoadMore?.()}
        >
          加载更多会话
        </Button>
      )}
    </div>
  );
}

function SessionsListCard({
  sessionsData,
  rows,
  filteredRows,
  hasMoreSessions,
  loadingMoreSessions,
  onLoadMore,
  onOpen,
}: {
  sessionsData: SessionsListResponse | null;
  rows: Array<Record<string, unknown>>;
  filteredRows: Array<Record<string, unknown>>;
  hasMoreSessions: boolean;
  loadingMoreSessions: boolean;
  onLoadMore?: () => void;
  onOpen: (sessionId: string) => void;
}) {
  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle>会话列表</CardTitle>
          <CardDescription>按生命周期分组查看会话并打开详情抽屉</CardDescription>
        </div>
        <Badge variant="outline">
          {sessionsData ? `${filteredRows.length} / ${rows.length}` : UNKNOWN}
        </Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-2">
        {!sessionsData ? (
          <p className="text-xs text-muted">正在加载会话列表…</p>
        ) : filteredRows.length === 0 ? (
          <EmptyStateBox
            icon={Layers}
            title="当前筛选条件下暂无会话"
            hint="发起回合派发或切换上方生命周期分组后，会话上下文将在此聚合"
            className="py-5"
          />
        ) : (
          filteredRows.map((row, index) => (
            <SessionRow
              key={asString(row.session_id) || `session-${index}`}
              row={row}
              onOpen={onOpen}
            />
          ))
        )}
        <SessionsPaginationFooter
          rows={rows}
          sessionsData={sessionsData}
          hasMoreSessions={hasMoreSessions}
          loadingMoreSessions={loadingMoreSessions}
          onLoadMore={onLoadMore}
        />
      </CardContent>
    </Card>
  );
}

export interface SessionsPanelProps {
  activeProjectId?: string;
  canWrite: boolean;
  sessionsData: SessionsListResponse | null;
  turnsData: TurnsResponse | null;
  liveRevision: string | null;
  loadingMoreSessions?: boolean;
  hasMoreSessions?: boolean;
  onLoadMore?: () => void;
  onBucketChange?: (bucket: BucketKey) => void;
  onReload: () => void;
}

export function SessionsPanel({
  activeProjectId,
  canWrite,
  sessionsData,
  turnsData,
  liveRevision,
  loadingMoreSessions = false,
  hasMoreSessions = false,
  onLoadMore,
  onBucketChange,
  onReload,
}: SessionsPanelProps) {
  const [bucket, setBucket] = React.useState<BucketKey>('all');
  const [selectedSessionId, setSelectedSessionId] = React.useState<string | null>(null);
  const [cancellingId, setCancellingId] = React.useState<string | null>(null);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);
  const rows = asArray(sessionsData?.sessions).map(asRecord);
  const filteredRows = rows.filter((row) => (bucket === 'all' ? true : bucketOf(row) === bucket));

  React.useEffect(() => {
    if (bucket === 'all' || !sessionsData) return;
    onBucketChange?.(bucket);
  }, [bucket, sessionsData, onBucketChange]);

  const handleBucketChange = (next: BucketKey) => {
    setBucket(next);
    onBucketChange?.(next);
  };

  const handleCancel = async (turnId: string) => {
    if (!canWrite || cancellingId || !turnId) return;
    setCancellingId(turnId);
    setStatus(null);
    try {
      await cancelTurn(turnId, 'cancelled_by_user', activeProjectId);
      setStatus({ tone: 'ok', text: `已提交取消回合：${turnId}` });
      onReload();
    } catch (error) {
      setStatus({ tone: 'error', text: describeCancelError(error) });
    } finally {
      setCancellingId(null);
    }
  };

  return (
    <div className="flex flex-col gap-4" data-testid="f3-sessions-panel">
      <BucketStrip bucket={bucket} sessionsData={sessionsData} onChange={handleBucketChange} />
      <SessionsListCard
        sessionsData={sessionsData}
        rows={rows}
        filteredRows={filteredRows}
        hasMoreSessions={hasMoreSessions}
        loadingMoreSessions={loadingMoreSessions}
        onLoadMore={onLoadMore}
        onOpen={setSelectedSessionId}
      />
      <Card>
        <CardHeader>
          <CardTitle>近期回合</CardTitle>
          <CardDescription>非终态回合可由已确认身份的调用方取消</CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-2">
          <TurnsTable
            turnsData={turnsData}
            canWrite={canWrite}
            cancellingId={cancellingId}
            onCancel={(turnId) => { void handleCancel(turnId); }}
          />
          <SessionStatusLine status={status} />
        </CardContent>
      </Card>
      {selectedSessionId && (
        <SessionDetailSheet
          key={`${activeProjectId ?? ''}::${selectedSessionId}`}
          sessionId={selectedSessionId}
          activeProjectId={activeProjectId}
          canWrite={canWrite}
          liveRevision={liveRevision}
          onClose={() => setSelectedSessionId(null)}
          onReload={onReload}
        />
      )}
    </div>
  );
}
