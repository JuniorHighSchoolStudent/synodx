import * as React from 'react';
import { Copy, FileCode2 } from 'lucide-react';
import {
  type PluginRow,
  type PluginsViewResponse,
  type TrellisDiagnostic,
  type TrellisSpecRecord,
  type TrellisTaskRecord,
} from '../../lib/interconnectApi';
import { UNKNOWN } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';

export interface PluginCatalogEntry {
  title: string;
  description: string;
  tags: string[];
}

const PLUGIN_CATALOG: Record<string, PluginCatalogEntry> = {
  'project_spec.trellis': {
    title: 'Trellis 工程规范与任务索引',
    description: '只读索引项目 .trellis/spec 规范与任务上下文，不侵入目标仓库',
    tags: ['只读', '零侵入'],
  },
  'builtin.doc_governance': {
    title: '文档治理与代码绑定门禁',
    description: '校验文档链接、体积上限与代码契约绑定一致性（可选软门禁）',
    tags: ['治理门禁', '可选'],
  },
  'domain_roles.pack': {
    title: '业务领域角色包',
    description: '按项目加载零品牌硬编码的领域角色定位、正交评审透镜与反越界清单（支持全局复用 + 项目覆写）',
    tags: ['领域角色', '可插拔'],
  },
  'builtin.long_horizon_lookback': {
    title: '长程回头看五轴质量审计',
    description: '在里程碑与长程终局执行跨面契约、实盘对账、三原则防腐蚀与自举实证核验',
    tags: ['质量治理', '只读'],
  },
};

export function resolvePluginCatalog(pluginId: string): PluginCatalogEntry {
  const known = PLUGIN_CATALOG[pluginId];
  if (known) return known;
  return { title: pluginId, description: '已声明插件', tags: ['已声明插件'] };
}

export function formatPluginBytes(bytes: number | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return UNKNOWN;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function shortSha(sha: string | undefined): string {
  if (typeof sha !== 'string' || !sha) return '—';
  return sha.slice(0, 8);
}

function CopyHashButton({ sha }: { sha?: string }) {
  const [copied, setCopied] = React.useState(false);
  if (typeof sha !== 'string' || !sha) {
    return <span className="text-[11px] text-muted">—</span>;
  }
  const handleCopy = async () => {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(sha);
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1500);
      }
    } catch {
      setCopied(false);
    }
  };
  return (
    <span className="inline-flex items-center gap-1.5">
      <code className="rounded bg-surface-muted px-1.5 py-0.5 font-mono text-[11px]" title={sha}>
        {shortSha(sha)}
      </code>
      <Button
        size="sm"
        variant="ghost"
        className="h-6 px-1.5"
        data-testid="f2-plugin-sha-copy"
        title="复制完整 SHA-256"
        onClick={() => { void handleCopy(); }}
      >
        <Copy className="h-3 w-3" />
        {copied ? '已复制' : '复制'}
      </Button>
    </span>
  );
}

