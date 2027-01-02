import * as React from 'react';
import {
  type DiscoveryModel,
  type DiscoveryPool,
  type DiscoveryProbe,
  type EffectiveSettingsConfig,
  type PoolModelControl,
} from '../../lib/settingsApi';
import {
  CANONICAL_AUDIT_TIERS,
  CANONICAL_EXEC_TIERS,
  TIER_META,
  normalizeTierV2,
  type CanonicalTier,
} from '../../lib/tierTaxonomy';
import { asRecord } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { SwitchControl } from '../ui/form-primitives';
import type { UseSettingsConfigResult } from './useSettingsConfig';

export interface PoolCardProps {
  poolId: string;
  poolInfo?: DiscoveryPool;
  probe?: DiscoveryProbe;
  models: DiscoveryModel[];
  config: UseSettingsConfigResult;
  readOnly: boolean;
}

type RoleGroupKey = 'EXEC' | 'REVIEW' | 'SUP' | 'ADVISORY';

const ROLE_GROUPS: Array<{ key: RoleGroupKey; label: string }> = [
  { key: 'EXEC', label: '开发执行' },
  { key: 'REVIEW', label: '内容评审' },
  { key: 'SUP', label: '独立监督' },
  { key: 'ADVISORY', label: '顾问辅助' },
];

const ALL_COARSE_ROLES = ['EXEC', 'REVIEW', 'SUP', 'ADVISORY'];

