import * as React from 'react';
import {
  FileCode2,
  Loader2,
  Puzzle,
  RefreshCw,
  Search,
  ShieldCheck,
} from 'lucide-react';
import { ApiError } from '../../lib/api';
import {
  fetchPluginsView,
  isAbortError,
  togglePlugin,
  type PluginRow,
  type PluginsViewResponse,
} from '../../lib/interconnectApi';
import { describeApiError } from '../../lib/settingsApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent } from '../ui/card';
import { PluginDetailSheet, resolvePluginCatalog } from './PluginDetailSheet';

export interface PluginsPanelProps {
  projectId?: string;
  redacted?: boolean;
  refreshToken?: number;
}

type PluginFilter = 'all' | 'enabled' | 'disabled';

const FILTER_OPTIONS: Array<{ id: PluginFilter; label: string }> = [
  { id: 'all', label: '全部' },
  { id: 'enabled', label: '已启用' },
  { id: 'disabled', label: '已停用' },
];

interface PluginsLoadState {
  key: string;
  view: PluginsViewResponse | null;
  loading: boolean;
  error: string | null;
}

function pluginStateLabel(state: string | undefined): string {
  if (state === 'enabled') return '已启用';
  if (state === 'draining') return '停用中';
  return '已停用';
}

function pluginStateVariant(state: string | undefined): 'success' | 'warning' | 'outline' {
  if (state === 'enabled') return 'success';
  if (state === 'draining') return 'warning';
  return 'outline';
}

function PluginIcon({ pluginId }: { pluginId: string }) {
  if (pluginId === 'project_spec.trellis') {
    return (
      <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-accent/20 bg-accent/10 text-accent">
        <FileCode2 className="h-4 w-4" />
      </span>
    );
  }
  if (pluginId === 'builtin.doc_governance') {
    return (
      <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-success/30 bg-success/10 text-success">
        <ShieldCheck className="h-4 w-4" />
      </span>
    );
  }
  return (
    <span className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-border-subtle bg-surface-muted text-muted">
      <Puzzle className="h-4 w-4" />
    </span>
  );
}

function PluginsToolbar({
  query,
  onQueryChange,
  filter,
  onFilterChange,
  loading,
  onRefresh,
}: {
  query: string;
  onQueryChange: (value: string) => void;
  filter: PluginFilter;
  onFilterChange: (value: PluginFilter) => void;
  loading: boolean;
  onRefresh: () => void;
}) {
  return (
    <Card>
      <CardContent className="flex flex-wrap items-center gap-2.5 px-3.5 py-3">
        <div className="relative min-w-[220px] flex-1">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
          <input
            type="search"
            data-testid="f2-plugin-search"
            value={query}
            onChange={(event) => onQueryChange(event.target.value)}
            placeholder="搜索插件名称、ID 或标签…"
            className="h-8 w-full rounded-lg border border-border-subtle bg-surface pl-8 pr-2.5 text-xs transition-colors hover:border-border-strong focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/20"
          />
        </div>
        <div className="flex items-center gap-1 rounded-full border border-border-subtle bg-surface-muted p-0.5">
          {FILTER_OPTIONS.map((option) => (
            <button
              key={option.id}
              type="button"
              data-testid={`f2-plugin-filter-${option.id}`}
              aria-pressed={filter === option.id}
              onClick={() => onFilterChange(option.id)}
              className={`rounded-full border px-3 py-1 text-[11px] transition-colors ${
                filter === option.id
                  ? 'border-foreground/35 bg-surface-muted/80 font-medium text-foreground'
                  : 'border-transparent text-muted hover:text-foreground'
              }`}
            >
              {option.label}
            </button>
          ))}
        </div>
        <Button size="sm" variant="outline" data-testid="f2-plugin-refresh" onClick={onRefresh}>
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
          {loading ? '刷新中…' : '刷新'}
        </Button>
      </CardContent>
    </Card>
  );
}

