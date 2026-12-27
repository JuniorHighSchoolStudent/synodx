import { Bell, ChevronDown, Command, Menu, Moon, Search, Sun } from 'lucide-react';
import type { DashboardSnapshot, RegisteredProject } from '../../lib/api';
import { collectSafetyAlerts, type DisplayAlert } from '../../lib/alerts';
import { buildLegacyUrl } from '../../lib/routes';
import type { SseStatus } from '../../lib/sse';
import type { Theme } from '../../lib/theme';
import { cn, displayValue, UNKNOWN } from '../../lib/utils';
import { costBalanceModeLabel } from '../../lib/workbenchMetrics';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { Tooltip, TooltipContent, TooltipTrigger } from '../ui/tooltip';

export interface TopbarProps {
  projects: RegisteredProject[];
  activeProjectId?: string;
  sseStatus: SseStatus;
  snapshot?: DashboardSnapshot;
  theme: Theme;
  onProjectChange: (projectId: string) => void;
  onToggleTheme: () => void;
  onOpenCommandPalette: () => void;
  onOpenMobileNav: () => void;
  onOpenSettings: () => void;
}

function sseLabel(status: SseStatus): string {
  if (status === 'connected') return '实时同步';
  if (status === 'connecting') return '连接中';
  return '已断开（数据可能陈旧）';
}

function sseDotClass(status: SseStatus): string {
  if (status === 'connected') return 'bg-success';
  if (status === 'connecting') return 'bg-warning';
  return 'bg-danger';
}

function schedulerMode(snapshot?: DashboardSnapshot): { label: string; raw: string } {
  const effective = snapshot?.config_view?.effective;
  if (!effective) return { label: UNKNOWN, raw: '' };
  const raw = displayValue(effective.cost_balance_mode ?? effective.mode, '');
  if (!raw || raw === UNKNOWN) return { label: UNKNOWN, raw: '' };
  return { label: costBalanceModeLabel(raw), raw };
}

function projectOptions(projects: RegisteredProject[], active?: string): RegisteredProject[] {
  const list = [...projects];
  if (active && !list.some((item) => item.project_id === active)) {
    list.unshift({ project_id: active });
  }
  return list;
}

function AlertRow({ alert }: { alert: DisplayAlert }) {
  const dot = alert.severity === 'high' ? 'bg-danger' : alert.severity === 'medium' ? 'bg-warning' : 'bg-muted';
  return (
    <li className="flex gap-2 border-b border-border-subtle px-3 py-2.5 last:border-b-0">
      <span className={cn('mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full', dot)} />
      <div className="min-w-0">
        <p className="text-xs font-medium leading-5 break-words">{alert.title}</p>
        {alert.detail && <p className="mt-0.5 text-[11px] leading-4 text-muted break-words">{alert.detail}</p>}
      </div>
    </li>
  );
}

interface ProjectSwitcherProps {
  projects: RegisteredProject[];
  activeProjectId?: string;
  onProjectChange: (projectId: string) => void;
}

function ProjectSwitcher({ projects, activeProjectId, onProjectChange }: ProjectSwitcherProps) {
  const options = projectOptions(projects, activeProjectId);
  return (
    <div className="relative flex shrink-0 items-center">
      <select
        id="f0-project-switcher"
        data-testid="f0-project-switcher"
        aria-label="切换项目"
        value={activeProjectId ?? ''}
        onChange={(event) => onProjectChange(event.target.value)}
        className="h-8 max-w-[220px] min-w-[110px] shrink-0 appearance-none whitespace-nowrap truncate rounded-md border border-border-subtle bg-surface-muted pl-2 pr-7 text-xs font-medium text-foreground outline-none hover:border-border-strong"
      >
        {options.length === 0 ? (
          <option value="">{UNKNOWN}</option>
        ) : (
          options.map((item) => (
            <option key={item.project_id} value={item.project_id}>
              {item.display_name || item.label || item.project_id}
            </option>
          ))
        )}
      </select>
      <ChevronDown className="pointer-events-none absolute right-2 h-3 w-3 shrink-0 text-muted" />
    </div>
  );
}