const EMPTY_CONTROL: PoolModelControl = {
  denied_models: [],
  allowed_models: [],
  default_auto_call: true,
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function finiteNumberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

const PROBE_STATUS_LABELS: Record<string, string> = {
  ok: '探测正常',
  probe_failed: '探测失败',
  failed: '探测失败',
  timeout: '探测超时',
  pending: '待探测',
  unknown: '状态未知',
};

function probeStatusLabel(status: unknown): string {
  const key = typeof status === 'string' ? status.trim().toLowerCase() : '';
  if (!key) return '状态未知';
  return PROBE_STATUS_LABELS[key] ?? '探测异常';
}

function probeBadgeText(probe: DiscoveryProbe): string {
  if (probe.status === 'ok') return `实时探测 · ${probe.model_count ?? 0} 个模型`;
  const statusText = probeStatusLabel(probe.status);
  const detail = typeof probe.error === 'string' ? probe.error.trim() : '';
  if (!detail || detail === probe.status) return statusText;
  return `${statusText}：${detail}`;
}

function familyLabelOf(model: DiscoveryModel): string {
  const raw = (model.origin_family || model.declared_family || '').trim();
  const key = raw.toLowerCase();
  if (!raw || key === 'unknown' || key === 'none' || key === 'n/a' || raw === '未知' || raw === '未知家族') {
    return '家族未知';
  }
  return raw;
}

function modelSourceLabel(source: string): string {
  const key = source.trim().toLowerCase();
  if (key === 'custom') return '自定义';
  if (key === 'official') return '官方';
  if (key === 'third_party' || key === 'third-party' || key === 'thirdparty' || key === 'external') {
    return '第三方';
  }
  if (!key || key === 'unknown') return '来源未知';
  return '第三方';
}

export function resolvePoolGateEnabled(
  effective: EffectiveSettingsConfig,
  poolId: string,
  poolInfo?: DiscoveryPool,
): boolean {
  const raw = asRecord(effective.pool_gates)[poolId];
  if (typeof raw === 'boolean') return raw;
  if (isRecord(raw) && typeof raw.enabled === 'boolean') return raw.enabled;
  if (poolInfo && typeof poolInfo.configured_enabled === 'boolean') return poolInfo.configured_enabled;
  return effective.default_pool_enabled !== false;
}

function roleMatchesGroup(tokens: string[], group: RoleGroupKey): boolean {
  if (tokens.length === 0) return true;
  return tokens.some((token) => {
    if (group === 'EXEC') return token === 'EXEC' || token.startsWith('EXEC-');
    if (group === 'REVIEW') return token === 'REVIEW' || token.startsWith('REVIEW-') || token === 'AUDIT';
    if (group === 'SUP') return token === 'SUP' || token.startsWith('SUP-') || token === 'AUDIT';
    return token === 'ADVISORY' || token.startsWith('ADVISORY-');
  });
}

function removeRoleGroup(rules: string[], group: RoleGroupKey): string[] {
  let next = rules.slice();
  if (group === 'REVIEW' && next.includes('AUDIT')) {
    next = next.filter((token) => token !== 'AUDIT');
    if (!next.includes('SUP')) next.push('SUP');
  } else if (group === 'SUP' && next.includes('AUDIT')) {
    next = next.filter((token) => token !== 'AUDIT');
    if (!next.includes('REVIEW')) next.push('REVIEW');
  }
  return next.filter((token) => token !== group && !token.startsWith(`${group}-`));
}

function isModelActive(model: DiscoveryModel, controls: PoolModelControl): boolean {
  if (model.available === false || model.skipped_by_pool_gate === true) return false;
  const modelId = model.model_id ?? '';
  if (controls.denied_models.includes(modelId)) return false;
  if (controls.allowed_models.length > 0 && !controls.allowed_models.includes(modelId)) return false;
  return true;
}

function InlineNumberInput({
  value,
  onChange,
  disabled,
  testId,
  allowEmpty = false,
  placeholder,
  min = 0,
  step = 'any',
}: {
  value: number | null;
  onChange: (value: number | null) => void;
  disabled: boolean;
  testId: string;
  allowEmpty?: boolean;
  placeholder?: string;
  min?: number;
  step?: number | string;
}) {
  const [text, setText] = React.useState(value === null ? '' : String(value));
  React.useEffect(() => {
    setText(value === null ? '' : String(value));
  }, [value]);
  const handleChange = (raw: string) => {
    setText(raw);
    const trimmed = raw.trim();
    if (trimmed === '') {
      if (allowEmpty) onChange(null);
      return;
    }
    const parsed = Number(trimmed);
    if (!Number.isFinite(parsed) || parsed < min) return;
    onChange(parsed);
  };
  const resetText = () => setText(value === null ? '' : String(value));
  return (
    <input
      type="number"
      data-testid={testId}
      value={text}
      min={min}
      step={step}
      placeholder={placeholder}
      disabled={disabled}
      onChange={(event) => handleChange(event.target.value)}
      onBlur={resetText}
      className="h-7 w-16 rounded-md border border-border-subtle bg-surface px-2 text-center font-mono text-xs text-foreground transition-colors hover:border-border-strong focus:border-accent focus:outline-none disabled:cursor-not-allowed disabled:opacity-55"
    />
  );
}

function PoolSwitchPill({
  label,
  checked,
  disabled,
  testId,
  onChange,
}: {
  label: string;
  checked: boolean;
  disabled: boolean;
  testId: string;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label className="inline-flex cursor-pointer items-center gap-2 whitespace-nowrap rounded-lg border border-border-subtle/80 bg-surface-muted/35 px-2.5 py-1 text-[11px] font-medium text-foreground/90">
      <span>{label}</span>
      <SwitchControl
        size="sm"
        checked={checked}
        disabled={disabled}
        testId={testId}
        onChange={onChange}
      />
    </label>
  );
}

function PoolCardHeader({
  poolId,
  poolInfo,
  probe,
  config,
  disabled,
  gateEnabled,
  autoCall,
  activeModelCount,
  totalModelCount,
}: {
  poolId: string;
  poolInfo?: DiscoveryPool;
  probe?: DiscoveryProbe;
  config: UseSettingsConfigResult;
  disabled: boolean;
  gateEnabled: boolean;
  autoCall: boolean;
  activeModelCount: number;
  totalModelCount: number;
}) {
  const available = poolInfo?.available !== false;
  const rawWeights = asRecord(config.effective.pool_usage_weights);
  const rawLimits = asRecord(config.effective.pool_concurrency_limits);
  const weight = finiteNumberOrNull(rawWeights[poolId]) ?? 1;
  const concurrency = finiteNumberOrNull(rawLimits[poolId]);
  const runtimeName = poolInfo?.runtime ?? poolInfo?.pool ?? poolId;
  const setGate = (checked: boolean) => {
    config.updateMapEntry('pool_gates', poolId, checked);
  };
  const setWeight = (value: number | null) => {
    config.updateMapEntry('pool_usage_weights', poolId, value);
  };
  const setConcurrency = (value: number | null) => {
    config.updateMapEntry('pool_concurrency_limits', poolId, value === null ? null : Math.trunc(value));
  };
  const probeVariant = probe?.status === 'ok' ? 'outline' : 'warning';
  const dotClass = !available
    ? 'bg-danger'
    : gateEnabled
      ? 'bg-success'
      : 'bg-muted/60';
  return (
    <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border-subtle/80 px-4 py-2.5">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <span className={`h-2 w-2 shrink-0 rounded-full ${dotClass}`} aria-hidden="true" />
        <h3 className="font-mono text-xs font-semibold text-foreground" data-testid="f2-pool-id">
          {poolId}
        </h3>
        <Badge variant={gateEnabled ? 'success' : 'outline'} className="shrink-0 whitespace-nowrap">
          {gateEnabled ? '已启用' : '已禁用'}
        </Badge>
        {!available && (
          <Badge variant="danger" className="shrink-0 whitespace-nowrap">运行时不可用</Badge>
        )}
        <Badge variant="default" className="shrink-0 whitespace-nowrap">
          启用 {activeModelCount} / {totalModelCount} 模型
        </Badge>
        {probe && (
          <Badge variant={probeVariant} className="shrink-0 whitespace-nowrap">
            {probeBadgeText(probe)}
          </Badge>
        )}
        {runtimeName !== poolId && (
          <span className="text-[10px] text-muted">运行时：{runtimeName}</span>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <PoolSwitchPill
          label="启用源池"
          checked={gateEnabled}
          disabled={disabled}
          testId="f2-pool-gate-toggle"
          onChange={setGate}
        />
        <PoolSwitchPill
          label="自动调用"
          checked={autoCall}
          disabled={disabled || config.isPoolControlGlobalLocked(poolId)}
          testId="f2-pool-auto-call"
          onChange={(checked) => config.updatePoolControl(poolId, { default_auto_call: checked })}
        />
        <label
          title="pool_usage_weights"
          className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-border-subtle/80 bg-surface-muted/25 px-2 py-0.5 text-[11px]"
        >
          <span className="text-muted">权重</span>
          <InlineNumberInput
            testId="f2-pool-weight"
            value={weight}
            allowEmpty
            min={0}
            disabled={disabled}
            onChange={setWeight}
          />
        </label>
        <label
          title="pool_concurrency_limits（全局层）"
          className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-border-subtle/80 bg-surface-muted/25 px-2 py-0.5 text-[11px]"
        >
          <span className="text-muted">全局并发</span>
          <InlineNumberInput
            testId="f2-pool-concurrency"
            value={concurrency}
            allowEmpty
            min={0}
            step={1}
            placeholder="不限"
            disabled={disabled}
            onChange={setConcurrency}
          />
        </label>
      </div>
    </header>
  );
}

function PoolRolePills({
  poolId,
  config,
  disabled,
}: {
  poolId: string;
  config: UseSettingsConfigResult;
  disabled: boolean;
}) {
  const rawRoles = asRecord(config.effective.pool_allowed_roles);
  const rawList = rawRoles[poolId];
  const current = Array.isArray(rawList)
    ? rawList.filter((item): item is string => typeof item === 'string')
    : [];
  const toggle = (group: RoleGroupKey, checked: boolean) => {
    let nextRules = current.slice();
    if (!checked) {
      if (nextRules.length === 0) nextRules = ALL_COARSE_ROLES.slice();
      nextRules = removeRoleGroup(nextRules, group);
      if (nextRules.length === 0) return;
    } else if (nextRules.length > 0 && !nextRules.includes(group)) {
      nextRules.push(group);
    } else {
      return;
    }
    config.updateMapEntry('pool_allowed_roles', poolId, nextRules.length > 0 ? nextRules : null);
  };
  return (
    <div className="flex flex-wrap items-center gap-1.5" data-testid={`f2-pool-roles-${poolId}`}>
      <span className="mr-0.5 text-[11px] font-medium text-muted">允许职责</span>
      {ROLE_GROUPS.map((group) => {
        const active = roleMatchesGroup(current, group.key);
        return (
          <label
            key={group.key}
            title={group.key}
            className={`relative inline-flex cursor-pointer items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] transition-colors focus-within:ring-2 focus-within:ring-accent/35 ${
              active
                ? 'border-accent/40 bg-accent/10 font-medium text-accent'
                : 'border-border-subtle bg-surface text-muted hover:text-foreground'
            } ${disabled ? 'cursor-not-allowed opacity-55' : ''}`}
          >
            <input
              type="checkbox"
              data-testid={`f2-pool-role-${group.key}`}
              checked={active}
              disabled={disabled}
              onChange={(event) => toggle(group.key, event.target.checked)}
              className="peer absolute inset-0 z-10 m-0 h-full w-full cursor-pointer opacity-0 disabled:cursor-not-allowed"
            />
            <span
              aria-hidden="true"
              className={`h-1.5 w-1.5 rounded-full ${active ? 'bg-accent' : 'bg-border-strong'}`}
            />
            {group.label}
          </label>
        );
      })}
    </div>
  );
}

function ModelListEditor({
  label,
  items,
  onChange,
  disabled,
  testId,
  placeholder,
}: {
  label: string;
  items: string[];
  onChange: (items: string[]) => void;
  disabled: boolean;
  testId: string;
  placeholder: string;
}) {
  const [draft, setDraft] = React.useState('');
  const add = () => {
    const value = draft.trim();
    if (!value || disabled) return;
    if (!items.includes(value)) onChange([...items, value]);
    setDraft('');
  };
  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-muted">{label}</span>
      <div className="flex flex-wrap gap-1">
        {items.length === 0 ? (
          <span className="text-[10px] text-muted">无</span>
        ) : (
          items.map((item) => (
            <span
              key={item}
              className="inline-flex items-center gap-1 rounded-full border border-border-subtle bg-surface px-2 py-0.5 font-mono text-[10px]"
            >
              {item}
              <button
                type="button"
                aria-label={`移除 ${item}`}
                disabled={disabled}
                onClick={() => onChange(items.filter((existing) => existing !== item))}
                className="text-muted hover:text-danger disabled:opacity-50"
              >
                ×
              </button>
            </span>
          ))
        )}
      </div>
      <div className="flex items-center gap-1.5">
        <input
          type="text"
          data-testid={`${testId}-input`}
          value={draft}
          disabled={disabled}
          placeholder={placeholder}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              add();
            }
          }}
          className="h-7 min-w-0 flex-1 rounded-md border border-border-subtle bg-surface px-2 text-[11px] disabled:opacity-60"
        />
        <Button
          type="button"
          size="sm"
          variant="outline"
          data-testid={`${testId}-add`}
          disabled={disabled || !draft.trim()}
          onClick={add}
        >
          添加
        </Button>
      </div>
    </div>
  );
}

