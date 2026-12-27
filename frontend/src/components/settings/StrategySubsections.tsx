import * as React from 'react';
import {
  clearSchedulerIsolation,
  describeApiError,
  type SchedulerProjectRow,
  type SchedulerRoutingResponse,
} from '../../lib/settingsApi';
import {
  AUDIT_MIN_FLOOR_TIERS,
  CANONICAL_AUDIT_TIERS,
  CANONICAL_EXEC_TIERS,
  TIER_META,
  normalizeRoleTierMapV2,
  normalizeTierMultiplierMapV2,
  normalizeTierV2,
  type CanonicalTier,
} from '../../lib/tierTaxonomy';
import { asRecord } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import type { UseSettingsConfigResult } from './useSettingsConfig';

export interface StrategySubsectionProps {
  config: UseSettingsConfigResult;
  readOnly: boolean;
}

interface SelectOption {
  value: string;
  label: string;
}

const COST_BALANCE_OPTIONS: SelectOption[] = [
  { value: 'free_first_weighted', label: '免费优先并按权重均衡' },
  { value: 'weighted_then_cost', label: '权重优先再看成本' },
  { value: 'cost_first', label: '成本最低优先' },
];

const SHORTAGE_OPTIONS: SelectOption[] = [
  { value: 'strict_hold', label: '严格暂停 (HOLD)' },
  { value: 'advisory_plus_1r1s', label: '同源顾问 + 1R1S' },
  { value: 'advisory_plus_2r1s_degraded', label: '同源顾问 + 2R1S 降级' },
];

const PLAN_CROSS_REVIEW_OPTIONS: SelectOption[] = [
  { value: 'on_disagreement', label: '按需分歧交叉' },
  { value: 'always', label: '强制盲审交叉' },
];

const RANKING_OPTIONS: SelectOption[] = [
  { value: 'capability_first', label: '能力优先' },
  { value: 'cost_first', label: '成本优先' },
];

const ROUTE_OPTIONS: SelectOption[] = [
  { value: 'direct_turn', label: '直接回合调度（direct_turn）' },
  { value: 'approval_gated', label: '审批门控调度（approval_gated）' },
];

const AUDIT_FLOOR_OPTIONS: SelectOption[] = AUDIT_MIN_FLOOR_TIERS.map((tier) => ({
  value: tier,
  label: TIER_META[tier].label,
}));

function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function floorTier(raw: unknown): string {
  const normalized = normalizeTierV2(raw);
  if (!normalized) return '';
  return (AUDIT_MIN_FLOOR_TIERS as readonly string[]).includes(normalized) ? normalized : '';
}

function SelectField({
  label,
  value,
  options,
  onChange,
  disabled,
  testId,
  hint,
}: {
  label: string;
  value: string;
  options: readonly SelectOption[];
  onChange: (value: string) => void;
  disabled?: boolean;
  testId?: string;
  hint?: string;
}) {
  const known = options.some((option) => option.value === value);
  return (
    <label className="flex min-w-0 flex-col gap-1 text-[11px]">
      <span className="text-muted">{label}</span>
      <select
        data-testid={testId}
        value={known ? value : ''}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        className="h-7 w-full rounded-md border border-border-subtle bg-surface px-2 text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60"
      >
        {!known && <option value="" disabled>未知</option>}
        {options.map((option) => (
          <option key={option.value} value={option.value}>{option.label}</option>
        ))}
      </select>
      {hint && <span className="text-[10px] text-muted">{hint}</span>}
    </label>
  );
}