function PluginCard({
  plugin,
  busy,
  redacted,
  onToggle,
  onInspect,
}: {
  plugin: PluginRow;
  busy: boolean;
  redacted: boolean;
  onToggle: (plugin: PluginRow) => void;
  onInspect: (plugin: PluginRow) => void;
}) {
  const catalog = resolvePluginCatalog(plugin.plugin_id);
  const enabled = plugin.state === 'enabled';
  return (
    <article
      data-testid="f2-plugin-card"
      data-plugin-id={plugin.plugin_id}
      className={`flex flex-col gap-3.5 rounded-xl border p-4 transition-colors ${
        enabled
          ? 'border-border-subtle bg-surface shadow-[var(--synodx-shadow)]'
          : 'border-border-subtle/80 bg-surface-muted/20'
      }`}
    >
      <div className="flex items-start gap-3">
        <PluginIcon pluginId={plugin.plugin_id} />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="min-w-0 break-words text-sm font-semibold text-foreground">{catalog.title}</h3>
            <Badge variant={pluginStateVariant(plugin.state)} data-testid="f2-plugin-status">
              {pluginStateLabel(plugin.state)}
            </Badge>
          </div>
          <code className="mt-0.5 block truncate font-mono text-[10px] text-muted">{plugin.plugin_id}</code>
        </div>
      </div>
      <p className="text-xs leading-5 text-muted">{catalog.description}</p>
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border-subtle/70 bg-surface-muted/30 px-2.5 py-1.5 text-[11px]">
        <div className="flex flex-wrap items-center gap-1.5">
          {catalog.tags.map((tag) => <Badge key={tag} variant="outline">{tag}</Badge>)}
        </div>
        <span className="text-muted">
          规范 <strong className="font-semibold text-foreground">{plugin.spec_count ?? 0}</strong> 份 · 任务{' '}
          <strong className="font-semibold text-foreground">{plugin.task_count ?? 0}</strong> 项
        </span>
      </div>
      <div className="mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle/80 pt-3">
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant={enabled ? 'outline' : 'default'}
            data-testid="f2-plugin-toggle"
            data-plugin-id={plugin.plugin_id}
            disabled={redacted || busy}
            onClick={() => onToggle(plugin)}
          >
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
            {enabled ? '停用插件' : '启用插件'}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            data-testid="f2-plugin-inspect"
            data-plugin-id={plugin.plugin_id}
            onClick={() => onInspect(plugin)}
          >
            查看规范与索引
          </Button>
        </div>
        {redacted && <span className="text-[10px] text-warning">只读视图不可启停插件</span>}
      </div>
    </article>
  );
}

function filterPlugins(
  plugins: PluginRow[],
  filter: PluginFilter,
  query: string,
): PluginRow[] {
  const needle = query.trim().toLowerCase();
  return plugins.filter((plugin) => {
    const enabled = plugin.state === 'enabled';
    if (filter === 'enabled' && !enabled) return false;
    if (filter === 'disabled' && enabled) return false;
    if (!needle) return true;
    const catalog = resolvePluginCatalog(plugin.plugin_id);
    const haystack = `${plugin.plugin_id} ${catalog.title} ${catalog.description} ${catalog.tags.join(' ')}`;
    return haystack.toLowerCase().includes(needle);
  });
}

function usePluginsLoader(
  projectId: string | undefined,
  refreshToken: number | undefined,
  reloadTick: number,
) {
  const requestKey = projectId ?? '';
  const [state, setState] = React.useState<PluginsLoadState>({
    key: requestKey,
    view: null,
    loading: true,
    error: null,
  });
  const seqRef = React.useRef(0);

  React.useEffect(() => {
    const seq = ++seqRef.current;
    const controller = new AbortController();
    const key = projectId ?? '';
    setState((prev) => (
      prev.key === key
        ? { ...prev, loading: true, error: null }
        : { key, view: null, loading: true, error: null }
    ));
    fetchPluginsView(projectId, controller.signal)
      .then((view) => {
        if (seq !== seqRef.current) return;
        setState({ key, view, loading: false, error: null });
      })
      .catch((error: unknown) => {
        if (seq !== seqRef.current || isAbortError(error)) return;
        setState({ key, view: null, loading: false, error: describeApiError(error) });
      });
    return () => controller.abort();
  }, [projectId, refreshToken, reloadTick]);

  if (state.key !== requestKey) {
    return { view: null, loading: true, error: null };
  }
  return { view: state.view, loading: state.loading, error: state.error };
}

