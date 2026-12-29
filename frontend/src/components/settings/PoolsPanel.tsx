import * as React from 'react';
import { Loader2, Search } from 'lucide-react';
import {
  clearPoolCooldown,
  describeApiError,
  triggerDiscoveryScan,
  type ActiveCooldown,
  type DiscoveryModel,
  type DiscoveryPool,
} from '../../lib/settingsApi';
import { asRecord, cn } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent } from '../ui/card';
import { PoolCard, resolvePoolGateEnabled } from './PoolCard';
import type { UseSettingsConfigResult } from './useSettingsConfig';

export interface PoolsPanelProps {
  config: UseSettingsConfigResult;
  readOnly: boolean;
}

type PoolFilter = 'all' | 'enabled' | 'disabled';

const FILTER_OPTIONS: Array<{ id: PoolFilter; label: string }> = [
  { id: 'all', label: '全部' },
  { id: 'enabled', label: '已启用' },
  { id: 'disabled', label: '已禁用' },
];

function poolIdOfPool(pool: DiscoveryPool): string {
  if (typeof pool.pool === 'string' && pool.pool.trim()) return pool.pool.trim();
  return typeof pool.runtime === 'string' ? pool.runtime.trim() : '';
}

function poolIdOfModel(model: DiscoveryModel): string {
  const raw = model.pool ?? model.backend_pool_id ?? model.runtime;
  return typeof raw === 'string' ? raw.trim() : '';
}

function collectPoolIds(config: UseSettingsConfigResult): string[] {
  const ids = new Set<string>();
  const add = (value: string) => {
    if (value && value !== 'local-cli') ids.add(value);
  };
  for (const pool of config.summary?.discovery?.pools ?? []) add(poolIdOfPool(pool));
  for (const model of config.summary?.discovery?.models ?? []) add(poolIdOfModel(model));
  const eff = config.effective;
  for (const field of ['pool_gates', 'pool_usage_weights', 'pool_concurrency_limits', 'pool_allowed_roles']) {
    for (const key of Object.keys(asRecord(eff[field]))) add(key.trim());
  }
  for (const key of Object.keys(config.effectivePoolModelControls)) add(key.trim());
  return [...ids].sort((a, b) => a.localeCompare(b));
}

function modelsForPool(models: DiscoveryModel[], poolId: string): DiscoveryModel[] {
  return models.filter((model) => poolIdOfModel(model) === poolId);
}

function poolMatchesSearch(poolId: string, models: DiscoveryModel[], query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  if (poolId.toLowerCase().includes(needle)) return true;
  return models.some((model) => {
    const haystack = `${model.model_id ?? ''} ${model.origin_family ?? ''} ${model.declared_family ?? ''}`;
    return haystack.toLowerCase().includes(needle);
  });
}

function findPoolInfo(config: UseSettingsConfigResult, poolId: string): DiscoveryPool | undefined {
  return (config.summary?.discovery?.pools ?? []).find((pool) => poolIdOfPool(pool) === poolId);
}

const COOLDOWN_REASON_LABELS: Record<string, string> = {
  probe_failed: '探测失败',
  quota_exhausted: '配额耗尽',
  rate_limited: '触发限流',
  runtime_failure: '运行失败',
  cooldown_active: '冷却中',
  unknown: '未知',
};

function cooldownReasonLabel(value: unknown): string {
  const raw = typeof value === 'string' ? value.trim() : '';
  if (!raw) return '未知';
  return COOLDOWN_REASON_LABELS[raw] ?? COOLDOWN_REASON_LABELS[raw.toLowerCase()] ?? raw;
}

