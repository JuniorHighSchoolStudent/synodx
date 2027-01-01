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
import { FORM_CONTROL_CLASS, SettingSwitchRow } from '../ui/form-primitives';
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

const S1_REVIEW_OPTIONS: SelectOption[] = [
  { value: 'legacy', label: '沿用原有审监配置' },
  { value: 'dual_s1', label: '两名异族 S1，不足时暂停' },
  { value: 'dual_s1_or_mixed', label: '优先两名 S1，不足时一名 S1 加两名 S2' },
];

const SHORTAGE_OPTIONS: SelectOption[] = [
  { value: 'strict_hold', label: '严格暂停派发' },
  { value: 'advisory_plus_1r1s', label: '同源顾问 + 1 审 1 监' },
  { value: 'advisory_plus_2r1s_degraded', label: '同源顾问 + 2 审 1 监降级' },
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
  { value: 'direct_turn', label: '直接回合调度' },
  { value: 'approval_gated', label: '审批门控调度' },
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

type ProvenanceLayer = 'project' | 'global' | 'default' | 'draft_project' | 'draft_global';

const PROVENANCE_META: Record<
  ProvenanceLayer,
  { label: string; title: string; variant: 'accent' | 'outline' | 'default' | 'warning' }
> = {
  project: { label: '项目层', title: '当前生效值来自项目层配置（project）', variant: 'accent' },
  global: { label: '全局层', title: '当前生效值来自全局层配置（global）', variant: 'outline' },
  default: { label: '默认', title: '当前生效值来自内置默认值（default）', variant: 'default' },
  draft_project: { label: '草稿·项目', title: '存在未保存的项目层修改', variant: 'warning' },
  draft_global: { label: '草稿·全局', title: '存在未保存的全局层修改', variant: 'warning' },
};

function hasPendingField(patch: Record<string, unknown>, field: string, mapKey?: string): boolean {
  if (!(field in patch)) return false;
  if (!mapKey) return true;
  const entry = patch[field];
  return isRecord(entry) && mapKey in entry;
}

function resolveFieldProvenance(
  config: UseSettingsConfigResult,
  field: string,
  mapKey?: string,
): ProvenanceLayer | null {
  if (hasPendingField(config.projectPatch, field, mapKey)) return 'draft_project';
  if (hasPendingField(config.globalPatch, field, mapKey)) return 'draft_global';
  const raw = config.summary?.provenance?.[field];
  if (raw === 'project' || raw === 'global' || raw === 'default') return raw;
  return null;
}

function ProvenanceTag({ layer }: { layer?: ProvenanceLayer | null }) {
  if (!layer) return null;
  const item = PROVENANCE_META[layer];
  return (
    <Badge
      variant={item.variant}
      data-provenance={layer}
      title={item.title}
      className="shrink-0 whitespace-nowrap px-1.5 py-0 text-[9px] leading-4"
    >
      {item.label}
    </Badge>
  );
}

function FieldHeader({
  label,
  unit,
  protocolKey,
  provenance,
}: {
  label: string;
  unit?: string;
  protocolKey?: string;
  provenance?: ProvenanceLayer | null;
}) {
  return (
    <span className="flex items-center justify-between gap-1.5" title={protocolKey}>
      <span className="flex min-w-0 items-center gap-1.5">
        <span className="truncate text-xs font-medium text-foreground/90">{label}</span>
        {unit && <span className="shrink-0 text-[10px] text-muted">{unit}</span>}
      </span>
      <ProvenanceTag layer={provenance} />
    </span>
  );
}

function SelectField({
  label,
  unit,
  protocolKey,
  value,
  options,
  onChange,
  disabled,
  testId,
  hint,
  provenance,
}: {
  label: string;
  unit?: string;
  protocolKey?: string;
  value: string;
  options: readonly SelectOption[];
  onChange: (value: string) => void;
  disabled?: boolean;
  testId?: string;
  hint?: string;
  provenance?: ProvenanceLayer | null;
}) {
  const known = options.some((option) => option.value === value);
  return (
    <label className="flex h-full min-w-0 flex-col gap-1.5">
      <FieldHeader label={label} unit={unit} protocolKey={protocolKey} provenance={provenance} />
      <select
        data-testid={testId}
        title={protocolKey}
        value={known ? value : ''}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
        className={FORM_CONTROL_CLASS}
      >
        {!known && <option value="" disabled>未知</option>}
        {options.map((option) => (
          <option key={option.value} value={option.value}>{option.label}</option>
        ))}
      </select>
      {hint && <span className="text-[10px] leading-4 text-muted">{hint}</span>}
    </label>
  );
}

function NumberField({
  label,
  unit,
  protocolKey,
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
  provenance,
  hideHeader = false,
}: {
  label: string;
  unit?: string;
  protocolKey?: string;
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
  provenance?: ProvenanceLayer | null;
  hideHeader?: boolean;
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
    <label className="flex h-full min-w-0 flex-col gap-1.5" aria-label={hideHeader ? label : undefined}>
      {!hideHeader && (
        <FieldHeader label={label} unit={unit} protocolKey={protocolKey} provenance={provenance} />
      )}
      <input
        type="number"
        data-testid={testId}
        title={protocolKey ?? label}
        value={text}
        min={min}
        max={max}
        step={step}
        placeholder={placeholder ?? (value === null || value === undefined ? '未知' : '')}
        disabled={disabled}
        onChange={(event) => handleChange(event.target.value)}
        onBlur={resetText}
        className={FORM_CONTROL_CLASS}
      />
      {hint && <span className="text-[10px] leading-4 text-muted">{hint}</span>}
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
    <div className="flex flex-col gap-3.5">
      <SelectField
        label="S1 正式评审策略"
        protocolKey="s1_review_mode"
        testId="f2-s1-review-mode"
        value={typeof eff.s1_review_mode === 'string' ? eff.s1_review_mode : 'legacy'}
        options={S1_REVIEW_OPTIONS}
        disabled={disabled}
        provenance={resolveFieldProvenance(config, 's1_review_mode')}
        onChange={(value) => config.updateField('s1_review_mode', value)}
      />
      <p className="text-xs text-muted">
        新策略只分配 REVIEW 席。评审者相互独立并排除作者家族。没有合格 S1 时暂停。
        下方原模式的监督席不参与新模式方案投票。执行调度监督独立于内容评审。
      </p>
      <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 xl:grid-cols-3">
        <NumberField
          label="内容评审最低人数"
          unit="≥ 2 人"
          protocolKey="quorum_min_reviewers"
          testId="f2-quorum-reviewers"
          value={numberOrNull(eff.quorum_min_reviewers)}
          min={2}
          step={1}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'quorum_min_reviewers')}
          onChange={(v) => { if (v !== null) config.updateField('quorum_min_reviewers', Math.trunc(v)); }}
        />
        <NumberField
          label="原审监模式的监督人数"
          unit="≥ 1 人"
          protocolKey="quorum_min_supervisors"
          testId="f2-quorum-supervisors"
          value={numberOrNull(eff.quorum_min_supervisors)}
          min={1}
          step={1}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'quorum_min_supervisors')}
          onChange={(v) => { if (v !== null) config.updateField('quorum_min_supervisors', Math.trunc(v)); }}
        />
        <SelectField
          label="原审监模式的短缺策略"
          protocolKey="audit_quorum_shortage_strategy"
          testId="f2-shortage-strategy"
          value={typeof eff.audit_quorum_shortage_strategy === 'string' ? eff.audit_quorum_shortage_strategy : ''}
          options={SHORTAGE_OPTIONS}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'audit_quorum_shortage_strategy')}
          onChange={(value) => config.updateField('audit_quorum_shortage_strategy', value)}
        />
        <SelectField
          label="内容评审最低档位"
          protocolKey="audit_role_min_tiers.REVIEW"
          testId="f2-audit-min-tier-REVIEW"
          value={floorTier(minTiers.REVIEW)}
          options={AUDIT_FLOOR_OPTIONS}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'audit_role_min_tiers', 'REVIEW')}
          onChange={(value) => updateMinTier('REVIEW', value)}
        />
        <SelectField
          label="原审监模式的监督档位"
          protocolKey="audit_role_min_tiers.SUP"
          testId="f2-audit-min-tier-SUP"
          value={floorTier(minTiers.SUP)}
          options={AUDIT_FLOOR_OPTIONS}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'audit_role_min_tiers', 'SUP')}
          onChange={(value) => updateMinTier('SUP', value)}
        />
        <SelectField
          label="方案交叉评审模式"
          protocolKey="plan_cross_review_mode"
          testId="f2-plan-cross-review-mode"
          value={typeof eff.plan_cross_review_mode === 'string' ? eff.plan_cross_review_mode : ''}
          options={PLAN_CROSS_REVIEW_OPTIONS}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'plan_cross_review_mode')}
          onChange={(value) => config.updateField('plan_cross_review_mode', value)}
        />
      </div>
      <SettingSwitchRow
        label="强制方案计划评审"
        description="执行多模块或高风险写操作前，须先完成异族方案交叉评审并签发批准回执"
        protocolKey="require_plan_review"
        testId="f2-require-plan-review"
        checked={eff.require_plan_review === true}
        disabled={disabled}
        badge={<ProvenanceTag layer={resolveFieldProvenance(config, 'require_plan_review')} />}
        onChange={(checked) => config.updateField('require_plan_review', checked)}
      />
    </div>
  );
}

