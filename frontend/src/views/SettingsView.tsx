import * as React from 'react';
import { Activity, Eye, Link2, Loader2, Plug, Server, SlidersHorizontal } from 'lucide-react';
import type { DashboardSnapshot } from '../lib/api';
import { asRecord, cn } from '../lib/utils';
import { DiagnosticsPanel } from '../components/settings/DiagnosticsPanel';
import { InterconnectPanel } from '../components/settings/InterconnectPanel';
import { PluginsPanel } from '../components/settings/PluginsPanel';
import { PoolsPanel } from '../components/settings/PoolsPanel';
import { SettingsSaveBar } from '../components/settings/SettingsSaveBar';
import { StrategyPanel } from '../components/settings/StrategyPanel';
import { useSettingsConfig, type UseSettingsConfigResult } from '../components/settings/useSettingsConfig';
import { ViewShell } from './ViewShell';

export interface SettingsViewProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  isLoading: boolean;
  error?: string | null;
  refreshToken?: number;
  onRefresh?: () => void;
  onProjectsChanged?: () => void;
}

type SettingsPanelId = 'strategy' | 'pools' | 'plugins' | 'interconnect' | 'diagnostics';

interface NavItem {
  id: SettingsPanelId;
  label: string;
  caption: string;
  icon: React.ComponentType<{ className?: string }>;
}

const NAV_ITEMS: NavItem[] = [
  { id: 'strategy', label: '调度与审监策略', caption: '预设、法定人数与分级', icon: SlidersHorizontal },
  { id: 'pools', label: '模型源池与能力', caption: '启停、权重与模型路由', icon: Server },
  { id: 'plugins', label: '插件与业务规范', caption: '零侵入规范与任务索引', icon: Plug },
  { id: 'interconnect', label: '项目接入与远程互联', caption: '仓库挂载、配对与隧道', icon: Link2 },
  { id: 'diagnostics', label: '运行监控与诊断', caption: '耗时成本与治理运维', icon: Activity },
];

const SAVE_BAR_PANELS = new Set<SettingsPanelId>(['strategy', 'pools', 'interconnect']);

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === 'string');
}

function SettingsNav({
  active,
  onChange,
}: {
  active: SettingsPanelId;
  onChange: (panel: SettingsPanelId) => void;
}) {
  return (
    <nav
      data-testid="f2-settings-nav"
      aria-label="设置中心二级导航"
      className="sticky top-[68px] flex flex-row gap-1 self-start overflow-x-auto rounded-xl border border-border-subtle bg-surface p-1.5 shadow-[var(--synodx-shadow)] lg:flex-col"
    >
      <div className="hidden px-2.5 pb-1 pt-1 text-[10px] font-semibold uppercase tracking-wider text-muted lg:block">
        配置与治理域
      </div>
      {NAV_ITEMS.map((item) => {
        const Icon = item.icon;
        const selected = active === item.id;
        return (
          <button
            key={item.id}
            type="button"
            data-testid={`f2-nav-${item.id}`}
            aria-current={selected ? 'page' : undefined}
            onClick={() => onChange(item.id)}
            className={cn(
              'relative flex shrink-0 items-center gap-2.5 whitespace-nowrap rounded-lg border px-2.5 py-2 text-left transition-colors',
              selected
                ? 'border-accent/40 bg-surface-muted font-medium text-foreground'
                : 'border-transparent text-muted hover:bg-surface-muted hover:text-foreground',
            )}
          >
            {selected && (
              <span
                aria-hidden="true"
                className="absolute bottom-1.5 left-0 top-1.5 w-0.5 rounded-full bg-accent"
              />
            )}
            <Icon className={cn('h-4 w-4 shrink-0', selected ? 'text-accent' : 'text-muted')} />
            <span className="flex min-w-0 flex-col">
              <span className="text-xs leading-4">{item.label}</span>
              <span className="hidden truncate text-[10px] font-normal leading-3.5 text-muted lg:block">
                {item.caption}
              </span>
            </span>
          </button>
        );
      })}
    </nav>
  );
}

function ViewerReadOnlyBanner() {
  return (
    <div
      data-testid="f2-viewer-readonly-banner"
      className="flex items-start gap-2 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning"
    >
      <Eye className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <span>
        当前为只读 viewer 视图：全部写入控件已禁用，敏感字段由服务端脱敏展示；未知字段保持「未知」，不推断或补零。
      </span>
    </div>
  );
}

interface SettingsPanelContentProps {
  panel: SettingsPanelId;
  config: UseSettingsConfigResult;
  redacted: boolean;
  activeProjectId?: string;
  refreshToken?: number;
  onProjectsChanged?: () => void;
  allowedImportRoots: string[];
  allowedRemoteHosts: string[];
  onUpdateGlobalRoots: (roots: string[]) => void;
  onUpdateGlobalHosts: (hosts: string[]) => void;
}