function PoolsToolbar({
  query,
  onQueryChange,
  filter,
  onFilterChange,
  readOnly,
  scanning,
  onScan,
  scanNotice,
  totalPools,
  enabledPools,
  totalModels,
}: {
  query: string;
  onQueryChange: (value: string) => void;
  filter: PoolFilter;
  onFilterChange: (value: PoolFilter) => void;
  readOnly: boolean;
  scanning: boolean;
  onScan: () => void;
  scanNotice: string | null;
  totalPools: number;
  enabledPools: number;
  totalModels: number;
}) {
  return (
    <Card>
      <CardContent className="flex flex-col gap-2.5 px-3.5 py-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="relative min-w-[220px] flex-1">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
            <input
              type="search"
              data-testid="f2-pool-search"
              value={query}
              onChange={(event) => onQueryChange(event.target.value)}
              placeholder="搜索源池 ID、模型名称或归属家族…"
              className="h-8 w-full rounded-lg border border-border-subtle bg-surface pl-8 pr-2.5 text-xs transition-colors hover:border-border-strong focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/20"
            />
          </div>
          <div className="flex items-center gap-1 rounded-full border border-border-subtle bg-surface-muted p-0.5">
            {FILTER_OPTIONS.map((option) => (
              <button
                key={option.id}
                type="button"
                data-testid={`f2-pool-filter-${option.id}`}
                aria-pressed={filter === option.id}
                onClick={() => onFilterChange(option.id)}
                className={cn(
                  'rounded-full border px-3 py-1 text-[11px] transition-colors',
                  filter === option.id
                    ? 'border-foreground/35 bg-surface-muted/80 font-medium text-foreground'
                    : 'border-transparent text-muted hover:text-foreground',
                )}
              >
                {option.label}
              </button>
            ))}
          </div>
          <Button
            size="sm"
            variant="outline"
            data-testid="f2-discover-scan"
            disabled={readOnly || scanning}
            onClick={onScan}
          >
            {scanning ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
            {scanning ? '探测中…' : '重新探测源池能力'}
          </Button>
        </div>
        {!readOnly && totalPools > 0 && (
          <div className="flex flex-wrap items-center gap-2 border-t border-border-subtle/70 pt-2 text-[11px] text-muted">
            <span>源池总览：</span>
            <Badge variant="success">已启用 {enabledPools} / {totalPools}</Badge>
            <Badge variant="outline">已发现模型 {totalModels} 个</Badge>
            <span className="ml-auto hidden text-[10px] sm:inline">修改权重、角色与模型分级后通过顶部保存栏统一提交</span>
          </div>
        )}
        {scanNotice && (
          <p data-testid="f2-scan-notice" className="text-[11px] text-accent">{scanNotice}</p>
        )}
      </CardContent>
    </Card>
  );
}

function CooldownsBar({ config, readOnly }: { config: UseSettingsConfigResult; readOnly: boolean }) {
  const summary = config.summary;
  const cooldowns = summary?.active_cooldowns ?? [];
  const hiddenCount = summary?.active_cooldown_count;
  const [busyKey, setBusyKey] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const handleClear = async (item: ActiveCooldown) => {
    const pool = typeof item.pool === 'string' ? item.pool : '';
    const model = typeof item.model_id === 'string'
      ? item.model_id
      : typeof item.model === 'string' ? item.model : '';
    if (!pool || !model) return;
    const key = `${pool}::${model}`;
    setBusyKey(key);
    setNotice(null);
    try {
      await clearPoolCooldown(pool, model, config.projectId);
      setNotice(`已解除冷却：${pool} / ${model}`);
      await config.reload();
    } catch (error) {
      setNotice(`解除冷却失败：${describeApiError(error)}`);
    } finally {
      setBusyKey(null);
    }
  };
  return (
    <section
      data-testid="f2-cooldowns-bar"
      className="flex flex-col gap-2 rounded-lg border border-border-subtle bg-surface px-3 py-2 text-[11px]"
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">活跃冷却模型</span>
        <Badge variant={cooldowns.length > 0 || (hiddenCount ?? 0) > 0 ? 'warning' : 'outline'}>
          {readOnly && typeof hiddenCount === 'number' ? hiddenCount : cooldowns.length}
        </Badge>
        {cooldowns.length === 0 && (
          <span className="text-muted">
            {readOnly && hiddenCount ? `只读视图不展示 ${hiddenCount} 项冷却明细` : '当前无活跃冷却模型'}
          </span>
        )}
      </div>
      {cooldowns.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {cooldowns.map((item, index) => {
            const pool = typeof item.pool === 'string' ? item.pool : '';
            const model = typeof item.model_id === 'string'
              ? item.model_id
              : typeof item.model === 'string' ? item.model : '';
            const key = `${pool}::${model}`;
            const remaining = typeof item.remaining_sec === 'number' ? Math.max(0, Math.round(item.remaining_sec)) : null;
            return (
              <div
                key={`${key}-${index}`}
                className="flex items-center gap-2 rounded-md border border-border-subtle bg-surface-muted/50 px-2 py-1"
              >
                <span className="font-mono">{pool} / {model}</span>
                <span className="text-muted">
                  原因：{cooldownReasonLabel(item.cooldown_reason)}
                  {remaining !== null ? ` · 剩余 ${remaining} 秒` : ''}
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  data-testid={`f2-cooldown-clear-${pool}-${model}`}
                  disabled={readOnly || busyKey === key}
                  onClick={() => { void handleClear(item); }}
                >
                  清除冷却
                </Button>
              </div>
            );
          })}
        </div>
      )}
      {notice && <p className="text-muted">{notice}</p>}
    </section>
  );
}

