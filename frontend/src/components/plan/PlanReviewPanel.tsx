import * as React from 'react';
import { AlertTriangle, FileCheck2, Loader2, Search } from 'lucide-react';
import {
  fetchPlanReviewDetail, fetchPlanReviews,
  type PlanListItem, type PlanReviewDetailResponse, type PlanReviewsResponse,
} from '../../lib/planReviewApi';
import { UNKNOWN } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { EmptyStateBox } from '../ui/form-primitives';
import { planStateLabel, planStateTone } from '../trace/format';
import {
  BlindIsolationBanner, DetailStatusFlags, isBlindR1Isolated,
  listedSha256s, PlanDetailBody, VersionSelector,
} from './PlanDetailPane';
import { PlanReviewLaunchCard } from './PlanReviewLaunchCard';

interface BoundPlanDetail {
  key: string;
  data: PlanReviewDetailResponse;
}

interface PlanEntry {
  plan: PlanListItem;
  index: number;
}

interface PlanGroup {
  family: string;
  entries: PlanEntry[];
}

function usePlanList(projectId: string | undefined, refreshToken?: number) {
  const [data, setData] = React.useState<PlanReviewsResponse | null>(null);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const projectKey = projectId ?? '';
  React.useEffect(() => {
    setData(null);
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    fetchPlanReviews(projectId, { limit: 128 }, controller.signal)
      .then((response) => { if (!controller.signal.aborted) setData(response); })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          setData(null);
          setError(err instanceof Error ? err.message : '评审列表加载失败');
        }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [projectKey, projectId, refreshToken]);
  return { data, loading, error };
}