function PoolAdvancedRules({
  poolId,
  controls,
  updatePoolControl,
  disabled,
}: {
  poolId: string;
  controls: PoolModelControl;
  updatePoolControl: (pool: string, partial: Partial<PoolModelControl>) => void;
  disabled: boolean;
}) {
  return (
    <details className="rounded-lg border border-border-subtle/80 bg-surface-muted/25 px-3 py-1.5 text-[11px]">
      <summary className="cursor-pointer select-none font-medium text-muted hover:text-foreground">
        模型黑白名单规则（禁用 {controls.denied_models.length} · 白名单 {controls.allowed_models.length}）
      </summary>
      <div className="mt-2.5 grid grid-cols-1 gap-3 border-t border-border-subtle/70 pt-2.5 md:grid-cols-2">
        <ModelListEditor
          label="显式禁用模型"
          items={controls.denied_models}
          onChange={(denied) => updatePoolControl(poolId, { denied_models: denied })}
          disabled={disabled}
          testId="f2-pool-denied"
          placeholder="输入模型 ID 后添加禁用"
        />
        <ModelListEditor
          label="仅允许白名单模型"
          items={controls.allowed_models}
          onChange={(allowed) => updatePoolControl(poolId, { allowed_models: allowed })}
          disabled={disabled}
          testId="f2-pool-allowed"
          placeholder="输入模型 ID 后添加白名单"
        />
      </div>
    </details>
  );
}