export function PoolsPanel({ config, readOnly }: PoolsPanelProps) {
  const [query, setQuery] = React.useState('');
  const [filter, setFilter] = React.useState<PoolFilter>('all');
  const [scanning, setScanning] = React.useState(false);
  const [scanNotice, setScanNotice] = React.useState<string | null>(null);
  const models = config.summary?.discovery?.models ?? [];
  const pools = collectPoolIds(config);
  const visiblePools = pools.filter((poolId) => {
    const info = findPoolInfo(config, poolId);
    const enabled = resolvePoolGateEnabled(config.effective, poolId, info);
    if (filter === 'enabled' && !enabled) return false;
    if (filter === 'disabled' && enabled) return false;
    return poolMatchesSearch(poolId, modelsForPool(models, poolId), query);
  });
  const enabledPoolCount = pools.filter((poolId) => (
    resolvePoolGateEnabled(config.effective, poolId, findPoolInfo(config, poolId))
  )).length;
  const handleScan = async () => {
    setScanning(true);
    setScanNotice(null);
    try {
      const result = await triggerDiscoveryScan(config.projectId);
      setScanNotice(`已重新探测源池能力（模型 ${result.models?.length ?? 0} 个）`);
      await config.reload();
    } catch (error) {
      setScanNotice(`重新探测失败：${describeApiError(error)}`);
    } finally {
      setScanning(false);
    }
  };
  return (
    <div className="flex flex-col gap-3" data-testid="f2-pools-panel">
      <PoolsToolbar
        query={query}
        onQueryChange={setQuery}
        filter={filter}
        onFilterChange={setFilter}
        readOnly={readOnly}
        scanning={scanning}
        onScan={() => { void handleScan(); }}
        scanNotice={scanNotice}
        totalPools={pools.length}
        enabledPools={enabledPoolCount}
        totalModels={models.length}
      />
      <CooldownsBar config={config} readOnly={readOnly} />
      {config.error && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
          配置摘要加载失败：{config.error}
        </div>
      )}
      {config.summary && pools.length === 0 && readOnly && (
        <div className="rounded-lg border border-border-subtle bg-surface-muted/40 px-3 py-2 text-xs text-muted" data-testid="f2-pools-readonly-empty">
          只读视图仅展示源池数量（{config.summary.discovery?.pool_count ?? '未知'}），不暴露源池明细配置。
        </div>
      )}
      {visiblePools.length === 0 ? (
        !config.loading && !(readOnly && pools.length === 0) ? (
          <div className="rounded-lg border border-dashed border-border-subtle bg-surface px-3 py-6 text-center text-xs text-muted">
            {pools.length === 0 ? '当前项目未发现任何源池' : '当前筛选条件下没有匹配的源池'}
          </div>
        ) : null
      ) : (
        <div className="flex flex-col gap-3">
          {visiblePools.map((poolId) => {
            const info = findPoolInfo(config, poolId);
            const probe = config.summary?.discovery?.probes?.[poolId];
            return (
              <PoolCard
                key={poolId}
                poolId={poolId}
                poolInfo={info}
                probe={probe}
                models={modelsForPool(models, poolId)}
                config={config}
                readOnly={readOnly}
              />
            );
          })}
        </div>
      )}
    </div>
  );
}