function PluginsGrid({
  plugins,
  visible,
  loading,
  view,
  busyPluginId,
  readOnly,
  onToggle,
  onInspect,
}: {
  plugins: PluginRow[];
  visible: PluginRow[];
  loading: boolean;
  view: PluginsViewResponse | null;
  busyPluginId: string | null;
  readOnly: boolean;
  onToggle: (plugin: PluginRow) => void;
  onInspect: (plugin: PluginRow) => void;
}) {
  if (loading && !view) {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-border-subtle bg-surface-muted px-4 py-8 text-xs text-muted">
        <Loader2 className="h-4 w-4 animate-spin" />正在加载插件视图…
      </div>
    );
  }
  if (visible.length === 0) {
    return (
      <div className="rounded-lg border border-dashed border-border-subtle bg-surface px-3 py-6 text-center text-xs text-muted">
        {plugins.length === 0 ? '当前项目暂无可见插件' : '当前筛选条件下没有匹配的插件'}
      </div>
    );
  }
  return (
    <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
      {visible.map((plugin) => (
        <PluginCard
          key={plugin.plugin_id}
          plugin={plugin}
          busy={busyPluginId === plugin.plugin_id}
          redacted={readOnly}
          onToggle={onToggle}
          onInspect={onInspect}
        />
      ))}
    </div>
  );
}

export function PluginsPanel({ projectId, redacted, refreshToken }: PluginsPanelProps) {
  const readOnly = redacted === true;
  const [query, setQuery] = React.useState('');
  const [filter, setFilter] = React.useState<PluginFilter>('all');
  const [reloadTick, setReloadTick] = React.useState(0);
  const [selectedPluginId, setSelectedPluginId] = React.useState<string | null>(null);
  const [busyPluginId, setBusyPluginId] = React.useState<string | null>(null);
  const [conflict, setConflict] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const { view, loading, error } = usePluginsLoader(projectId, refreshToken, reloadTick);

  React.useEffect(() => {
    setConflict(null);
    setNotice(null);
    setSelectedPluginId(null);
  }, [projectId]);

  const plugins = view?.plugins ?? [];
  const visible = filterPlugins(plugins, filter, query);
  const selectedPlugin = plugins.find((item) => item.plugin_id === selectedPluginId) ?? null;

  const handleToggle = async (plugin: PluginRow) => {
    if (readOnly || busyPluginId) return;
    const enabled = plugin.state !== 'enabled';
    setBusyPluginId(plugin.plugin_id);
    setConflict(null);
    setNotice(null);
    try {
      await togglePlugin({
        plugin_id: plugin.plugin_id,
        enabled,
        expected_sha256: view?.project_sha256 ?? null,
        project_id: projectId,
      });
      setNotice(`已${enabled ? '启用' : '停用'}插件：${plugin.plugin_id}`);
      setReloadTick((value) => value + 1);
    } catch (toggleError: unknown) {
      if (toggleError instanceof ApiError && toggleError.status === 409) {
        setConflict(`插件启停冲突（409 ${toggleError.code}）：配置摘要已变化，请刷新后重试。`);
      } else {
        setNotice(`插件启停失败：${describeApiError(toggleError)}`);
      }
    } finally {
      setBusyPluginId(null);
    }
  };

  return (
    <div className="flex flex-col gap-3" data-testid="f2-plugins-panel">
      <PluginsToolbar
        query={query}
        onQueryChange={setQuery}
        filter={filter}
        onFilterChange={setFilter}
        loading={loading}
        onRefresh={() => setReloadTick((value) => value + 1)}
      />
      {conflict && (
        <div
          role="alert"
          data-testid="f2-plugin-conflict"
          className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger"
        >
          {conflict}
        </div>
      )}
      {notice && (
        <p data-testid="f2-plugin-notice" className="text-[11px] text-muted">{notice}</p>
      )}
      {error && (
        <div className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">
          插件视图加载失败：{error}
        </div>
      )}
      <PluginsGrid
        plugins={plugins}
        visible={visible}
        loading={loading}
        view={view}
        busyPluginId={busyPluginId}
        readOnly={readOnly}
        onToggle={(item) => { void handleToggle(item); }}
        onInspect={(item) => setSelectedPluginId(item.plugin_id)}
      />
      <PluginDetailSheet
        plugin={selectedPlugin}
        view={view}
        onOpenChange={(open) => {
          if (!open) setSelectedPluginId(null);
        }}
      />
    </div>
  );
}
