import { GitBranch, LayoutDashboard, ListChecks, SlidersHorizontal, type LucideIcon } from 'lucide-react';

export type ViewId = 'workbench' | 'flow' | 'tasks' | 'settings';

export interface NavItem {
  id: ViewId;
  label: string;
  shortLabel: string;
  icon: LucideIcon;
  legacyHash: string;
}

export const NAV_ITEMS: NavItem[] = [
  { id: 'workbench', label: '工作台', shortLabel: '工作台', icon: LayoutDashboard, legacyHash: 'view-simple' },
  { id: 'flow', label: '流程与评审', shortLabel: '流程', icon: GitBranch, legacyHash: 'view-swimlane' },
  { id: 'tasks', label: '任务与会话', shortLabel: '任务', icon: ListChecks, legacyHash: 'view-mobile' },
  { id: 'settings', label: '设置与互联', shortLabel: '设置', icon: SlidersHorizontal, legacyHash: 'view-config' },
];

export function viewLabel(id: ViewId): string {
  return NAV_ITEMS.find((item) => item.id === id)?.label ?? '工作台';
}
