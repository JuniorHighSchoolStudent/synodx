import type { ReactNode } from 'react';
import { AlertTriangle, Eye, Loader2 } from 'lucide-react';
import type { DashboardSnapshot } from '../lib/api';
import { cn } from '../lib/utils';
import { Badge } from '../components/ui/badge';

export interface ViewShellProps {
  title: string;
  description: string;
  activeProjectId?: string;
  snapshot?: DashboardSnapshot;
  isLoading: boolean;
  error?: string | null;
  wide?: boolean;
  headerActions?: ReactNode;
  children: ReactNode;
}

export function ViewShell({
  title,
  description,
  snapshot,
  isLoading,
  error,
  wide = false,
  headerActions,
  children,
}: ViewShellProps) {
  return (
    <div
      className={cn(
        'mx-auto flex w-full flex-col gap-4 p-4 md:p-6',
        wide ? 'max-w-[1680px]' : 'max-w-[1320px]',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-lg font-semibold tracking-tight text-foreground">{title}</h2>
            {snapshot?.redacted === true && (
              <Badge variant="warning">
                <Eye className="h-3 w-3" />只读脱敏
              </Badge>
            )}
          </div>
          <p className="mt-0.5 text-xs text-muted">{description}</p>
        </div>
        {headerActions && <div className="flex flex-wrap items-center gap-2">{headerActions}</div>}
      </div>

      {error && (
        <div className="flex items-start gap-2 rounded-xl border border-danger/30 bg-danger/10 px-3.5 py-2.5 text-xs text-danger">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span className="break-words">快照加载失败：{error}</span>
        </div>
      )}

      {snapshot?.redacted === true && (
        <div className="rounded-xl border border-warning/30 bg-warning/10 px-3.5 py-2.5 text-xs text-muted">
          当前为只读 viewer 视图，敏感字段已由服务端脱敏；无法获取的值统一显示为「未知」，不推断或补零。
        </div>
      )}

      {isLoading && !snapshot ? (
        <div className="flex items-center gap-2 rounded-xl border border-border-subtle bg-surface px-4 py-8 text-xs text-muted shadow-[var(--synodx-shadow)]">
          <Loader2 className="h-4 w-4 animate-spin text-accent" />正在加载实时快照…
        </div>
      ) : (
        children
      )}
    </div>
  );
}