function ModelRow({
  poolId,
  model,
  config,
  disabled,
  modelToggleDisabled,
  modelEnabled,
}: {
  poolId: string;
  model: DiscoveryModel;
  config: UseSettingsConfigResult;
  disabled: boolean;
  modelToggleDisabled: boolean;
  modelEnabled: boolean;
}) {
  const modelId = model.model_id ?? '';
  const modelKey = `${poolId}:${modelId}`;
  const overrides = asRecord(config.effective.model_tier_overrides);
  const currentTier = normalizeTierV2(overrides[modelKey]) ?? '';
  const family = familyLabelOf(model);
  const source = typeof model.model_source === 'string' ? model.model_source : '';
  const sourceLabel = modelSourceLabel(source);
  const detected = normalizeTierV2(model.capability_tier);
  const toggleBlocked = modelToggleDisabled || !modelId || model.available === false;
  return (
    <div
      className="flex flex-wrap items-center justify-between gap-2 bg-surface px-3 py-1.5 sm:flex-nowrap"
      data-testid="f2-model-row"
      data-model-key={modelKey}
      data-model-enabled={modelEnabled ? 'true' : 'false'}
    >
      <div className="flex min-w-0 flex-1 items-center gap-1.5">
        <span
          aria-hidden="true"
          className={`h-1.5 w-1.5 shrink-0 rounded-full ${
            model.available === false
              ? 'bg-danger'
              : modelEnabled
                ? 'bg-success/80'
                : 'bg-muted/60'
          }`}
        />
        <span
          className="min-w-0 truncate font-mono text-[11px] font-medium text-foreground"
          title={model.label && model.label !== modelId ? `${modelId}（${model.label} · ${sourceLabel}）` : `${modelId}（${sourceLabel}）`}
        >
          {modelId || '未知模型'}
        </span>
        <span className="shrink-0 rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[10px] text-muted">
          {family}
        </span>
        {source === 'custom' && (
          <Badge variant="warning" className="shrink-0 whitespace-nowrap text-[9px]">{sourceLabel}</Badge>
        )}
        {model.available === false && (
          <Badge variant="danger" className="shrink-0 whitespace-nowrap text-[9px]">不可用</Badge>
        )}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <select
          aria-label={`${modelId || '模型'} 分级`}
          data-testid="f2-model-tier-select"
          data-model-key={modelKey}
          value={currentTier}
          disabled={disabled}
          onChange={(event) => config.updateModelTierOverride(modelKey, event.target.value as CanonicalTier | '')}
          className={`h-7 w-[176px] shrink-0 rounded-md border px-2 text-[11px] transition-colors disabled:cursor-not-allowed disabled:opacity-55 ${
            currentTier
              ? 'border-accent/45 bg-accent/[0.06] font-medium text-foreground'
              : 'border-border-subtle bg-surface-muted/35 text-muted hover:border-border-strong hover:text-foreground'
          }`}
        >
          <option value="">自动 · {detected ? `${TIER_META[detected].code} ${TIER_META[detected].title}` : '探测档'}</option>
          <optgroup label="审监系列（Audit）">
            {CANONICAL_AUDIT_TIERS.map((tier) => (
              <option key={tier} value={tier}>{TIER_META[tier].label}</option>
            ))}
          </optgroup>
          <optgroup label="执行系列（Execution）">
            {CANONICAL_EXEC_TIERS.map((tier) => (
              <option key={tier} value={tier}>{TIER_META[tier].label}</option>
            ))}
          </optgroup>
        </select>
        <SwitchControl
          size="sm"
          checked={modelEnabled}
          disabled={toggleBlocked}
          testId={`f2-model-enable-toggle-${modelKey}`}
          ariaLabel={`${modelEnabled ? '停用' : '启用'}模型 ${modelId || '未知模型'}`}
          title={toggleBlocked
            ? (model.available === false ? '模型当前不可用' : '当前作用域不可编辑此源池模型开关')
            : (modelEnabled ? '点击停用该模型' : '点击启用该模型')}
          onChange={(checked) => config.togglePoolModelEnabled(poolId, modelId, checked)}
        />
      </div>
    </div>
  );
}