function SafetyAlertsPopover({ alerts }: { alerts: DisplayAlert[] }) {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          data-testid="f0-safety-popover-trigger"
          variant={alerts.length > 0 ? 'secondary' : 'ghost'}
          size="icon"
          className="relative"
          aria-label={`安全提醒（${alerts.length}）`}
        >
          <Bell className="h-4 w-4" />
          {alerts.length > 0 && (
            <span className="absolute -right-0.5 -top-0.5 inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-danger px-1 text-[9px] font-semibold text-white">
              {alerts.length > 99 ? '99+' : alerts.length}
            </span>
          )}
        </Button>
      </PopoverTrigger>
      <PopoverContent data-testid="f0-safety-popover-content" className="p-0">
        <div className="flex items-center justify-between border-b border-border-subtle px-3 py-2.5">
          <span className="text-xs font-semibold">安全提醒</span>
          <Badge variant={alerts.length > 0 ? 'danger' : 'outline'}>{alerts.length} 项</Badge>
        </div>
        {alerts.length === 0 ? (
          <p className="px-3 py-4 text-center text-xs text-muted">当前无安全告警</p>
        ) : (
          <ul className="max-h-[60vh] overflow-y-auto">
            {alerts.map((alert) => (
              <AlertRow key={alert.id} alert={alert} />
            ))}
          </ul>
        )}
      </PopoverContent>
    </Popover>
  );
}

export function Topbar({
  projects,
  activeProjectId,
  sseStatus,
  snapshot,
  theme,
  onProjectChange,
  onToggleTheme,
  onOpenCommandPalette,
  onOpenMobileNav,
  onOpenSettings,
}: TopbarProps) {
  const alerts = collectSafetyAlerts(snapshot, sseStatus);
  const mode = schedulerMode(snapshot);

  return (
    <header className="fixed inset-x-0 top-0 z-30 flex h-[52px] items-center justify-between gap-2 border-b border-border-subtle bg-surface px-3">
      <div className="flex min-w-0 items-center gap-2">
        <Button
          data-testid="f0-mobile-nav-trigger"
          aria-label="打开导航"
          variant="ghost"
          size="icon"
          className="md:hidden"
          onClick={onOpenMobileNav}
        >
          <Menu className="h-4 w-4" />
        </Button>
        <div className="flex shrink-0 items-center gap-1.5 whitespace-nowrap">
          <span className="inline-flex h-6 w-6 items-center justify-center rounded-md bg-accent text-[11px] font-bold text-accent-foreground">
            AC
          </span>
          <span className="hidden text-xs font-semibold tracking-tight sm:inline">SynodX</span>
        </div>
        <span className="hidden h-4 w-px shrink-0 bg-border-subtle sm:inline-block" />
        <ProjectSwitcher projects={projects} activeProjectId={activeProjectId} onProjectChange={onProjectChange} />
      </div>

      <div className="flex shrink-0 items-center gap-1.5">
        <Badge
          data-testid="f0-sse-status"
          variant="outline"
          className="h-7 max-w-[200px] truncate px-2 text-[11px]"
        >
          <span className={cn('h-1.5 w-1.5 shrink-0 rounded-full', sseDotClass(sseStatus))} />
          <span className="truncate">{sseLabel(sseStatus)}</span>
        </Badge>
        <Button
          data-testid="f0-scheduler-pill"
          variant="secondary"
          className="hidden h-7 max-w-[200px] px-2 text-[11px] lg:inline-flex"
          onClick={onOpenSettings}
          title={mode.raw
            ? `调度模式：${mode.label}（${mode.raw}），点击前往设置与互联`
            : '调度模式，点击前往设置与互联'}
        >
          <span className="truncate">{mode.label}</span>
        </Button>
        <SafetyAlertsPopover alerts={alerts} />
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              data-testid="f0-cmdk-trigger"
              variant="outline"
              className="h-7 gap-1 px-2 text-[11px]"
              onClick={onOpenCommandPalette}
            >
              <Search className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">搜索</span>
              <kbd className="hidden items-center gap-0.5 rounded border border-border-subtle bg-surface-muted px-1 text-[10px] text-muted md:inline-flex">
                <Command className="h-2.5 w-2.5" />K
              </kbd>
            </Button>
          </TooltipTrigger>
          <TooltipContent>打开命令面板（Ctrl/⌘ + K）</TooltipContent>
        </Tooltip>
        <Button
          data-testid="f0-theme-toggle"
          variant="ghost"
          size="icon"
          aria-label="切换主题"
          aria-pressed={theme === 'dark'}
          onClick={onToggleTheme}
        >
          {theme === 'dark' ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
        </Button>
        <a
          data-testid="f0-legacy-link"
          href={buildLegacyUrl(activeProjectId)}
          className="inline-flex h-7 shrink-0 items-center whitespace-nowrap rounded-md border border-border-subtle bg-background px-2 text-[11px] font-medium text-muted hover:bg-surface-muted hover:text-foreground"
        >
          旧版界面
        </a>
      </div>
    </header>
  );
}
