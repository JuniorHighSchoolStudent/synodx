import type { ReactNode } from 'react';
import { AlertTriangle, ArrowUpRight, Eye, Loader2 } from 'lucide-react';
import type { DashboardSnapshot } from '../lib/api';
import { buildLegacyUrl } from '../lib/routes';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';

export interface ViewShellProps {
  title: string;
  description: string;
  legacyHash: string;
  activeProjectId?: string;
  snapshot?: DashboardSnapshot;
  isLoading: boolean;
  error?: string | null;
  children: ReactNode;
}

export function ViewShell({
  title,
  description,
  legacyHash,
  activeProjectId,
  snapshot,
  isLoading,
  error,
  children,
}: ViewShellProps) {
  return (
    <div className="mx-auto flex w-full max-w-[1200px] flex-col gap-5 p-5 md:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-base font-semibold tracking-tight">{title}</h2>
            {snapshot?.redacted === true && (
              <Badge variant="warning">
                <Eye className="h-3 w-3" />只读脱敏
              </Badge>
            )}
          </div>
          <p className="mt-1 text-xs text-muted">{description}</p>
        </div>
        <Button
          variant="ghost"
          size="sm"
          onClick={() => window.location.assign(buildLegacyUrl(activeProjectId, legacyHash))}
        >
          旧版详情 <ArrowUpRight className="h-3.5 w-3.5" />
        </Button>
      </div>

      {error && (
        <div className="flex items-start gap-2 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2.5 text-xs text-danger">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span className="break-words">快照加载失败：{error}</span>
        </div>
      )}

      {snapshot?.redacted === true && (
        <div className="rounded-lg border border-warning/30 bg-warning/10 px-3 py-2.5 text-xs text-muted">
          当前为只读 viewer 视图，敏感字段已由服务端脱敏；无法获取的值统一显示为「未知」，不推断或补零。
        </div>
      )}

      {isLoading && !snapshot ? (
        <div className="flex items-center gap-2 rounded-lg border border-border-subtle bg-surface-muted px-4 py-8 text-xs text-muted">
          <Loader2 className="h-4 w-4 animate-spin" />正在加载实时快照…
        </div>
      ) : (
        children
      )}
    </div>
  );
}
