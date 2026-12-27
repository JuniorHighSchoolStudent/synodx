import { PanelLeftClose, PanelLeftOpen } from 'lucide-react';
import { NAV_ITEMS, type ViewId } from '../../lib/views';
import { cn } from '../../lib/utils';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';
import { Tooltip, TooltipContent, TooltipTrigger } from '../ui/tooltip';

export interface SidebarProps {
  activeView: ViewId;
  onSelectView: (id: ViewId) => void;
  collapsed: boolean;
  onToggleCollapse: () => void;
  mobileOpen: boolean;
  onMobileOpenChange: (open: boolean) => void;
  pendingTasksCount?: number | null;
}

interface NavListProps {
  activeView: ViewId;
  onSelectView: (id: ViewId) => void;
  collapsed?: boolean;
  pendingTasksCount?: number | null;
}

function NavList({
  activeView,
  onSelectView,
  collapsed = false,
  pendingTasksCount,
}: NavListProps) {
  return (
    <nav aria-label="主导航" className="flex flex-col gap-1 px-2 py-3">
      {NAV_ITEMS.map((item) => {
        const Icon = item.icon;
        const active = item.id === activeView;
        const showPendingBadge = item.id === 'tasks'
          && typeof pendingTasksCount === 'number'
          && pendingTasksCount > 0;
        const button = (
          <button
            key={item.id}
            type="button"
            data-testid={`f0-nav-${item.id}`}
            data-nav-active={active ? 'true' : undefined}
            aria-current={active ? 'page' : undefined}
            title={item.label}
            onClick={() => onSelectView(item.id)}
            className={cn(
              'relative flex h-9 w-full shrink-0 items-center gap-2.5 whitespace-nowrap rounded-md px-2.5 text-xs transition-colors',
              active
                ? 'bg-accent/10 font-semibold text-foreground'
                : 'font-medium text-muted hover:bg-surface-muted hover:text-foreground',
              collapsed && 'justify-center px-0',
            )}
          >
            {active && (
              <span
                aria-hidden="true"
                className="absolute bottom-1.5 left-0 top-1.5 w-[3px] rounded-full bg-accent"
              />
            )}
            <Icon className="h-4 w-4 shrink-0" />
            {!collapsed && <span className="truncate">{item.label}</span>}
            {showPendingBadge && (
              <span
                data-testid="f3-sidebar-tasks-badge"
                className={cn(
                  'rounded-full bg-warning/15 font-semibold text-warning',
                  collapsed
                    ? 'absolute right-1 top-1 px-1 text-[9px] leading-3'
                    : 'ml-auto px-1.5 text-[10px] leading-4',
                )}
              >
                {pendingTasksCount}
              </span>
            )}
          </button>
        );
        return collapsed ? (
          <Tooltip key={item.id}>
            <TooltipTrigger asChild>{button}</TooltipTrigger>
            <TooltipContent side="right">{item.label}</TooltipContent>
          </Tooltip>
        ) : (
          button
        );
      })}
    </nav>
  );
}

export function Sidebar({
  activeView,
  onSelectView,
  collapsed,
  onToggleCollapse,
  mobileOpen,
  onMobileOpenChange,
  pendingTasksCount,
}: SidebarProps) {
  const handleSelect = (id: ViewId) => {
    onSelectView(id);
    onMobileOpenChange(false);
  };

  return (
    <>
      <aside
        data-testid="f0-sidebar-desktop"
        className={cn(
          'fixed bottom-0 left-0 top-[52px] z-20 hidden flex-col border-r border-border-subtle bg-surface transition-[width] md:flex',
          collapsed ? 'w-14' : 'w-56',
        )}
      >
        <div className="flex-1 overflow-y-auto">
          <NavList
            activeView={activeView}
            onSelectView={handleSelect}
            collapsed={collapsed}
            pendingTasksCount={pendingTasksCount}
          />
        </div>
        <div className={cn('border-t border-border-subtle p-2', collapsed && 'flex justify-center')}>
          <Button
            data-testid="f0-sidebar-collapse"
            variant="ghost"
            size={collapsed ? 'icon' : 'default'}
            aria-label={collapsed ? '展开导航' : '折叠导航'}
            aria-pressed={collapsed}
            onClick={onToggleCollapse}
            className={cn('w-full', collapsed && 'w-8')}
          >
            {collapsed ? <PanelLeftOpen className="h-4 w-4" /> : <PanelLeftClose className="h-4 w-4" />}
            {!collapsed && <span className="whitespace-nowrap">折叠导航</span>}
          </Button>
        </div>
      </aside>

      <Dialog open={mobileOpen} onOpenChange={onMobileOpenChange}>
        <DialogContent
          data-testid="f0-sidebar-mobile-drawer"
          placement="left"
          className="p-0"
          showClose={false}
        >
          <DialogTitle className="px-4 pt-4 text-sm font-semibold">导航</DialogTitle>
          <DialogDescription className="sr-only">切换工作台视图</DialogDescription>
          <NavList
            activeView={activeView}
            onSelectView={handleSelect}
            pendingTasksCount={pendingTasksCount}
          />
          <div className="border-t border-border-subtle px-3 py-2 text-[11px] text-muted">
            SynodX · 全局导航
          </div>
        </DialogContent>
      </Dialog>
    </>
  );
}