function NumberField({
  label,
  value,
  onChange,
  disabled,
  min,
  max,
  step = 'any',
  placeholder,
  testId,
  hint,
  allowEmpty = false,
}: {
  label: string;
  value: number | null | undefined;
  onChange: (value: number | null) => void;
  disabled?: boolean;
  min?: number;
  max?: number;
  step?: number | string;
  placeholder?: string;
  testId?: string;
  hint?: string;
  allowEmpty?: boolean;
}) {
  const [text, setText] = React.useState(() => (value === null || value === undefined ? '' : String(value)));
  React.useEffect(() => {
    setText(value === null || value === undefined ? '' : String(value));
  }, [value]);
  const handleChange = (raw: string) => {
    setText(raw);
    const trimmed = raw.trim();
    if (trimmed === '') {
      if (allowEmpty) onChange(null);
      return;
    }
    const parsed = Number(trimmed);
    if (!Number.isFinite(parsed)) return;
    if (min !== undefined && parsed < min) return;
    if (max !== undefined && parsed > max) return;
    onChange(parsed);
  };
  const resetText = () => setText(value === null || value === undefined ? '' : String(value));
  return (
    <label className="flex min-w-0 flex-col gap-1 text-[11px]">
      <span className="text-muted">{label}</span>
      <input
        type="number"
        data-testid={testId}
        value={text}
        min={min}
        max={max}
        step={step}
        placeholder={placeholder ?? (value === null || value === undefined ? '未知' : '')}
        disabled={disabled}
        onChange={(event) => handleChange(event.target.value)}
        onBlur={resetText}
        className="h-7 w-full rounded-md border border-border-subtle bg-surface px-2 text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60"
      />
      {hint && <span className="text-[10px] text-muted">{hint}</span>}
    </label>
  );
}

function ToggleField({
  label,
  checked,
  onChange,
  disabled,
  testId,
}: {
  label: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  testId?: string;
}) {
  return (
    <label className="inline-flex items-center gap-2 text-[11px] leading-4">
      <input
        type="checkbox"
        data-testid={testId}
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
        className="h-3.5 w-3.5 accent-accent disabled:cursor-not-allowed"
      />
      <span>{label}</span>
    </label>
  );
}

function AuditQuorumGrid({ config, disabled }: { config: UseSettingsConfigResult; disabled: boolean }) {
  const eff = config.effective;
  const minTiers = normalizeRoleTierMapV2(eff.audit_role_min_tiers);
  const updateMinTier = (role: 'REVIEW' | 'SUP', value: string) => {
    config.updateMapEntry('audit_role_min_tiers', role, value);
  };
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
      <NumberField
        label="内容评审最低人数（quorum_min_reviewers，≥2）"
        testId="f2-quorum-reviewers"
        value={numberOrNull(eff.quorum_min_reviewers)}
        min={2}
        step={1}
        disabled={disabled}
        onChange={(v) => { if (v !== null) config.updateField('quorum_min_reviewers', Math.trunc(v)); }}
      />
      <NumberField
        label="独立监督最低人数（quorum_min_supervisors，≥1）"
        testId="f2-quorum-supervisors"
        value={numberOrNull(eff.quorum_min_supervisors)}
        min={1}
        step={1}
        disabled={disabled}
        onChange={(v) => { if (v !== null) config.updateField('quorum_min_supervisors', Math.trunc(v)); }}
      />
      <SelectField
        label="内容评审最低档（audit_role_min_tiers.REVIEW）"
        testId="f2-audit-min-tier-REVIEW"
        value={floorTier(minTiers.REVIEW)}
        options={AUDIT_FLOOR_OPTIONS}
        disabled={disabled}
        onChange={(value) => updateMinTier('REVIEW', value)}
      />
      <SelectField
        label="独立监督最低档（audit_role_min_tiers.SUP）"
        testId="f2-audit-min-tier-SUP"
        value={floorTier(minTiers.SUP)}
        options={AUDIT_FLOOR_OPTIONS}
        disabled={disabled}
        onChange={(value) => updateMinTier('SUP', value)}
      />
      <SelectField
        label="审监短缺策略（audit_quorum_shortage_strategy）"
        testId="f2-shortage-strategy"
        value={typeof eff.audit_quorum_shortage_strategy === 'string' ? eff.audit_quorum_shortage_strategy : ''}
        options={SHORTAGE_OPTIONS}
        disabled={disabled}
        onChange={(value) => config.updateField('audit_quorum_shortage_strategy', value)}
      />
      <SelectField
        label="方案跨审模式（plan_cross_review_mode）"
        testId="f2-plan-cross-review-mode"
        value={typeof eff.plan_cross_review_mode === 'string' ? eff.plan_cross_review_mode : ''}
        options={PLAN_CROSS_REVIEW_OPTIONS}
        disabled={disabled}
        onChange={(value) => config.updateField('plan_cross_review_mode', value)}
      />
      <div className="flex items-end pb-1">
        <ToggleField
          label="强制方案计划评审（require_plan_review）"
          testId="f2-require-plan-review"
          checked={eff.require_plan_review === true}
          disabled={disabled}
          onChange={(checked) => config.updateField('require_plan_review', checked)}
        />
      </div>
    </div>
  );
}

