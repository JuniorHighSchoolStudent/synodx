import type { DashboardSnapshot } from './api';

export interface ActionPendingSummary {
  known: boolean;
  openHelpCount: number;
  pendingApprovalCount: number;
  worktreeIsolated: boolean;
  totalPending: number;
}

export function computeActionPendingSummary(snapshot?: DashboardSnapshot): ActionPendingSummary {
  if (!snapshot) {
    return {
      known: false,
      openHelpCount: 0,
      pendingApprovalCount: 0,
      worktreeIsolated: false,
      totalPending: 0,
    };
  }
  const sync = snapshot.mobile_sync;
  const openHelpCount = typeof sync?.open_help_count === 'number'
    ? sync.open_help_count
    : (Array.isArray(sync?.open_help_requests) ? sync.open_help_requests.length : 0);
  const awaiting = snapshot.scheduler_safety?.awaiting_approval;
  const pendingApprovalCount = Array.isArray(awaiting) ? awaiting.length : 0;
  const worktreeIsolated = snapshot.scheduler_safety?.worktree_isolated === true;
  return {
    known: true,
    openHelpCount,
    pendingApprovalCount,
    worktreeIsolated,
    totalPending: openHelpCount + pendingApprovalCount + (worktreeIsolated ? 1 : 0),
  };
}

export function isVerifiedNonViewerForProject(
  snapshot: DashboardSnapshot | undefined,
  activeProjectId?: string,
): boolean {
  if (!snapshot) return false;
  if (snapshot.redacted === true || snapshot.viewer === true) return false;
  const snapId = typeof snapshot.project_id === 'string' ? snapshot.project_id.trim() : '';
  if (!snapId) return false;
  const projectId = typeof activeProjectId === 'string' ? activeProjectId.trim() : '';
  if (!projectId) return true;
  return snapId === projectId;
}

export function isExplicitViewer(snapshot?: DashboardSnapshot): boolean {
  return snapshot?.redacted === true || snapshot?.viewer === true;
}

export function isObserveOnlyProject(snapshot?: DashboardSnapshot): boolean {
  return snapshot?.config_view?.effective?.mode === 'observe';
}

export function dispatchStateOf(snapshot?: DashboardSnapshot): string {
  const value = snapshot?.mobile_sync?.dispatch_state;
  return typeof value === 'string' ? value : '';
}

export function dispatchStateLabel(snapshot?: DashboardSnapshot): string {
  const state = dispatchStateOf(snapshot);
  if (state === 'active') return '活跃运行';
  if (state === 'paused_draining') return '暂停收尾中';
  if (state === 'paused_quiescent') return '已静止暂停';
  return '未知';
}

export function readInboxRevision(snapshot?: DashboardSnapshot): number | null {
  const value = snapshot?.mobile_sync?.inbox_revision;
  return typeof value === 'number' && Number.isInteger(value) ? value : null;
}

export function costBalanceModeOf(snapshot?: DashboardSnapshot): string {
  const effective = snapshot?.config_view?.effective;
  const mode = effective?.cost_balance_mode ?? effective?.mode;
  return typeof mode === 'string' && mode.trim() ? mode.trim() : '未知';
}

const COST_BALANCE_MODE_LABELS: Record<string, string> = {
  free_first_weighted: '免费优先 · 权重均衡',
  weighted_then_cost: '权重优先 · 成本其次',
  strict_free_first: '严格免费优先',
  cost_first: '成本优先',
  free_first: '免费优先',
  weighted: '权重均衡',
};

export function costBalanceModeLabel(value: unknown): string {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw) return '未知';
  return COST_BALANCE_MODE_LABELS[raw] ?? COST_BALANCE_MODE_LABELS[raw.toLowerCase()] ?? raw;
}

const GC_HEALTH_LABELS: Record<string, string> = {
  complete_excluding_protected: '已巡检（受保护项豁免）',
  complete: '巡检完成',
  ok: '健康',
  healthy: '健康',
  stale: '待巡检',
  pending: '待巡检',
  degraded: '降级',
  failed: '异常',
  unknown: '未知',
  unknown_read_error: '状态读取失败',
  unknown_budget_exceeded: '巡检未完成（超出预算）',
};

export function gcHealthLabel(value: unknown): string {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw) return '未知';
  return GC_HEALTH_LABELS[raw] ?? GC_HEALTH_LABELS[raw.toLowerCase()] ?? raw;
}

export function createIdempotencyKey(prefix: string): string {
  const base = prefix.trim() || 'ui';
  const randomPart = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : [
      Date.now().toString(36),
      Math.random().toString(36).slice(2, 10),
      Math.random().toString(36).slice(2, 10),
    ].join('-');
  return `${base}-${randomPart}`;
}
