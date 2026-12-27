import * as React from 'react';
import { ArrowRight, ExternalLink, FolderKanban, Moon, RefreshCw, Search, Sun } from 'lucide-react';
import type { RegisteredProject } from '../../lib/api';
import { buildLegacyUrl } from '../../lib/routes';
import type { Theme } from '../../lib/theme';
import { cn } from '../../lib/utils';
import { NAV_ITEMS, type ViewId } from '../../lib/views';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';

export interface CommandPaletteProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projects: RegisteredProject[];
  activeProjectId?: string;
  theme: Theme;
  onSelectView: (id: ViewId) => void;
  onSelectProject: (projectId: string) => void;
  onToggleTheme: () => void;
  onRefreshSnapshot: () => void;
}

interface CommandItem {
  id: string;
  label: string;
  group: string;
  icon: React.ReactNode;
  run: () => void;
}

interface BuildCommandItemsArgs {
  projects: RegisteredProject[];
  activeProjectId?: string;
  theme: Theme;
  onOpenChange: (open: boolean) => void;
  onSelectView: (id: ViewId) => void;
  onSelectProject: (projectId: string) => void;
  onToggleTheme: () => void;
  onRefreshSnapshot: () => void;
}

function buildCommandItems({
  projects,
  activeProjectId,
  theme,
  onOpenChange,
  onSelectView,
  onSelectProject,
  onToggleTheme,
  onRefreshSnapshot,
}: BuildCommandItemsArgs): CommandItem[] {
  const close = () => onOpenChange(false);
  const items: CommandItem[] = NAV_ITEMS.map((item) => ({
    id: `view-${item.id}`,
    label: `切换到${item.label}`,
    group: '视图',
    icon: <item.icon className="h-4 w-4" />,
    run: () => { onSelectView(item.id); close(); },
  }));
  for (const project of projects) {
    items.push({
      id: `project-${project.project_id}`,
      label: `切换项目：${project.display_name || project.label || project.project_id}`,
      group: '项目',
      icon: <FolderKanban className="h-4 w-4" />,
      run: () => { onSelectProject(project.project_id); close(); },
    });
  }
  items.push(
    {
      id: 'toggle-theme',
      label: theme === 'dark' ? '切换为明亮主题' : '切换为暗黑主题',
      group: '操作',
      icon: theme === 'dark' ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />,
      run: () => { onToggleTheme(); close(); },
    },
    {
      id: 'refresh-snapshot',
      label: '刷新快照',
      group: '操作',
      icon: <RefreshCw className="h-4 w-4" />,
      run: () => { onRefreshSnapshot(); close(); },
    },
    {
      id: 'open-legacy',
      label: '打开旧版界面（保留当前项目）',
      group: '操作',
      icon: <ExternalLink className="h-4 w-4" />,
      run: () => { window.location.assign(buildLegacyUrl(activeProjectId)); close(); },
    },
  );
  return items;
}

function CommandRow({
  item,
  active,
  onSelect,
}: { item: CommandItem; active: boolean; onSelect: () => void }) {
  return (
    <li>
      <button
        type="button"
        data-testid={`f0-command-${item.id}`}
        onMouseEnter={onSelect}
        onClick={item.run}
        className={cn(
          'flex h-9 w-full items-center gap-2.5 whitespace-nowrap rounded-md px-2.5 text-left text-xs',
          active ? 'bg-surface-muted text-foreground' : 'text-muted',
        )}
      >
        <span className="shrink-0">{item.icon}</span>
        <span className="min-w-0 flex-1 truncate">{item.label}</span>
        <span className="shrink-0 text-[10px] text-muted">{item.group}</span>
        {active && <ArrowRight className="h-3 w-3 shrink-0" />}
      </button>
    </li>
  );
}

export function CommandPalette({
  open,
  onOpenChange,
  projects,
  activeProjectId,
  theme,
  onSelectView,
  onSelectProject,
  onToggleTheme,
  onRefreshSnapshot,
}: CommandPaletteProps) {
  const [query, setQuery] = React.useState('');
  const [selected, setSelected] = React.useState(0);

  React.useEffect(() => {
    if (open) {
      setQuery('');
      setSelected(0);
    }
  }, [open]);

  const commands = React.useMemo<CommandItem[]>(
    () => buildCommandItems({
      projects,
      activeProjectId,
      theme,
      onOpenChange,
      onSelectView,
      onSelectProject,
      onToggleTheme,
      onRefreshSnapshot,
    }),
    [activeProjectId, onOpenChange, onRefreshSnapshot, onSelectProject, onSelectView, onToggleTheme, projects, theme],
  );

  const filtered = React.useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return commands;
    return commands.filter((item) => `${item.label} ${item.group}`.toLowerCase().includes(needle));
  }, [commands, query]);

  const activeIndex = Math.min(selected, Math.max(0, filtered.length - 1));

  const handleKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setSelected((index) => (filtered.length ? (index + 1) % filtered.length : 0));
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setSelected((index) => (filtered.length ? (index - 1 + filtered.length) % filtered.length : 0));
    } else if (event.key === 'Enter' && filtered[activeIndex]) {
      event.preventDefault();
      filtered[activeIndex].run();
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent data-testid="f0-command-palette" className="p-0" showClose={false}>
        <DialogTitle className="sr-only">命令面板</DialogTitle>
        <DialogDescription className="sr-only">搜索并执行视图、项目与主题命令</DialogDescription>
        <div className="flex items-center gap-2 border-b border-border-subtle px-3">
          <Search className="h-4 w-4 shrink-0 text-muted" />
          <input
            data-testid="f0-command-palette-input"
            autoFocus
            value={query}
            onChange={(event) => { setQuery(event.target.value); setSelected(0); }}
            onKeyDown={handleKeyDown}
            placeholder="搜索命令、视图或项目…"
            className="h-11 w-full bg-transparent text-sm outline-none placeholder:text-muted"
          />
          <kbd className="shrink-0 rounded border border-border-subtle px-1.5 py-0.5 text-[10px] text-muted">Esc</kbd>
        </div>
        <ul className="max-h-[320px] overflow-y-auto p-1.5">
          {filtered.length === 0 ? (
            <li className="px-3 py-6 text-center text-xs text-muted">无匹配命令</li>
          ) : (
            filtered.map((item, index) => (
              <CommandRow
                key={item.id}
                item={item}
                active={index === activeIndex}
                onSelect={() => setSelected(index)}
              />
            ))
          )}
        </ul>
      </DialogContent>
    </Dialog>
  );
}