function PoolModelsGrid({
  poolId,
  models,
  inactiveModels,
  config,
  disabled,
  controlDisabled,
  showInactive,
  onToggleInactive,
}: {
  poolId: string;
  models: DiscoveryModel[];
  inactiveModels: DiscoveryModel[];
  config: UseSettingsConfigResult;
  disabled: boolean;
  controlDisabled: boolean;
  showInactive: boolean;
  onToggleInactive: () => void;
}) {
  if (models.length === 0 && inactiveModels.length === 0) {
    return (
      <p className="rounded-lg border border-dashed border-border-subtle bg-surface-muted/15 px-3 py-2.5 text-[11px] text-muted">
        未发现可用模型，可点击右上角「重新探测源池能力」刷新目录。
      </p>
    );
  }
  return (
    <div className="flex flex-col gap-2">
      {models.length > 0 ? (
        <div className="grid grid-cols-1 gap-px overflow-hidden rounded-lg border border-border-subtle/85 bg-border-subtle/70 xl:grid-cols-2">
          {models.map((model) => (
            <ModelRow
              key={model.model_id ?? ''}
              poolId={poolId}
              model={model}
              config={config}
              disabled={disabled}
              modelToggleDisabled={controlDisabled}
              modelEnabled
            />
          ))}
          {models.length % 2 === 1 && <div aria-hidden="true" className="hidden bg-surface xl:block" />}
        </div>
      ) : (
        <p className="text-[11px] text-muted">当前源池没有处于启用态的可用模型。</p>
      )}
      {inactiveModels.length > 0 && (
        <div className="flex flex-col gap-1.5">
          <button
            type="button"
            data-testid="f2-pool-inactive-toggle"
            className="inline-flex items-center gap-1 self-start rounded-md px-1.5 py-0.5 text-[11px] font-medium text-muted transition-colors hover:bg-surface-muted hover:text-foreground"
            onClick={onToggleInactive}
          >
            {showInactive
              ? `▾ 收起已停用 / 过滤模型 (${inactiveModels.length})`
              : `▸ 展开已停用 / 过滤模型 (${inactiveModels.length})`}
          </button>
          {showInactive && (
            <div className="grid grid-cols-1 gap-px overflow-hidden rounded-lg border border-border-subtle/80 bg-border-subtle/60 opacity-85 xl:grid-cols-2">
              {inactiveModels.map((model) => (
                <ModelRow
                  key={model.model_id ?? ''}
                  poolId={poolId}
                  model={model}
                  config={config}
                  disabled={disabled}
                  modelToggleDisabled={controlDisabled}
                  modelEnabled={false}
                />
              ))}
              {inactiveModels.length % 2 === 1 && <div aria-hidden="true" className="hidden bg-surface xl:block" />}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function PoolCard({ poolId, poolInfo, probe, models, config, readOnly }: PoolCardProps) {
  const [showInactive, setShowInactive] = React.useState(false);
  const disabled = readOnly || config.isApplying;
  const gateEnabled = resolvePoolGateEnabled(config.effective, poolId, poolInfo);
  const controlLocked = config.isPoolControlGlobalLocked(poolId);
  const controlDisabled = disabled || controlLocked;
  const scopedControl: PoolModelControl = config.scopedPoolModelControls[poolId] ?? EMPTY_CONTROL;
  const effectiveControl: PoolModelControl = config.effectivePoolModelControls[poolId] ?? EMPTY_CONTROL;
  const sorted = [...models].sort((a, b) => (a.model_id ?? '').localeCompare(b.model_id ?? ''));
  const activeModels = sorted.filter((model) => isModelActive(model, effectiveControl));
  const inactiveModels = sorted.filter((model) => !isModelActive(model, effectiveControl));
  return (
    <article
      data-testid="f2-pool-card"
      data-pool={poolId}
      className={`flex flex-col overflow-hidden rounded-xl border transition-colors ${
        gateEnabled
          ? 'border-border-subtle bg-surface shadow-[var(--synodx-shadow)]'
          : 'border-border-subtle/75 bg-surface-muted/25 opacity-85'
      }`}
    >
      <PoolCardHeader
        poolId={poolId}
        poolInfo={poolInfo}
        probe={probe}
        config={config}
        disabled={disabled}
        gateEnabled={gateEnabled}
        autoCall={scopedControl.default_auto_call}
        activeModelCount={activeModels.length}
        totalModelCount={sorted.length}
      />
      <div className="flex flex-col gap-2.5 px-4 py-3">
        {controlLocked && (
          <p
            data-testid="f2-pool-control-global-lock"
            className="rounded-lg border border-warning/40 bg-warning/10 px-3 py-1.5 text-[11px] text-warning"
          >
            该源池同时存在全局与项目层模型控制（global+project），为防跨层泄漏或覆盖全局原名单，请切回「写入项目层」编辑。
          </p>
        )}
        <div className="flex flex-col gap-2 lg:flex-row lg:items-start lg:justify-between">
          <PoolRolePills poolId={poolId} config={config} disabled={disabled} />
          <div className="min-w-[260px]">
            <PoolAdvancedRules
              poolId={poolId}
              controls={scopedControl}
              updatePoolControl={config.updatePoolControl}
              disabled={controlDisabled}
            />
          </div>
        </div>
        <PoolModelsGrid
          poolId={poolId}
          models={activeModels}
          inactiveModels={inactiveModels}
          config={config}
          disabled={disabled}
          controlDisabled={controlDisabled}
          showInactive={showInactive}
          onToggleInactive={() => setShowInactive((value) => !value)}
        />
      </div>
    </article>
  );
}