function AdvisoryPolicyGrid({ config, disabled }: { config: UseSettingsConfigResult; disabled: boolean }) {
  const eff = config.effective;
  return (
    <div className="flex flex-col gap-3 rounded-xl border border-border-subtle/80 bg-surface-muted/20 p-3.5">
      <SettingSwitchRow
        label="启用 0 票权同源顾问席"
        description="允许与作者同家族模型担任无表决权顾问席，辅助补充审查视角但不计入法定人数"
        protocolKey="advisory_seats_enabled"
        testId="f2-advisory-enabled"
        checked={eff.advisory_seats_enabled === true}
        disabled={disabled}
        compact
        badge={<ProvenanceTag layer={resolveFieldProvenance(config, 'advisory_seats_enabled')} />}
        onChange={(checked) => config.updateField('advisory_seats_enabled', checked)}
      />
      <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2">
        <NumberField
          label="顾问席人数上限"
          unit="0 – 4 席"
          protocolKey="advisory_seat_count"
          testId="f2-advisory-count"
          value={numberOrNull(eff.advisory_seat_count)}
          min={0}
          max={4}
          step={1}
          allowEmpty
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'advisory_seat_count')}
          onChange={(v) => config.updateField('advisory_seat_count', v === null ? 0 : Math.trunc(v))}
        />
        <NumberField
          label="顾问付费成本占比上限"
          unit="0 – 1 比例"
          protocolKey="advisory_paid_cost_cap_ratio"
          testId="f2-advisory-cap"
          value={numberOrNull(eff.advisory_paid_cost_cap_ratio)}
          min={0}
          max={1}
          step="any"
          allowEmpty
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'advisory_paid_cost_cap_ratio')}
          onChange={(v) => { if (v !== null) config.updateField('advisory_paid_cost_cap_ratio', v); }}
        />
      </div>
    </div>
  );
}