function AdvisoryPolicyGrid({ config, disabled }: { config: UseSettingsConfigResult; disabled: boolean }) {
  const eff = config.effective;
  return (
    <div className="grid grid-cols-1 gap-3 border-t border-border-subtle pt-3 sm:grid-cols-3">
      <div className="flex items-end pb-1">
        <ToggleField
          label="启用 0 票权同源顾问席（advisory_seats_enabled）"
          testId="f2-advisory-enabled"
          checked={eff.advisory_seats_enabled === true}
          disabled={disabled}
          onChange={(checked) => config.updateField('advisory_seats_enabled', checked)}
        />
      </div>
      <NumberField
        label="顾问席人数（advisory_seat_count，0–4）"
        testId="f2-advisory-count"
        value={numberOrNull(eff.advisory_seat_count)}
        min={0}
        max={4}
        step={1}
        allowEmpty
        disabled={disabled}
        onChange={(v) => config.updateField('advisory_seat_count', v === null ? 0 : Math.trunc(v))}
      />
      <NumberField
        label="顾问付费成本上限比例（advisory_paid_cost_cap_ratio，0–1）"
        testId="f2-advisory-cap"
        value={numberOrNull(eff.advisory_paid_cost_cap_ratio)}
        min={0}
        max={1}
        step="any"
        allowEmpty
        disabled={disabled}
        onChange={(v) => { if (v !== null) config.updateField('advisory_paid_cost_cap_ratio', v); }}
      />
    </div>
  );
}

export function AuditSeatsSubsection({ config, readOnly }: StrategySubsectionProps) {
  const disabled = readOnly || config.isApplying;
  return (
    <Card data-testid="f2-audit-seats-section">
      <CardHeader>
        <CardTitle>审监席位与短缺治理</CardTitle>
        <CardDescription>正式审监法定人数、最低档位（仅 S1/S2）与短缺处置策略。</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <AuditQuorumGrid config={config} disabled={disabled} />
        <AdvisoryPolicyGrid config={config} disabled={disabled} />
      </CardContent>
    </Card>
  );
}

function CostAndProbeGrid({ config, disabled }: { config: UseSettingsConfigResult; disabled: boolean }) {
  const eff = config.effective;
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
      <SelectField
        label="成本均衡模式（cost_balance_mode）"
        testId="f2-cost-balance-mode"
        value={typeof eff.cost_balance_mode === 'string' ? eff.cost_balance_mode : ''}
        options={COST_BALANCE_OPTIONS}
        disabled={disabled}
        onChange={(value) => config.updateField('cost_balance_mode', value)}
      />
      <SelectField
        label="排序偏好（ranking_preference）"
        testId="f2-ranking-preference"
        value={typeof eff.ranking_preference === 'string' ? eff.ranking_preference : ''}
        options={RANKING_OPTIONS}
        disabled={disabled}
        onChange={(value) => config.updateField('ranking_preference', value)}
      />
      <NumberField
        label="成本容忍比例（cost_tolerance_ratio，0–0.5）"
        testId="f2-cost-tolerance-ratio"
        value={numberOrNull(eff.cost_tolerance_ratio)}
        min={0}
        max={0.5}
        step="any"
        allowEmpty
        disabled={disabled}
        onChange={(v) => { if (v !== null) config.updateField('cost_tolerance_ratio', v); }}
      />
      <NumberField
        label="单次派发探测预算（probe_budget_per_dispatch，≥0）"
        testId="f2-probe-budget"
        value={numberOrNull(eff.probe_budget_per_dispatch)}
        min={0}
        step={1}
        disabled={disabled}
        onChange={(v) => { if (v !== null) config.updateField('probe_budget_per_dispatch', Math.trunc(v)); }}
      />
      <NumberField
        label="空闲看门狗超时（watchdog_idle_timeout_sec）"
        testId="f2-watchdog-idle"
        value={numberOrNull(eff.watchdog_idle_timeout_sec)}
        min={1}
        step="any"
        allowEmpty
        disabled={disabled}
        onChange={(v) => { if (v !== null) config.updateField('watchdog_idle_timeout_sec', v); }}
      />
      <NumberField
        label="总时长看门狗超时（watchdog_wall_timeout_sec）"
        testId="f2-watchdog-wall"
        value={numberOrNull(eff.watchdog_wall_timeout_sec)}
        min={1}
        step="any"
        allowEmpty
        disabled={disabled}
        onChange={(v) => { if (v !== null) config.updateField('watchdog_wall_timeout_sec', v); }}
      />
    </div>
  );
}