function usePlanDetail(
  projectId: string | undefined,
  planId: string | null,
  planSha256: string | undefined,
  refreshToken?: number,
) {
  const [bound, setBound] = React.useState<BoundPlanDetail | null>(null);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const detailKey = `${projectId ?? ''}::${planId ?? ''}::${planSha256 ?? ''}`;
  React.useEffect(() => {
    if (!planId) {
      setBound(null);
      setError(null);
      return;
    }
    const controller = new AbortController();
    setBound(null);
    setLoading(true);
    setError(null);
    fetchPlanReviewDetail(projectId, planId, { planSha256 }, controller.signal)
      .then((response) => { if (!controller.signal.aborted) setBound({ key: detailKey, data: response }); })
      .catch((err: unknown) => {
        if (!controller.signal.aborted) {
          setBound(null);
          setError(err instanceof Error ? err.message : '评审详情加载失败');
        }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [projectId, planId, planSha256, detailKey, refreshToken]);
  return {
    detail: bound && bound.key === detailKey ? bound.data : null,
    loading,
    error,
  };
}

function planFamilyKey(planId: string): string {
  return planId.replace(/-v\d+(?:\.\d+)*$/i, '');
}

function planVersionParts(planId: string): number[] {
  const match = /-v(\d+(?:\.\d+)*)$/i.exec(planId);
  if (!match) return [];
  return match[1].split('.').map((part) => Number.parseInt(part, 10));
}

function compareVersions(a: number[], b: number[]): number {
  const length = Math.max(a.length, b.length);
  for (let index = 0; index < length; index += 1) {
    const delta = (a[index] ?? 0) - (b[index] ?? 0);
    if (delta !== 0) return delta;
  }
  return 0;
}

function isNewerPlan(
  plan: PlanListItem,
  index: number,
  version: number[],
  current: { plan: PlanListItem; index: number; version: number[] },
): boolean {
  const cmp = compareVersions(version, current.version);
  if (cmp !== 0) return cmp > 0;
  const planSuperseded = plan.state === 'superseded';
  const currentSuperseded = current.plan.state === 'superseded';
  if (planSuperseded !== currentSuperseded) return !planSuperseded;
  return index > current.index;
}

function computeHiddenSuperseded(plans: PlanListItem[]): Set<number> {
  const latestByFamily = new Map<string, { plan: PlanListItem; index: number; version: number[] }>();
  plans.forEach((plan, index) => {
    const id = plan.plan_id ?? '';
    const family = planFamilyKey(id);
    const version = planVersionParts(id);
    const current = latestByFamily.get(family);
    if (!current || isNewerPlan(plan, index, version, current)) {
      latestByFamily.set(family, { plan, index, version });
    }
  });
  const hidden = new Set<number>();
  plans.forEach((plan, index) => {
    if (plan.state !== 'superseded') return;
    const latest = latestByFamily.get(planFamilyKey(plan.plan_id ?? ''));
    if (latest && latest.index !== index) hidden.add(index);
  });
  return hidden;
}

function groupPlanEntries(entries: PlanEntry[]): PlanGroup[] {
  const groups = new Map<string, PlanGroup>();
  for (const entry of entries) {
    const family = planFamilyKey(entry.plan.plan_id ?? '');
    const existing = groups.get(family);
    if (existing) existing.entries.push(entry);
    else groups.set(family, { family, entries: [entry] });
  }
  return Array.from(groups.values());
}

export interface PlanListRowProps {
  plan: PlanListItem;
  selected: boolean;
  onSelect: (plan: PlanListItem) => void;
}

export function PlanListRow({ plan, selected, onSelect }: PlanListRowProps) {
  const label = plan.plan_id || UNKNOWN;
  return (
    <button
      type="button"
      data-testid="f1-plan-item"
      data-plan-id={plan.plan_id ?? ''}
      aria-pressed={selected}
      className={`relative w-full rounded-md border px-2.5 py-2 pl-3 text-left transition-colors hover:bg-surface-muted ${
        selected ? 'border-accent/30 bg-accent/5' : 'border-border-subtle bg-surface'
      }`}
      onClick={() => onSelect(plan)}
    >
      {selected && (
        <span aria-hidden="true" className="absolute bottom-2 left-1 top-2 w-0.5 rounded-full bg-accent" />
      )}
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="min-w-0 flex-1 truncate text-xs font-medium" title={label}>{label}</span>
        {plan.conflicting === true && <Badge variant="danger">版本冲突</Badge>}
      </div>
      <div className="mt-1 flex flex-wrap gap-1.5">
        <Badge variant={planStateTone(plan.state)} className="text-[10px]">
          {planStateLabel(plan.state)}
        </Badge>
        <Badge variant={plan.has_approval_receipt ? 'success' : 'outline'} className="text-[10px]">
          {plan.has_approval_receipt ? '批准回执' : '无回执'}
        </Badge>
        {plan.redacted === true && <Badge variant="warning" className="text-[10px]">只读脱敏</Badge>}
      </div>
    </button>
  );
}

interface PlanListPanelProps {
  data: PlanReviewsResponse | null;
  plans: PlanListItem[];
  entries: PlanEntry[];
  hidden: Set<number>;
  showSuperseded: boolean;
  activePlanId: string | null;
  q: string;
  loading: boolean;
  error: string | null;
  onQChange: (value: string) => void;
  onToggleSuperseded: () => void;
  onSelect: (plan: PlanListItem) => void;
}

function PlanListPanel({
  data, plans, entries, hidden, showSuperseded, activePlanId, q, loading, error,
  onQChange, onToggleSuperseded, onSelect,
}: PlanListPanelProps) {
  const visibleEntries = entries.filter((entry) => showSuperseded || !hidden.has(entry.index));
  const groups = groupPlanEntries(visibleEntries);
  const hiddenCount = hidden.size;
  return (
    <div className="flex flex-col gap-2.5 rounded-xl border border-border-subtle bg-surface p-3.5 shadow-[var(--synodx-shadow)]" data-testid="f1-plan-list">
      <div className="relative">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
        <input
          type="search"
          value={q}
          onChange={(event) => onQChange(event.target.value)}
          placeholder="搜索方案计划 ID…"
          className="h-8 w-full rounded-lg border border-border-subtle bg-surface pl-8 pr-2.5 text-xs transition-colors hover:border-border-strong focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/20"
        />
      </div>
      <button
        type="button"
        data-testid="f4-plan-show-superseded"
        aria-pressed={showSuperseded}
        disabled={hiddenCount === 0}
        className={`inline-flex h-7 items-center justify-center rounded-lg border px-2.5 text-[11px] transition-colors disabled:opacity-50 ${
          showSuperseded
            ? 'border-accent/40 bg-accent/10 font-medium text-foreground'
            : 'border-border-subtle bg-surface-muted/40 text-muted hover:border-border-strong hover:text-foreground'
        }`}
        onClick={onToggleSuperseded}
      >
        {showSuperseded ? `隐藏历史替代版本（${hiddenCount}）` : `显示历史替代版本（${hiddenCount}）`}
      </button>
      {data?.complete_scan === false && (
        <div className="rounded-lg border border-warning/30 bg-warning/10 px-2.5 py-1.5 text-[10px] text-warning">
          账本扫描未完成 · 冲突 {data.conflicting_plan_count ?? UNKNOWN} 项
        </div>
      )}
      {error && <div className="text-[11px] text-danger">{error}</div>}
      {plans.length === 0 && !loading ? (
        <EmptyStateBox
          icon={FileCheck2}
          title="当前项目暂无方案交叉评审记录"
          hint="发起双轮盲审方案交叉评审后，各席位结论与批准回执将在此归档"
          className="py-8"
        />
      ) : (
        <div className="flex max-h-[540px] flex-col gap-1.5 overflow-y-auto pr-0.5">
          {groups.map((group) => (
            <div key={group.family} className="flex flex-col gap-1.5">
              <div className="mt-0.5 text-[10px] font-medium text-muted" title={group.family}>
                {group.family}（{group.entries.length}）
              </div>
              {group.entries.map(({ plan, index }) => (
                <PlanListRow
                  key={`${plan.plan_id ?? 'plan'}-${index}`}
                  plan={plan}
                  selected={plan.plan_id === activePlanId}
                  onSelect={onSelect}
                />
              ))}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export interface PlanReviewPanelProps {
  projectId?: string;
  refreshToken?: number;
}

export function PlanReviewPanel({ projectId, refreshToken }: PlanReviewPanelProps) {
  const [q, setQ] = React.useState('');
  const [selectedPlanId, setSelectedPlanId] = React.useState<string | null>(null);
  const [planSha256, setPlanSha256] = React.useState<string | undefined>(undefined);
  const [showSuperseded, setShowSuperseded] = React.useState(false);
  const [localBump, setLocalBump] = React.useState(0);
  const effectiveToken = (refreshToken ?? 0) + localBump;
  const { data, loading, error } = usePlanList(projectId, effectiveToken);
  const plans = data?.plans ?? [];
  const hidden = React.useMemo(() => computeHiddenSuperseded(plans), [plans]);
  const needle = q.trim().toLowerCase();
  const entries: PlanEntry[] = plans
    .map((plan, index) => ({ plan, index }))
    .filter(({ plan }) => !needle || (plan.plan_id ?? '').toLowerCase().includes(needle));
  const visibleEntries = entries.filter((entry) => showSuperseded || !hidden.has(entry.index));
  const activePlanId = selectedPlanId && plans.some((plan) => plan.plan_id === selectedPlanId)
    ? selectedPlanId
    : visibleEntries[0]?.plan.plan_id ?? plans[0]?.plan_id ?? null;
  const { detail, loading: detailLoading, error: detailError } = usePlanDetail(
    projectId, activePlanId, planSha256, effectiveToken,
  );

  React.useEffect(() => {
    setSelectedPlanId(null);
    setPlanSha256(undefined);
    setShowSuperseded(false);
  }, [projectId]);

  React.useEffect(() => {
    setPlanSha256(undefined);
  }, [activePlanId]);

  return (
    <div className="flex flex-col gap-3.5">
      <PlanReviewLaunchCard
        projectId={projectId}
        onCompleted={(newPlanId) => {
          setLocalBump((v) => v + 1);
          setSelectedPlanId(newPlanId);
          setPlanSha256(undefined);
        }}
      />
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[320px_minmax(0,1fr)]">
        <PlanListPanel
        data={data}
        plans={plans}
        entries={entries}
        hidden={hidden}
        showSuperseded={showSuperseded}
        activePlanId={activePlanId}
        q={q}
        loading={loading}
        error={error}
        onQChange={setQ}
        onToggleSuperseded={() => setShowSuperseded((value) => !value)}
        onSelect={(item) => { setSelectedPlanId(item.plan_id ?? null); setPlanSha256(undefined); }}
      />
      <div className="flex flex-col gap-2.5 rounded-xl border border-border-subtle bg-surface p-4 shadow-[var(--synodx-shadow)]" data-testid="f1-plan-detail">
        {!activePlanId ? (
          <EmptyStateBox
            icon={FileCheck2}
            title="当前项目暂无方案交叉评审记录"
            hint="在左侧选择一份计划记录，即可检视 R1 盲审隔离态、R2 交叉收敛意见及签发回执摘要"
            className="min-h-[220px] flex-1"
          />
        ) : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="truncate text-xs font-semibold">{activePlanId}</h3>
              {detailLoading && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted" />}
            </div>
            {detailError && (
              <div className="flex items-center gap-1.5 rounded border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />{detailError}
              </div>
            )}
            {detail && <DetailStatusFlags detail={detail} />}
            {detail && isBlindR1Isolated(detail) && <BlindIsolationBanner detail={detail} />}
            {detail && <PlanDetailBody detail={detail} />}
            {detail && listedSha256s(detail).length > 0 && (
              <VersionSelector
                shas={listedSha256s(detail)}
                selectedSha={planSha256}
                onSelect={setPlanSha256}
              />
            )}
          </>
        )}
        </div>
      </div>
    </div>
  );
}