export function AuditSeatsSubsection({ config, readOnly }: StrategySubsectionProps) {
  const disabled = readOnly || config.isApplying;
  return (
    <Card data-testid="f2-audit-seats-section">
      <CardHeader>
        <CardTitle>审监席位与短缺治理</CardTitle>
        <CardDescription>配置异族正式审监法定人数、最低能力档位（仅允许 S1 / S2）与短缺降级护栏。</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <AuditQuorumGrid config={config} disabled={disabled} />
        <AdvisoryPolicyGrid config={config} disabled={disabled} />
      </CardContent>
    </Card>
  );
}

function PrimaryRoutingGrid({ config, disabled }: { config: UseSettingsConfigResult; disabled: boolean }) {
  const eff = config.effective;
  const routing = asRecord(eff.scheduler_routing);
  const currentPool = typeof routing.default_preferred_pool === 'string' ? routing.default_preferred_pool : '';
  const poolNames = new Set<string>();
  for (const item of config.summary?.discovery?.pools ?? []) {
    const name = item.pool ?? item.runtime;
    if (typeof name === 'string' && name) poolNames.add(name);
  }
  for (const name of Object.keys(asRecord(eff.pool_gates))) poolNames.add(name);
  if (currentPool) poolNames.add(currentPool);
  const poolOptions: SelectOption[] = [
    { value: '', label: '自动（按策略与权重均衡）' },
    ...[...poolNames].sort((a, b) => a.localeCompare(b)).map((name) => ({ value: name, label: name })),
  ];
  const updateRouting = (partial: Record<string, unknown>) => {
    config.updateMapEntries('scheduler_routing', partial);
  };
  return (
    <div className="flex flex-col gap-3.5">
      <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 xl:grid-cols-4">
        <SelectField
          label="成本均衡模式"
          protocolKey="cost_balance_mode"
          testId="f2-cost-balance-mode"
          value={typeof eff.cost_balance_mode === 'string' ? eff.cost_balance_mode : ''}
          options={COST_BALANCE_OPTIONS}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'cost_balance_mode')}
          onChange={(value) => config.updateField('cost_balance_mode', value)}
        />
        <SelectField
          label="候选排序偏好"
          protocolKey="ranking_preference"
          testId="f2-ranking-preference"
          value={typeof eff.ranking_preference === 'string' ? eff.ranking_preference : ''}
          options={RANKING_OPTIONS}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'ranking_preference')}
          onChange={(value) => config.updateField('ranking_preference', value)}
        />
        <SelectField
          label="默认调度路由"
          protocolKey="scheduler_routing.default_route"
          testId="f2-routing-default-route"
          value={typeof routing.default_route === 'string' ? routing.default_route : ''}
          options={ROUTE_OPTIONS}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'scheduler_routing', 'default_route')}
          onChange={(value) => updateRouting({ default_route: value })}
        />
        <SelectField
          label="默认偏好源池"
          protocolKey="scheduler_routing.default_preferred_pool"
          testId="f2-routing-default-pool"
          value={currentPool}
          options={poolOptions}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'scheduler_routing', 'default_preferred_pool')}
          onChange={(value) => updateRouting({ default_preferred_pool: value === '' ? null : value })}
        />
      </div>
      <SettingSwitchRow
        label="允许自动故障转移"
        description="首选源池出现配额耗尽、限流或探测异常时，自动按权重与等级切换到健康备选池"
        protocolKey="scheduler_routing.allow_auto_failover"
        testId="f2-routing-auto-failover"
        checked={routing.allow_auto_failover === true}
        disabled={disabled}
        badge={<ProvenanceTag layer={resolveFieldProvenance(config, 'scheduler_routing', 'allow_auto_failover')} />}
        onChange={(checked) => updateRouting({ allow_auto_failover: checked })}
      />
    </div>
  );
}