function SchedulerRoutingGrid({ config, disabled }: { config: UseSettingsConfigResult; disabled: boolean }) {
  const routing = asRecord(config.effective.scheduler_routing);
  const currentPool = typeof routing.default_preferred_pool === 'string' ? routing.default_preferred_pool : '';
  const poolNames = new Set<string>();
  for (const item of config.summary?.discovery?.pools ?? []) {
    const name = item.pool ?? item.runtime;
    if (typeof name === 'string' && name) poolNames.add(name);
  }
  for (const name of Object.keys(asRecord(config.effective.pool_gates))) poolNames.add(name);
  if (currentPool) poolNames.add(currentPool);
  const poolOptions: SelectOption[] = [
    { value: '', label: '自动（按策略与权重）' },
    ...[...poolNames].sort((a, b) => a.localeCompare(b)).map((name) => ({ value: name, label: name })),
  ];
  const updateRouting = (partial: Record<string, unknown>) => {
    config.updateMapEntries('scheduler_routing', partial);
  };
  return (
    <div className="grid grid-cols-1 gap-3 border-t border-border-subtle pt-3 sm:grid-cols-2 xl:grid-cols-4">
      <SelectField
        label="默认调度路由（default_route）"
        testId="f2-routing-default-route"
        value={typeof routing.default_route === 'string' ? routing.default_route : ''}
        options={ROUTE_OPTIONS}
        disabled={disabled}
        onChange={(value) => updateRouting({ default_route: value })}
      />
      <SelectField
        label="默认偏好源池（default_preferred_pool）"
        testId="f2-routing-default-pool"
        value={currentPool}
        options={poolOptions}
        disabled={disabled}
        onChange={(value) => updateRouting({ default_preferred_pool: value === '' ? null : value })}
      />
      <div className="flex items-end pb-1">
        <ToggleField
          label="允许自动故障转移（allow_auto_failover）"
          testId="f2-routing-auto-failover"
          checked={routing.allow_auto_failover === true}
          disabled={disabled}
          onChange={(checked) => updateRouting({ allow_auto_failover: checked })}
        />
      </div>
      <NumberField
        label="最大并发项目数（max_concurrent_projects，1–8）"
        testId="f2-routing-max-projects"
        value={numberOrNull(routing.max_concurrent_projects)}
        min={1}
        max={8}
        step={1}
        disabled={disabled}
        onChange={(v) => { if (v !== null) updateRouting({ max_concurrent_projects: Math.trunc(v) }); }}
      />
    </div>
  );
}

