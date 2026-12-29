import { Activity, Archive, CheckCircle2, Database, ShieldAlert, ShieldCheck, Zap } from 'lucide-react';
import type { DashboardSnapshot } from '../lib/api';
import { asArray, asRecord, displayCount, displayValue, UNKNOWN } from '../lib/utils';
import {
  computeActionPendingSummary,
  costBalanceModeLabel,
  costBalanceModeOf,
  dispatchStateLabel,
  gcHealthLabel,
  isExplicitViewer,
  type ActionPendingSummary,
} from '../lib/workbenchMetrics';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../components/ui/card';
import { EmptyStateBox } from '../components/ui/form-primitives';
import { WorkbenchActiveTasksCard } from '../components/workbench/WorkbenchActiveTasksCard';
import { WorkbenchQuickControlCard } from '../components/workbench/WorkbenchQuickControlCard';
import { KpiCard } from './KpiCard';
import { ViewShell } from './ViewShell';

export interface WorkbenchViewProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  isLoading: boolean;
  error?: string | null;
  refreshToken?: number;
  onRefresh: () => void;
  onOpenTasks: (tab: 'inbox' | 'sessions') => void;
  onOpenFlowTask: (taskKey: string, runVersion: string) => void;
  onOpenFlowPanorama?: () => void;
}

function pendingHint(pending: ActionPendingSummary): string {
  if (!pending.known) return '等待实时快照';
  const base = `求助 ${pending.openHelpCount} · 审批 ${pending.pendingApprovalCount}`;
  return pending.worktreeIsolated ? `${base} · 工作树隔离` : base;
}

function activePoolSummary(snapshot?: DashboardSnapshot): { value: string; hint: string } {
  const pools = snapshot?.pools;
  if (Array.isArray(pools)) {
    if (pools.length === 0) return { value: UNKNOWN, hint: '未获取到源池配置' };
    const allowed = pools.filter((item) => item.allowed === true).length;
    return { value: `${allowed} / ${pools.length}`, hint: '允许使用 / 已配置源池' };
  }
  if (pools && typeof pools === 'object') {
    const poolCount = pools.pool_count;
    const allowedCount = pools.allowed_count;
    if (
      typeof poolCount === 'number'
      && Number.isFinite(poolCount)
      && poolCount > 0
      && typeof allowedCount === 'number'
      && Number.isFinite(allowedCount)
    ) {
      return { value: `${allowedCount} / ${poolCount}`, hint: '允许使用 / 已配置源池' };
    }
  }
  return { value: UNKNOWN, hint: '未获取到源池配置' };
}

function gcSummary(snapshot?: DashboardSnapshot): { value: string; hint: string; raw: string } {
  const gc = snapshot?.gc_health;
  if (!gc) return { value: UNKNOWN, hint: '未获取到 GC 指标', raw: '' };
  const raw = typeof gc.metrics_status === 'string' ? gc.metrics_status.trim() : '';
  return {
    value: gcHealthLabel(raw),
    hint: `可恢复 ${displayCount(gc.resumable_count)} · 可回收 ${displayCount(gc.gc_candidate_count)}`,
    raw,
  };
}

function summaryLabel(item: unknown, index: number): string {
  const row = asRecord(item);
  return displayValue(row.title ?? row.summary ?? row.message ?? row.label ?? row.name, `条目 ${index + 1}`);
}

function alertLinesOf(snapshot?: DashboardSnapshot): string[] {
  const lines: string[] = [];
  for (const item of asArray(snapshot?.simple_mode_view?.safety_alerts)) {
    const row = asRecord(item);
    const text = displayValue(row.title ?? row.message ?? row.summary, '');
    if (text) lines.push(text);
  }
  for (const item of asArray(snapshot?.scheduler_safety?.blocked_errors)) {
    if (typeof item === 'string' && item.trim()) lines.push(item.trim());
  }
  return lines;
}

