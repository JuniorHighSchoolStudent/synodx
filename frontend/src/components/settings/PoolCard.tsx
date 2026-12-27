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
  { key: 'EXEC', label: 'EXEC 执行' },
  { key: 'REVIEW', label: 'REVIEW 评审' },
  { key: 'SUP', label: 'SUP 监督' },
  { key: 'ADVISORY', label: 'ADVISORY 顾问' },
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
      className="h-7 w-20 rounded-md border border-border-subtle bg-surface px-2 text-xs text-foreground disabled:cursor-not-allowed disabled:opacity-60"
    />
  );
}

function PoolToggleLabel({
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
    <label className="inline-flex items-center gap-1.5 whitespace-nowrap text-[11px]">
      <input
        type="checkbox"
        data-testid={testId}
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
        className="h-3.5 w-3.5 accent-accent disabled:cursor-not-allowed"
      />
      {label}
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
}: {
  poolId: string;
  poolInfo?: DiscoveryPool;
  probe?: DiscoveryProbe;
  config: UseSettingsConfigResult;
  disabled: boolean;
  gateEnabled: boolean;
  autoCall: boolean;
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
  return (
    <header className="flex flex-col gap-2.5 border-b border-border-subtle px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5">
        <h3 className="font-mono text-xs font-semibold" data-testid="f2-pool-id">{poolId}</h3>
        <Badge variant={available ? 'success' : 'danger'} className="shrink-0 whitespace-nowrap">
          {available ? '运行时可用' : '运行时不可用'}
        </Badge>
        <Badge variant={gateEnabled ? 'success' : 'outline'} className="shrink-0 whitespace-nowrap">
          {gateEnabled ? '已启用' : '已禁用'}
        </Badge>
        {probe && (
          <Badge variant={probeVariant} className="shrink-0 whitespace-nowrap">
            {probeBadgeText(probe)}
          </Badge>
        )}
        <span className="text-[10px] text-muted">运行时：{runtimeName}</span>
      </div>
      <div className="flex flex-wrap items-end gap-x-4 gap-y-2">
        <PoolToggleLabel
          label="启用源池"
          checked={gateEnabled}
          disabled={disabled}
          testId="f2-pool-gate-toggle"
          onChange={setGate}
        />
        <PoolToggleLabel
          label="默认自动调用"
          checked={autoCall}
          disabled={disabled || config.isPoolControlGlobalLocked(poolId)}
          testId="f2-pool-auto-call"
          onChange={(checked) => config.updatePoolControl(poolId, { default_auto_call: checked })}
        />
        <label className="inline-flex items-center gap-1.5 whitespace-nowrap text-[11px]">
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
        <label className="inline-flex items-center gap-1.5 whitespace-nowrap text-[11px]">
          <span className="text-muted">并发上限（全局层）</span>
          <InlineNumberInput
            testId="f2-pool-concurrency"
            value={concurrency}
            allowEmpty
            min={0}
            step={1}
            placeholder="未限制"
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
    <div className="flex flex-wrap items-center gap-2" data-testid={`f2-pool-roles-${poolId}`}>
      <span className="text-[11px] text-muted">允许角色</span>
      {ROLE_GROUPS.map((group) => (
        <label
          key={group.key}
          className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-border-subtle bg-surface-muted px-2 py-0.5 text-[11px]"
        >
          <input
            type="checkbox"
            data-testid={`f2-pool-role-${group.key}`}
            checked={roleMatchesGroup(current, group.key)}
            disabled={disabled}
            onChange={(event) => toggle(group.key, event.target.checked)}
            className="h-3 w-3 accent-accent disabled:cursor-not-allowed"
          />
          {group.label}
        </label>
      ))}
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
    <details className="rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-1.5 text-[11px]">
      <summary className="cursor-pointer select-none text-muted">
        黑白名单高级规则（已禁用 {controls.denied_models.length} / 允许 {controls.allowed_models.length}）
      </summary>
      <div className="mt-2 grid grid-cols-1 gap-2.5 md:grid-cols-2">
        <ModelListEditor
          label="显式禁用模型（denied_models）"
          items={controls.denied_models}
          onChange={(denied) => updatePoolControl(poolId, { denied_models: denied })}
          disabled={disabled}
          testId="f2-pool-denied"
          placeholder="输入模型 ID 后添加禁用"
        />
        <ModelListEditor
          label="仅允许白名单（allowed_models）"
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
}: {
  poolId: string;
  model: DiscoveryModel;
  config: UseSettingsConfigResult;
  disabled: boolean;
}) {
  const modelId = model.model_id ?? '';
  const modelKey = `${poolId}:${modelId}`;
  const overrides = asRecord(config.effective.model_tier_overrides);
  const currentTier = normalizeTierV2(overrides[modelKey]) ?? '';
  const family = familyLabelOf(model);
  const source = typeof model.model_source === 'string' ? model.model_source : '';
  const sourceLabel = modelSourceLabel(source);
  const detected = normalizeTierV2(model.capability_tier);
  const sourceVariant = source === 'custom' ? 'warning' : source === 'official' ? 'default' : 'outline';
  return (
    <div
      className="flex flex-col gap-1.5 rounded-md border border-border-subtle bg-surface px-2.5 py-2"
      data-testid="f2-model-row"
      data-model-key={modelKey}
    >
      <div className="flex items-center gap-1.5">
        <span
          className="min-w-0 flex-1 truncate font-mono text-[11px] font-medium"
          title={model.label && model.label !== modelId ? `${modelId}（${model.label}）` : modelId}
        >
          {modelId || '未知模型'}
        </span>
        <Badge variant="outline" className="shrink-0 whitespace-nowrap text-[10px]">{family}</Badge>
        <Badge variant={sourceVariant} className="shrink-0 whitespace-nowrap text-[10px]">{sourceLabel}</Badge>
        {model.available === false && (
          <Badge variant="danger" className="shrink-0 whitespace-nowrap text-[10px]">不可用</Badge>
        )}
      </div>
      <label className="flex items-center gap-1.5 text-[10px] text-muted">
        <span>分级</span>
        <select
          data-testid="f2-model-tier-select"
          data-model-key={modelKey}
          value={currentTier}
          disabled={disabled}
          onChange={(event) => config.updateModelTierOverride(modelKey, event.target.value as CanonicalTier | '')}
          className="h-7 min-w-0 flex-1 rounded-md border border-border-subtle bg-surface px-2 text-[11px] text-foreground disabled:cursor-not-allowed disabled:opacity-60"
        >
          <option value="">自动（{detected ? TIER_META[detected].label : '沿用探测档'}）</option>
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
      </label>
    </div>
  );
}

function PoolModelsGrid({
  poolId,
  models,
  inactiveModels,
  config,
  disabled,
  showInactive,
  onToggleInactive,
}: {
  poolId: string;
  models: DiscoveryModel[];
  inactiveModels: DiscoveryModel[];
  config: UseSettingsConfigResult;
  disabled: boolean;
  showInactive: boolean;
  onToggleInactive: () => void;
}) {
  if (models.length === 0 && inactiveModels.length === 0) {
    return (
      <p className="rounded-md border border-dashed border-border-subtle px-2.5 py-3 text-[11px] text-muted">
        未发现可用模型，可点击「重新探测源池能力」刷新。
      </p>
    );
  }
  return (
    <div className="flex flex-col gap-2">
      {models.length > 0 ? (
        <div className="grid grid-cols-1 gap-1.5 md:grid-cols-2">
          {models.map((model) => (
            <ModelRow key={model.model_id ?? ''} poolId={poolId} model={model} config={config} disabled={disabled} />
          ))}
        </div>
      ) : (
        <p className="text-[11px] text-muted">当前源池没有启用的可用模型。</p>
      )}
      {inactiveModels.length > 0 && (
        <div className="flex flex-col gap-1.5">
          <button
            type="button"
            data-testid="f2-pool-inactive-toggle"
            className="self-start text-[11px] text-muted underline-offset-2 hover:text-foreground hover:underline"
            onClick={onToggleInactive}
          >
            {showInactive
              ? `收起已停用/不可用模型 (${inactiveModels.length})`
              : `展开已停用/不可用模型 (${inactiveModels.length})`}
          </button>
          {showInactive && (
            <div className="grid grid-cols-1 gap-1.5 md:grid-cols-2">
              {inactiveModels.map((model) => (
                <ModelRow key={model.model_id ?? ''} poolId={poolId} model={model} config={config} disabled={disabled} />
              ))}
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
      className={`flex flex-col rounded-lg border bg-surface ${
        gateEnabled ? 'border-border-subtle' : 'border-border-subtle opacity-90'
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
      />
      <div className="flex flex-col gap-2.5 px-3 py-2.5">
        {controlLocked && (
          <p
            data-testid="f2-pool-control-global-lock"
            className="rounded-md border border-warning/40 bg-warning/10 px-2.5 py-1.5 text-[11px] text-warning"
          >
            该源池同时存在全局与项目层模型控制（global+project），为防跨层泄漏或覆盖全局原名单，请切回「写入项目层」编辑。
          </p>
        )}
        <PoolRolePills poolId={poolId} config={config} disabled={disabled} />
        <PoolAdvancedRules
          poolId={poolId}
          controls={scopedControl}
          updatePoolControl={config.updatePoolControl}
          disabled={controlDisabled}
        />
        <PoolModelsGrid
          poolId={poolId}
          models={activeModels}
          inactiveModels={inactiveModels}
          config={config}
          disabled={disabled}
          showInactive={showInactive}
          onToggleInactive={() => setShowInactive((value) => !value)}
        />
      </div>
    </article>
  );
}