function IsolationRowCard({
  row,
  projectId,
  readOnly,
  onReload,
}: {
  row: SchedulerProjectRow;
  projectId?: string;
  readOnly: boolean;
  onReload: () => void;
}) {
  const isolation = isRecord(row.active_isolation) ? row.active_isolation : {};
  const [reason, setReason] = React.useState('dashboard_owner_clear');
  const [busy, setBusy] = React.useState(false);
  const [message, setMessage] = React.useState<string | null>(null);
  const handleClear = async () => {
    const isolationId = typeof isolation.isolation_id === 'string' ? isolation.isolation_id : '';
    const attemptId = typeof isolation.attempt_id === 'string' ? isolation.attempt_id : '';
    const revision = typeof isolation.isolation_revision === 'number' && Number.isInteger(isolation.isolation_revision)
      ? isolation.isolation_revision
      : null;
    const targetProject = projectId || (typeof row.project_id === 'string' ? row.project_id : '');
    if (!isolationId || !attemptId || revision === null || !targetProject) {
      setMessage('隔离记录信息不完整，无法解除');
      return;
    }
    setBusy(true);
    setMessage(null);
    try {
      await clearSchedulerIsolation({
        project_id: targetProject,
        isolation_id: isolationId,
        attempt_id: attemptId,
        expected_revision: revision,
        idempotency_key: `f2-isolation-${isolationId}-${Date.now()}`,
        reason: reason.trim() || 'dashboard_owner_clear',
      });
      setMessage('工作树隔离已解除');
      onReload();
    } catch (error) {
      setMessage(`解除隔离失败：${describeApiError(error)}`);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="flex flex-col gap-1.5 rounded border border-warning/20 bg-surface/60 p-2">
      <div className="text-muted">
        项目：{row.project_id ?? projectId ?? '未知'} · 隔离 ID：{String(isolation.isolation_id ?? '未知')} · 尝试：
        {String(isolation.attempt_id ?? '未知')} · 版本：{String(isolation.isolation_revision ?? '未知')}
      </div>
      <div className="text-muted">原因：{String(isolation.reason ?? '未知')}</div>
      <div className="flex flex-wrap items-center gap-1.5">
        <input
          type="text"
          data-testid="f2-isolation-reason"
          value={reason}
          disabled={readOnly || busy}
          onChange={(event) => setReason(event.target.value)}
          placeholder="解除原因"
          className="h-7 min-w-[180px] flex-1 rounded-md border border-border-subtle bg-surface px-2 text-[11px] disabled:opacity-60"
        />
        <Button
          size="sm"
          variant="outline"
          data-testid="f2-isolation-clear"
          disabled={readOnly || busy}
          onClick={() => { void handleClear(); }}
        >
          {busy ? '解除中…' : '解除隔离'}
        </Button>
      </div>
      {message && <div className="text-[11px] text-foreground">{message}</div>}
    </div>
  );
}

function ActiveIsolationCard({
  routing,
  routingError,
  projectId,
  readOnly,
  onReload,
}: {
  routing: SchedulerRoutingResponse | null;
  routingError: string | null;
  projectId?: string;
  readOnly: boolean;
  onReload: () => void;
}) {
  if (!routing) {
    return routingError ? (
      <p className="rounded-md border border-warning/30 bg-warning/10 px-2.5 py-1.5 text-[11px] text-warning">
        调度路由实时状态读取失败：{routingError}
      </p>
    ) : null;
  }
  if (routing.viewer_redacted === true) return null;
  const rows = routing.projects ?? routing.projects_summary ?? [];
  const activeRows = rows.filter((row) => isRecord(row.active_isolation) && row.active_isolation !== null);
  if (activeRows.length === 0) {
    return routingError ? (
      <p className="rounded-md border border-warning/30 bg-warning/10 px-2.5 py-1.5 text-[11px] text-warning">
        调度路由实时状态读取失败：{routingError}
      </p>
    ) : null;
  }
  return (
    <section
      data-testid="f2-active-isolation"
      className="space-y-2 rounded-md border border-warning/30 bg-warning/10 px-2.5 py-2 text-[11px]"
    >
      <div className="font-semibold text-warning">活跃工作树隔离（仅 owner 可解除）</div>
      {activeRows.map((row, index) => {
        const iso = isRecord(row.active_isolation) ? row.active_isolation : {};
        const key = `${String(iso.isolation_id ?? 'iso')}-${index}`;
        return <IsolationRowCard key={key} row={row} projectId={projectId} readOnly={readOnly} onReload={onReload} />;
      })}
    </section>
  );
}

export function RoutingCostSubsection({ config, readOnly }: StrategySubsectionProps) {
  const disabled = readOnly || config.isApplying;
  const projectId = config.projectId ?? config.summary?.project_id;
  return (
    <Card data-testid="f2-routing-cost-section">
      <CardHeader>
        <CardTitle>成本均衡、路由与探测</CardTitle>
        <CardDescription>成本均衡模式、探测与看门狗预算、调度路由默认项及活跃隔离处置。</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <CostAndProbeGrid config={config} disabled={disabled} />
        <SchedulerRoutingGrid config={config} disabled={disabled} />
        <ActiveIsolationCard
          routing={config.routing}
          routingError={config.routingError}
          projectId={projectId}
          readOnly={readOnly}
          onReload={config.reload}
        />
      </CardContent>
    </Card>
  );
}

function TierRow({
  tier,
  value,
  disabled,
  onChange,
}: {
  tier: CanonicalTier;
  value: number | undefined;
  disabled: boolean;
  onChange: (tier: CanonicalTier, value: number | null) => void;
}) {
  const meta = TIER_META[tier];
  return (
    <div
      data-testid={`f2-tier-row-${tier}`}
      className="flex items-start justify-between gap-3 rounded-md border border-border-subtle bg-surface px-2.5 py-2"
    >
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant={meta.series === 'audit' ? 'warning' : 'success'} className="font-mono">{meta.code}</Badge>
          <span className="text-xs font-medium">{meta.title}</span>
        </div>
        <p className="mt-1 text-[10px] leading-4 text-muted">{meta.description}</p>
      </div>
      <div className="w-24 shrink-0">
        <NumberField
          label={`倍率`}
          testId={`f2-tier-mult-${tier}`}
          value={value}
          min={0}
          step="any"
          allowEmpty
          placeholder="默认（未覆盖）"
          disabled={disabled}
          onChange={(next) => onChange(tier, next)}
        />
      </div>
    </div>
  );
}

function TierColumn({
  title,
  subtitle,
  tiers,
  multipliers,
  disabled,
  onChange,
}: {
  title: string;
  subtitle: string;
  tiers: readonly CanonicalTier[];
  multipliers: Record<string, number>;
  disabled: boolean;
  onChange: (tier: CanonicalTier, value: number | null) => void;
}) {
  return (
    <section className="flex flex-col gap-2 rounded-lg border border-border-subtle bg-surface-muted/30 p-2.5">
      <div>
        <h4 className="text-xs font-semibold">{title}</h4>
        <p className="mt-0.5 text-[10px] text-muted">{subtitle}</p>
      </div>
      <div className="flex flex-col gap-2">
        {tiers.map((tier) => (
          <TierRow
            key={tier}
            tier={tier}
            value={multipliers[tier]}
            disabled={disabled}
            onChange={onChange}
          />
        ))}
      </div>
    </section>
  );
}

export function TierMatrixSubsection({ config, readOnly }: StrategySubsectionProps) {
  const disabled = readOnly || config.isApplying;
  const multipliers = normalizeTierMultiplierMapV2(config.effective.model_credit_multipliers);
  return (
    <Card data-testid="f2-tier-matrix">
      <CardHeader>
        <CardTitle>严格 3+3 对称分级体系与倍率（Tier SSOT v2）</CardTitle>
        <CardDescription>
          左侧 S1/S2/S3 为审监旗舰系列，右侧 E1/E2/E3 为执行开发系列；修改任一档位倍率时保存将自动附带
          tier_taxonomy_version: 2，确保各档位独立生效。
        </CardDescription>
      </CardHeader>
      <CardContent className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <TierColumn
          title="审监旗舰系列（Audit）"
          subtitle="正式审监仅允许 S1 / S2；S3 仅作辅助参考"
          tiers={CANONICAL_AUDIT_TIERS}
          multipliers={multipliers}
          disabled={disabled}
          onChange={config.updateTierMultiplier}
        />
        <TierColumn
          title="执行开发系列（Execution）"
          subtitle="E1 复杂架构 / E2 常规开发 / E3 轻量免费优先"
          tiers={CANONICAL_EXEC_TIERS}
          multipliers={multipliers}
          disabled={disabled}
          onChange={config.updateTierMultiplier}
        />
      </CardContent>
    </Card>
  );
}