function SpecsTable({ specs }: { specs: TrellisSpecRecord[] }) {
  if (specs.length === 0) {
    return <p className="text-[11px] text-muted">未发现 .trellis/spec 规范文件。</p>;
  }
  return (
    <div className="overflow-x-auto rounded-md border border-border-subtle">
      <table className="w-full text-left text-[11px]" data-testid="f2-plugin-specs-table">
        <thead>
          <tr className="bg-surface-muted text-[10px] text-muted">
            <th className="px-2 py-1.5 font-medium">规范路径</th>
            <th className="px-2 py-1.5 font-medium">体积</th>
            <th className="px-2 py-1.5 font-medium">SHA-256（8 位缩略）</th>
          </tr>
        </thead>
        <tbody>
          {specs.map((spec) => (
            <tr key={spec.path ?? ''} className="border-t border-border-subtle align-middle">
              <td className="max-w-[280px] break-all px-2 py-1.5 font-mono">{spec.path ?? UNKNOWN}</td>
              <td className="whitespace-nowrap px-2 py-1.5 text-muted">{formatPluginBytes(spec.size_bytes)}</td>
              <td className="px-2 py-1.5"><CopyHashButton sha={spec.sha256} /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function TasksTable({ tasks }: { tasks: TrellisTaskRecord[] }) {
  if (tasks.length === 0) {
    return <p className="text-[11px] text-muted">未发现 .trellis/tasks 任务目录。</p>;
  }
  return (
    <div className="overflow-x-auto rounded-md border border-border-subtle">
      <table className="w-full text-left text-[11px]" data-testid="f2-plugin-tasks-table">
        <thead>
          <tr className="bg-surface-muted text-[10px] text-muted">
            <th className="px-2 py-1.5 font-medium">任务目录</th>
            <th className="px-2 py-1.5 font-medium">PRD</th>
            <th className="px-2 py-1.5 font-medium">Implement JSONL</th>
          </tr>
        </thead>
        <tbody>
          {tasks.map((task) => (
            <tr key={task.task_name ?? ''} className="border-t border-border-subtle">
              <td className="break-all px-2 py-1.5 font-mono">{task.task_name ?? UNKNOWN}</td>
              <td className="px-2 py-1.5">
                <Badge variant={task.has_prd ? 'success' : 'outline'}>{task.has_prd ? 'PRD' : '无'}</Badge>
              </td>
              <td className="px-2 py-1.5">
                <Badge variant={task.has_implement_jsonl ? 'success' : 'outline'}>
                  {task.has_implement_jsonl ? 'JSONL' : '无'}
                </Badge>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function DiagnosticsTable({ diagnostics }: { diagnostics: TrellisDiagnostic[] }) {
  if (diagnostics.length === 0) {
    return <p className="text-[11px] text-muted">无索引诊断警告。</p>;
  }
  return (
    <div className="overflow-x-auto rounded-md border border-border-subtle">
      <table className="w-full text-left text-[11px]" data-testid="f2-plugin-diagnostics-table">
        <thead>
          <tr className="bg-surface-muted text-[10px] text-muted">
            <th className="px-2 py-1.5 font-medium">诊断代码</th>
            <th className="px-2 py-1.5 font-medium">路径</th>
            <th className="px-2 py-1.5 font-medium">行号</th>
          </tr>
        </thead>
        <tbody>
          {diagnostics.map((item, index) => (
            <tr key={`${item.code ?? 'diag'}-${item.path ?? index}-${index}`} className="border-t border-border-subtle">
              <td className="px-2 py-1.5 font-mono text-warning">{item.code ?? UNKNOWN}</td>
              <td className="max-w-[280px] break-all px-2 py-1.5 font-mono text-muted">{item.path ?? '—'}</td>
              <td className="px-2 py-1.5 text-muted">{typeof item.line === 'number' ? item.line : '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function SheetSection({
  title,
  meta,
  children,
}: {
  title: string;
  meta?: string;
  children: React.ReactNode;
}) {
  return (
    <section className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <h4 className="text-xs font-semibold">{title}</h4>
        {meta && <span className="text-[10px] text-muted">{meta}</span>}
      </div>
      {children}
    </section>
  );
}

function stateLabel(state: string | undefined): string {
  if (state === 'enabled') return '已启用';
  if (state === 'draining') return '停用中';
  return '已停用';
}

function stateVariant(state: string | undefined): 'success' | 'warning' | 'outline' {
  if (state === 'enabled') return 'success';
  if (state === 'draining') return 'warning';
  return 'outline';
}

function SheetBody({
  plugin,
  view,
}: {
  plugin: PluginRow;
  view: PluginsViewResponse | null;
}) {
  const catalog = resolvePluginCatalog(plugin.plugin_id);
  const index = view?.trellis_index;
  const isTrellis = plugin.plugin_id === 'project_spec.trellis';
  const hasIndex = Boolean(index && (isTrellis || (index.specs?.length ?? 0) > 0 || (index.tasks?.length ?? 0) > 0));
  return (
    <div className="flex max-h-[84vh] flex-col gap-4 overflow-y-auto p-4" data-testid="f2-plugin-sheet">
      <div className="flex flex-col gap-1.5 pr-8">
        <div className="flex flex-wrap items-center gap-2">
          <FileCode2 className="h-4 w-4 text-accent" />
          <DialogTitle className="text-sm font-semibold">{catalog.title}</DialogTitle>
          <Badge variant={stateVariant(plugin.state)}>{stateLabel(plugin.state)}</Badge>
        </div>
        <DialogDescription className="text-xs leading-5 text-muted">{catalog.description}</DialogDescription>
        <div className="flex flex-wrap items-center gap-1.5">
          <code className="font-mono text-[10px] text-muted">{plugin.plugin_id}</code>
          {catalog.tags.map((tag) => <Badge key={tag} variant="outline">{tag}</Badge>)}
          <Badge variant="outline">规范 {plugin.spec_count ?? 0} 份 · 任务 {plugin.task_count ?? 0} 项</Badge>
        </div>
      </div>
      {!hasIndex ? (
        <div className="rounded-md border border-border-subtle bg-surface-muted/40 px-3 py-2 text-xs text-muted">
          {view?.redacted
            ? '当前为只读脱敏视图，服务端未返回规范与索引明细。'
            : isTrellis
              ? '尚未返回 .trellis 索引；请确认插件已启用并刷新。'
              : '该插件未声明规范索引明细。'}
        </div>
      ) : (
        <>
          <SheetSection title="规范索引" meta={`${index?.specs?.length ?? 0} 份`}>
            <SpecsTable specs={index?.specs ?? []} />
          </SheetSection>
          <SheetSection title="任务索引" meta={`${index?.tasks?.length ?? 0} 项`}>
            <TasksTable tasks={index?.tasks ?? []} />
          </SheetSection>
          <SheetSection
            title="索引诊断"
            meta={`${index?.diagnostics?.length ?? 0} 条警告${index?.truncated ? ' · 已截断' : ''}${index?.skipped_unsafe ? ` · 跳过不安全路径 ${index.skipped_unsafe}` : ''}`}
          >
            <DiagnosticsTable diagnostics={index?.diagnostics ?? []} />
          </SheetSection>
        </>
      )}
    </div>
  );
}

export interface PluginDetailSheetProps {
  plugin: PluginRow | null;
  view: PluginsViewResponse | null;
  onOpenChange: (open: boolean) => void;
}

export function PluginDetailSheet({ plugin, view, onOpenChange }: PluginDetailSheetProps) {
  return (
    <Dialog open={plugin !== null} onOpenChange={onOpenChange}>
      <DialogContent
        placement="left"
        className="left-auto right-0 w-[min(94vw,720px)] rounded-l-xl rounded-r-none border-l border-border-subtle bg-surface"
      >
        {plugin ? (
          <SheetBody plugin={plugin} view={view} />
        ) : (
          <div className="p-4 text-xs text-muted">未选择插件</div>
        )}
      </DialogContent>
    </Dialog>
  );
}