function SettingsPanelContent(props: SettingsPanelContentProps) {
  const { panel, config, redacted, activeProjectId, refreshToken } = props;
  if (panel === 'strategy') return <StrategyPanel config={config} readOnly={redacted} />;
  if (panel === 'pools') return <PoolsPanel config={config} readOnly={redacted} />;
  if (panel === 'plugins') {
    return <PluginsPanel projectId={activeProjectId} redacted={redacted} refreshToken={refreshToken} />;
  }
  if (panel === 'interconnect') {
    return (
      <InterconnectPanel
        projectId={activeProjectId}
        redacted={redacted}
        refreshToken={refreshToken}
        onProjectsChanged={props.onProjectsChanged}
        allowedImportRoots={props.allowedImportRoots}
        allowedRemoteHosts={props.allowedRemoteHosts}
        onUpdateGlobalRoots={props.onUpdateGlobalRoots}
        onUpdateGlobalHosts={props.onUpdateGlobalHosts}
      />
    );
  }
  return <DiagnosticsPanel projectId={activeProjectId} redacted={redacted} refreshToken={refreshToken} />;
}

interface SettingsWorkspaceProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  refreshToken?: number;
  onRefresh?: () => void;
  onProjectsChanged?: () => void;
}

function SettingsWorkspace({
  snapshot,
  activeProjectId,
  refreshToken,
  onRefresh,
  onProjectsChanged,
}: SettingsWorkspaceProps) {
  const [activePanel, setActivePanel] = React.useState<SettingsPanelId>('strategy');
  const config = useSettingsConfig(activeProjectId, refreshToken);
  const redacted = snapshot?.redacted === true || config.redacted === true;
  const allowedImportRoots = stringList(asRecord(config.effective).allowed_import_roots);
  const allowedRemoteHosts = stringList(asRecord(config.effective).allowed_remote_hosts);
  const handleReload = React.useCallback(() => {
    config.reload();
    onRefresh?.();
  }, [config.reload, onRefresh]);
  const updateRoots = React.useCallback(
    (roots: string[]) => config.updateField('allowed_import_roots', roots, 'global'),
    [config.updateField],
  );
  const updateHosts = React.useCallback(
    (hosts: string[]) => config.updateField('allowed_remote_hosts', hosts, 'global'),
    [config.updateField],
  );
  return (
    <div className="flex flex-col gap-3">
      {redacted && <ViewerReadOnlyBanner />}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-[224px_minmax(0,1fr)]">
        <SettingsNav active={activePanel} onChange={setActivePanel} />
        <div className="flex min-w-0 flex-col gap-4">
          {SAVE_BAR_PANELS.has(activePanel) && (
            <SettingsSaveBar
              pendingProjectCount={config.pendingProjectCount}
              pendingGlobalCount={config.pendingGlobalCount}
              targetScope={config.targetScope}
              previewResult={config.previewResult}
              casConflict={config.casConflict}
              saveStatus={config.saveStatus}
              isPreviewing={config.isPreviewing}
              isApplying={config.isApplying}
              readOnly={redacted}
              onTargetScopeChange={config.setTargetScope}
              onPreview={config.runPreview}
              onApply={config.runApply}
              onDiscard={config.discardPatches}
              onReload={handleReload}
            />
          )}
          {config.error && (
            <div
              data-testid="f2-settings-error"
              className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger"
            >
              配置摘要加载失败：{config.error}
            </div>
          )}
          {!config.summary && config.loading ? (
            <div className="flex items-center gap-2 rounded-lg border border-border-subtle bg-surface-muted px-4 py-8 text-xs text-muted">
              <Loader2 className="h-4 w-4 animate-spin" />正在加载配置摘要…
            </div>
          ) : (
            <SettingsPanelContent
              panel={activePanel}
              config={config}
              redacted={redacted}
              activeProjectId={activeProjectId}
              refreshToken={refreshToken}
              onProjectsChanged={onProjectsChanged}
              allowedImportRoots={allowedImportRoots}
              allowedRemoteHosts={allowedRemoteHosts}
              onUpdateGlobalRoots={updateRoots}
              onUpdateGlobalHosts={updateHosts}
            />
          )}
        </div>
      </div>
    </div>
  );
}

export function SettingsView({
  snapshot,
  activeProjectId,
  isLoading,
  error,
  refreshToken,
  onRefresh,
  onProjectsChanged,
}: SettingsViewProps) {
  return (
    <ViewShell
      title="设置与互联"
      description="五面板统一设置中心：调度与审监策略、模型源池与能力、插件与业务规范、项目接入与远程互联、运行监控与诊断"
      activeProjectId={activeProjectId}
      snapshot={snapshot}
      isLoading={isLoading}
      error={error}
    >
      <SettingsWorkspace
        key={activeProjectId ?? '__default__'}
        snapshot={snapshot}
        activeProjectId={activeProjectId}
        refreshToken={refreshToken}
        onRefresh={onRefresh}
        onProjectsChanged={onProjectsChanged}
      />
    </ViewShell>
  );
}