function BudgetAndWatchdogGrid({ config, disabled }: { config: UseSettingsConfigResult; disabled: boolean }) {
  const eff = config.effective;
  const routing = asRecord(eff.scheduler_routing);
  const updateRouting = (partial: Record<string, unknown>) => {
    config.updateMapEntries('scheduler_routing', partial);
  };
  return (
    <div className="flex flex-col gap-3 rounded-xl border border-border-subtle/80 bg-surface-muted/20 p-3.5">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-semibold text-foreground/90">预算容差、并发与看门狗阈值</span>
        <span className="text-[10px] text-muted">控制单次探测开销与挂起超时保护</span>
      </div>
      <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 xl:grid-cols-5">
        <NumberField
          label="成本容忍比例"
          unit="0 – 0.5"
          protocolKey="cost_tolerance_ratio"
          testId="f2-cost-tolerance-ratio"
          value={numberOrNull(eff.cost_tolerance_ratio)}
          min={0}
          max={0.5}
          step="any"
          allowEmpty
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'cost_tolerance_ratio')}
          onChange={(v) => { if (v !== null) config.updateField('cost_tolerance_ratio', v); }}
        />
        <NumberField
          label="单次探测预算"
          unit="≥ 0 次"
          protocolKey="probe_budget_per_dispatch"
          testId="f2-probe-budget"
          value={numberOrNull(eff.probe_budget_per_dispatch)}
          min={0}
          step={1}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'probe_budget_per_dispatch')}
          onChange={(v) => { if (v !== null) config.updateField('probe_budget_per_dispatch', Math.trunc(v)); }}
        />
        <NumberField
          label="空闲看门狗超时"
          unit="秒"
          protocolKey="watchdog_idle_timeout_sec"
          testId="f2-watchdog-idle"
          value={numberOrNull(eff.watchdog_idle_timeout_sec)}
          min={1}
          step="any"
          allowEmpty
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'watchdog_idle_timeout_sec')}
          onChange={(v) => { if (v !== null) config.updateField('watchdog_idle_timeout_sec', v); }}
        />
        <NumberField
          label="总时长看门狗"
          unit="秒"
          protocolKey="watchdog_wall_timeout_sec"
          testId="f2-watchdog-wall"
          value={numberOrNull(eff.watchdog_wall_timeout_sec)}
          min={1}
          step="any"
          allowEmpty
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'watchdog_wall_timeout_sec')}
          onChange={(v) => { if (v !== null) config.updateField('watchdog_wall_timeout_sec', v); }}
        />
        <NumberField
          label="最大并发项目数"
          unit="1 – 8"
          protocolKey="scheduler_routing.max_concurrent_projects"
          testId="f2-routing-max-projects"
          value={numberOrNull(routing.max_concurrent_projects)}
          min={1}
          max={8}
          step={1}
          disabled={disabled}
          provenance={resolveFieldProvenance(config, 'scheduler_routing', 'max_concurrent_projects')}
          onChange={(v) => { if (v !== null) updateRouting({ max_concurrent_projects: Math.trunc(v) }); }}
        />
      </div>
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
    <div className="flex flex-col gap-2 rounded-lg border border-warning/25 bg-surface/80 p-2.5">
      <div className="text-muted">
        项目：{row.project_id ?? projectId ?? '未知'} · 隔离 ID：{String(isolation.isolation_id ?? '未知')} · 尝试：
        {String(isolation.attempt_id ?? '未知')} · 版本：{String(isolation.isolation_revision ?? '未知')}
      </div>
      <div className="text-muted">原因：{String(isolation.reason ?? '未知')}</div>
      <div className="flex flex-wrap items-center gap-2">
        <input
          type="text"
          data-testid="f2-isolation-reason"
          value={reason}
          disabled={readOnly || busy}
          onChange={(event) => setReason(event.target.value)}
          placeholder="解除原因"
          className={`${FORM_CONTROL_CLASS} min-w-[180px] flex-1`}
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
      <p className="rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] text-warning">
        调度路由实时状态读取失败：{routingError}
      </p>
    ) : null;
  }
  if (routing.viewer_redacted === true) return null;
  const rows = routing.projects ?? routing.projects_summary ?? [];
  const activeRows = rows.filter((row) => isRecord(row.active_isolation) && row.active_isolation !== null);
  if (activeRows.length === 0) {
    return routingError ? (
      <p className="rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[11px] text-warning">
        调度路由实时状态读取失败：{routingError}
      </p>
    ) : null;
  }
  return (
    <section
      data-testid="f2-active-isolation"
      className="space-y-2 rounded-xl border border-warning/30 bg-warning/10 px-3 py-2.5 text-[11px]"
    >
      <div className="font-semibold text-warning">活跃工作树隔离（仅所有者可解除）</div>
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
        <CardTitle>成本均衡、路由与探测阈值</CardTitle>
        <CardDescription>统筹免费优先权重分配、默认调度路由、自动故障转移以及看门狗超时保护。</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <PrimaryRoutingGrid config={config} disabled={disabled} />
        <BudgetAndWatchdogGrid config={config} disabled={disabled} />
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
      className="flex items-center justify-between gap-3 rounded-lg border border-border-subtle/85 bg-surface px-3 py-2.5"
    >
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={meta.series === 'audit' ? 'warning' : 'success'} className="w-8 justify-center font-mono">
            {meta.code}
          </Badge>
          <span className="text-xs font-semibold text-foreground">{meta.title}</span>
        </div>
        <p className="mt-0.5 text-[11px] leading-4 text-muted">{meta.description}</p>
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <span className="text-[11px] text-muted">计费倍率</span>
        <div className="w-24">
          <NumberField
            label={`${meta.code} 计费倍率`}
            protocolKey={`model_credit_multipliers.${tier}`}
            testId={`f2-tier-mult-${tier}`}
            value={value}
            min={0}
            step="any"
            allowEmpty
            hideHeader
            placeholder="默认"
            disabled={disabled}
            onChange={(next) => onChange(tier, next)}
          />
        </div>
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
    <section className="flex flex-col gap-2.5 rounded-xl border border-border-subtle/85 bg-surface-muted/25 p-3">
      <div className="px-0.5">
        <h4 className="text-xs font-semibold text-foreground">{title}</h4>
        <p className="mt-0.5 text-[11px] text-muted">{subtitle}</p>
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
  const matrixProvenance = resolveFieldProvenance(config, 'model_credit_multipliers');
  return (
    <Card data-testid="f2-tier-matrix">
      <CardHeader className="flex-row flex-wrap items-start justify-between gap-2">
        <div>
          <CardTitle className="flex items-center gap-2">
            <span>3+3 对称能力分级与成本倍率</span>
            <Badge variant="outline" className="font-mono text-[10px]" title="tier_taxonomy_version: 2">
              Tier v2
            </Badge>
          </CardTitle>
          <CardDescription>
            左侧 S1–S3 为审监旗舰系列，右侧 E1–E3 为执行开发系列；各档位成本倍率相互独立计算与覆盖。
          </CardDescription>
        </div>
        <ProvenanceTag layer={matrixProvenance} />
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <p
          data-testid="f2-tier-multiplier-note"
          className="rounded-lg border border-border-subtle/80 bg-surface-muted/25 px-3 py-2 text-[11px] leading-4 text-muted"
        >
          <span className="font-medium text-foreground/85">计费说明　</span>
          零倍率仍受源池配额和并发限制。费用未核实时显示为“未知”。
        </p>
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <TierColumn
            title="审监旗舰系列（S 系列）"
            subtitle="S1 / S2 正式审核 · S3 轻量监督 · S2 深度监督"
            tiers={CANONICAL_AUDIT_TIERS}
            multipliers={multipliers}
            disabled={disabled}
            onChange={config.updateTierMultiplier}
          />
          <TierColumn
            title="执行开发系列（E 系列）"
            subtitle="E1 复杂架构 · E2 常规实现 · E3 轻量免费优先"
            tiers={CANONICAL_EXEC_TIERS}
            multipliers={multipliers}
            disabled={disabled}
            onChange={config.updateTierMultiplier}
          />
        </div>
      </CardContent>
    </Card>
  );
}