function RecentResultsCard({ snapshot }: { snapshot?: DashboardSnapshot }) {
  const recent = asArray(snapshot?.simple_mode_view?.recent_results);
  return (
    <Card data-testid="f3-recent-results-card">
      <CardHeader>
        <CardTitle>近期交付与结果</CardTitle>
        <CardDescription>最近任务的归档交付与结果摘要</CardDescription>
      </CardHeader>
      <CardContent>
        {!snapshot ? (
          <p className="text-xs text-muted">等待实时快照…</p>
        ) : recent.length === 0 ? (
          <EmptyStateBox
            icon={Archive}
            title="暂无额外归档的交付记录"
            hint="正式闭环切片或阶段交付归档后，摘要条目将在此聚合"
            className="py-4"
          />
        ) : (
          <ul className="space-y-1.5 text-xs">
            {recent.slice(0, 6).map((item, index) => (
              <li key={index} className="truncate rounded-md border border-border-subtle px-2.5 py-1.5 text-muted">
                {summaryLabel(item, index)}
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

interface PendingSummaryCardProps {
  pending: ActionPendingSummary;
  snapshot?: DashboardSnapshot;
  onOpenTasks: (tab: 'inbox' | 'sessions') => void;
}

function PendingSummaryCard({ pending, snapshot, onOpenTasks }: PendingSummaryCardProps) {
  const alerts = alertLinesOf(snapshot).slice(0, 4);
  const count = (value: number) => (pending.known ? String(value) : UNKNOWN);
  const isolationText = pending.known ? (pending.worktreeIsolated ? '是' : '否') : UNKNOWN;
  return (
    <Card data-testid="f3-pending-summary-card">
      <CardHeader className="flex-row items-center justify-between gap-2">
        <div>
          <CardTitle>待处理动作概览</CardTitle>
          <CardDescription>待答复求助、待审批回合与工作树隔离</CardDescription>
        </div>
        <Badge variant={pending.known && pending.totalPending > 0 ? 'warning' : 'outline'}>
          {pending.known ? `${pending.totalPending} 项` : UNKNOWN}
        </Badge>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <dl className="grid grid-cols-3 gap-2 text-xs">
          <div className="rounded-md border border-border-subtle bg-surface-muted px-2.5 py-2">
            <dt className="text-[10px] text-muted">待答复求助</dt>
            <dd className="mt-0.5 text-base font-semibold">{count(pending.openHelpCount)}</dd>
          </div>
          <div className="rounded-md border border-border-subtle bg-surface-muted px-2.5 py-2">
            <dt className="text-[10px] text-muted">待审批回合</dt>
            <dd className="mt-0.5 text-base font-semibold">{count(pending.pendingApprovalCount)}</dd>
          </div>
          <div className="rounded-md border border-border-subtle bg-surface-muted px-2.5 py-2">
            <dt className="text-[10px] text-muted">工作树隔离</dt>
            <dd className="mt-0.5 text-base font-semibold">{isolationText}</dd>
          </div>
        </dl>
        {alerts.length > 0 ? (
          <ul className="space-y-1.5 text-xs">
            {alerts.map((line, index) => (
              <li key={index} className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning/10 px-2.5 py-2">
                <span className="mt-1 h-1.5 w-1.5 shrink-0 rounded-full bg-warning" />
                <span className="min-w-0 break-words">{line}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="flex items-center gap-1.5 text-xs text-muted">
            <CheckCircle2 className="h-3.5 w-3.5 text-success" />
            {snapshot ? '当前无安全提醒' : '等待实时快照…'}
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          <Button data-testid="f3-goto-inbox" size="sm" onClick={() => onOpenTasks('inbox')}>
            前往待办与审批
          </Button>
          <Button data-testid="f3-goto-sessions" variant="outline" size="sm" onClick={() => onOpenTasks('sessions')}>
            查看会话与回合
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}

export function WorkbenchView({
  snapshot,
  activeProjectId,
  isLoading,
  error,
  refreshToken,
  onRefresh,
  onOpenTasks,
  onOpenFlowTask,
  onOpenFlowPanorama,
}: WorkbenchViewProps) {
  const pending = computeActionPendingSummary(snapshot);
  const pools = activePoolSummary(snapshot);
  const gc = gcSummary(snapshot);
  const rawCostMode = costBalanceModeOf(snapshot);
  const costModeText = costBalanceModeLabel(rawCostMode);
  const projectKey = activeProjectId ?? 'all';
  return (
    <ViewShell
      title="工作台"
      description="实时快照总览 · 待处理动作、活跃任务与运行控制"
      activeProjectId={activeProjectId}
      snapshot={snapshot}
      isLoading={isLoading}
      error={error}
    >
      {isExplicitViewer(snapshot) && (
        <div
          data-testid="f3-viewer-readonly-banner"
          className="flex items-start gap-2 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2.5 text-xs text-muted"
        >
          <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" />
          <span>当前为只读（viewer）视图：全部写操作已禁用，敏感字段由服务端脱敏。</span>
        </div>
      )}
      <section data-testid="f3-workbench-kpis" className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <div data-testid="f3-kpi-pending">
          <KpiCard
            label="待处理审批与求助"
            value={pending.known ? String(pending.totalPending) : UNKNOWN}
            hint={pendingHint(pending)}
            icon={<ShieldAlert className="h-3.5 w-3.5" />}
          />
        </div>
        <div data-testid="f3-kpi-pools">
          <KpiCard
            label="活跃源池"
            value={pools.value}
            hint={pools.hint}
            icon={<Database className="h-3.5 w-3.5" />}
          />
        </div>
        <div
          data-testid="f3-kpi-dispatch"
          title={rawCostMode && rawCostMode !== UNKNOWN ? `成本均衡模式原码：${rawCostMode}` : undefined}
        >
          <KpiCard
            label="调度与派发态"
            value={dispatchStateLabel(snapshot)}
            hint={`成本均衡模式 ${costModeText}`}
            icon={<Zap className="h-3.5 w-3.5" />}
          />
        </div>
        <div
          data-testid="f3-kpi-gc"
          title={gc.raw ? `GC 状态原码：${gc.raw}` : undefined}
        >
          <KpiCard
            label="GC 健康"
            value={gc.value}
            hint={gc.hint}
            icon={<Activity className="h-3.5 w-3.5" />}
          />
        </div>
      </section>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
        <div className="flex min-w-0 flex-col gap-4">
          <WorkbenchActiveTasksCard
            key={`tasks-${projectKey}`}
            activeProjectId={activeProjectId}
            snapshot={snapshot}
            refreshToken={refreshToken}
            onOpenFlowTask={onOpenFlowTask}
            onOpenFlowPanorama={onOpenFlowPanorama}
          />
          <RecentResultsCard snapshot={snapshot} />
        </div>
        <div className="flex min-w-0 flex-col gap-4">
          <PendingSummaryCard pending={pending} snapshot={snapshot} onOpenTasks={onOpenTasks} />
          <WorkbenchQuickControlCard
            key={`control-${projectKey}`}
            snapshot={snapshot}
            activeProjectId={activeProjectId}
            refreshToken={refreshToken}
            onRefresh={onRefresh}
          />
        </div>
      </div>
    </ViewShell>
  );
}
