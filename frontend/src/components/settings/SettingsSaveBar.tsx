import * as React from 'react';
import type { AllocationPreview, ConfigScope } from '../../lib/settingsApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';
import type { CasConflict, PreviewBundle, SaveStatus } from './useSettingsConfig';

export interface SettingsSaveBarProps {
  pendingProjectCount: number;
  pendingGlobalCount: number;
  targetScope: ConfigScope;
  previewResult: PreviewBundle | null;
  casConflict: CasConflict | null;
  saveStatus: SaveStatus | null;
  isPreviewing: boolean;
  isApplying: boolean;
  readOnly: boolean;
  onTargetScopeChange: (scope: ConfigScope) => void;
  onPreview: () => void | Promise<void>;
  onApply: () => void | Promise<void>;
  onDiscard: () => void;
  onReload: () => void;
}

function saveStatusClass(kind: SaveStatus['kind']): string {
  if (kind === 'success') return 'text-success';
  if (kind === 'error') return 'text-danger';
  return 'text-muted';
}

function formatFieldValue(value: unknown): string {
  if (value === undefined) return '未设置';
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function ChangedFieldsTable({ preview }: { preview: PreviewBundle }) {
  const rows = preview.scopes.flatMap((item) =>
    (item.result.changed_fields ?? []).map((row) => ({ scope: item.scope, ...row })),
  );
  return (
    <section data-testid="f2-preview-changed-fields" className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">变更字段（{rows.length}）</h4>
      {rows.length === 0 ? (
        <p className="text-[11px] text-muted">无字段变更</p>
      ) : (
        <div className="overflow-x-auto rounded-md border border-border-subtle">
          <table className="w-full min-w-[560px] text-left text-[11px]">
            <thead>
              <tr className="bg-surface-muted text-[10px] text-muted">
                <th className="px-2 py-1.5 font-medium">作用域</th>
                <th className="px-2 py-1.5 font-medium">字段</th>
                <th className="px-2 py-1.5 font-medium">旧值</th>
                <th className="px-2 py-1.5 font-medium">新值</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => (
                <tr key={`${row.scope}-${row.field}-${index}`} className="border-t border-border-subtle align-top">
                  <td className="px-2 py-1.5">{row.scope === 'project' ? '项目层' : '全局层'}</td>
                  <td className="px-2 py-1.5 font-mono">{row.field}</td>
                  <td className="max-w-[220px] break-all px-2 py-1.5 font-mono text-muted">
                    {formatFieldValue(row.old_value)}
                  </td>
                  <td className="max-w-[220px] break-all px-2 py-1.5 font-mono">
                    {formatFieldValue(row.new_value)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function GovernanceWarnings({ warnings }: { warnings: string[] }) {
  return (
    <section data-testid="f2-preview-governance-warnings" className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">治理告警（{warnings.length}）</h4>
      {warnings.length === 0 ? (
        <p className="text-[11px] text-muted">无治理告警</p>
      ) : (
        <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-warning">
          {warnings.map((warning) => (
            <li key={warning}>
              {warning === 'governance_policy_digest_will_change'
                ? '治理策略摘要将发生变化（governance_policy_digest_will_change）'
                : warning}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function ControlConflicts({ conflicts }: { conflicts: unknown[] }) {
  return (
    <section data-testid="f2-preview-control-conflicts" className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">控制冲突（{conflicts.length}）</h4>
      {conflicts.length === 0 ? (
        <p className="text-[11px] text-muted">无控制冲突</p>
      ) : (
        <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-warning">
          {conflicts.map((conflict, index) => (
            <li key={index} className="break-all font-mono text-[10px]">
              {formatFieldValue(conflict)}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function AllocationPreviewSummary({ allocation }: { allocation: AllocationPreview | null }) {
  const status = allocation?.ok === true
    ? '可分配'
    : allocation?.ok === false
      ? '不可分配（冻结）'
      : '未返回分配预览';
  return (
    <section data-testid="f2-preview-allocation" className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">分配预览：{status}</h4>
      {allocation ? (
        <div className="space-y-1 rounded-md border border-border-subtle bg-surface-muted/50 p-2 text-[11px]">
          {allocation.hold_reason && <div className="text-danger">原因：{allocation.hold_reason}</div>}
          {allocation.quota_status && <div className="text-muted">配额状态：{allocation.quota_status}</div>}
          {allocation.allocation && (
            <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-muted">
              {JSON.stringify(allocation.allocation, null, 2)}
            </pre>
          )}
          {!allocation.allocation && !allocation.hold_reason && <span className="text-muted">无可用分配结果</span>}
        </div>
      ) : (
        <p className="text-[11px] text-muted">无分配预览</p>
      )}
    </section>
  );
}

function PreviewDialog({
  open,
  onOpenChange,
  preview,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  preview: PreviewBundle | null;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="w-[min(94vw,720px)]">
        <div className="flex max-h-[78vh] flex-col gap-3 overflow-y-auto p-4" data-testid="f2-preview-dialog">
          <DialogTitle className="text-sm font-semibold">配置变更预览</DialogTitle>
          <DialogDescription className="text-xs text-muted">
            以下为服务端计算的生效字段差异、治理告警、控制冲突与分配预览；应用保存将使用当前摘要的 CAS 摘要值。
          </DialogDescription>
          {!preview ? (
            <p className="text-xs text-muted">暂无预览结果</p>
          ) : (
            <>
              <ChangedFieldsTable preview={preview} />
              <GovernanceWarnings warnings={preview.governance_warnings} />
              <ControlConflicts conflicts={preview.control_conflicts} />
              <AllocationPreviewSummary allocation={preview.allocation_preview} />
            </>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function CasConflictBanner({
  casConflict,
  isApplying,
  onReload,
}: {
  casConflict: CasConflict;
  isApplying: boolean;
  onReload: () => void;
}) {
  return (
    <div
      data-testid="f2-cas-conflict"
      role="alert"
      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger"
    >
      <span className="min-w-0 break-words">
        保存冲突（{casConflict.scope === 'project' ? '项目层' : '全局层'} · {casConflict.code}）：{casConflict.message}
        {casConflict.fields?.length ? `（${casConflict.fields.join('、')}）` : ''}
      </span>
      <Button size="sm" variant="outline" data-testid="f2-cas-reload" disabled={isApplying} onClick={onReload}>
        重新加载最新配置
      </Button>
    </div>
  );
}

function WriteScopeSwitcher({
  targetScope,
  disabled,
  onTargetScopeChange,
}: {
  targetScope: ConfigScope;
  disabled: boolean;
  onTargetScopeChange: (scope: ConfigScope) => void;
}) {
  const buttonClass = (active: boolean) => `rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
    active ? 'bg-surface text-foreground shadow-sm ring-1 ring-border-subtle' : 'text-muted hover:text-foreground'
  }`;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex flex-wrap items-center gap-2.5">
        <span className="text-[11px] font-medium text-muted">配置写入目标</span>
        <div
          data-testid="f2-write-scope-switcher"
          role="group"
          aria-label="共享字段写入目标层"
          className="inline-flex items-center gap-0.5 rounded-lg border border-border-subtle bg-surface-muted/80 p-0.5"
        >
          <button
            type="button"
            data-testid="f2-write-scope-project"
            aria-pressed={targetScope === 'project'}
            disabled={disabled}
            onClick={() => onTargetScopeChange('project')}
            className={buttonClass(targetScope === 'project')}
          >
            写入项目层
          </button>
          <button
            type="button"
            data-testid="f2-write-scope-global"
            aria-pressed={targetScope === 'global'}
            disabled={disabled}
            onClick={() => onTargetScopeChange('global')}
            className={buttonClass(targetScope === 'global')}
          >
            写入全局层
          </button>
        </div>
        {targetScope === 'global' ? (
          <span data-testid="f2-write-scope-global-hint" className="text-[11px] text-accent">
            共享字段写入全局默认层，未单设覆盖的项目将自动继承
          </span>
        ) : (
          <span className="text-[11px] text-muted">
            修改仅作用于当前项目覆盖层，不影响其他项目默认策略
          </span>
        )}
      </div>
      <span className="hidden text-[10px] text-muted sm:inline">CAS 乐观锁保护 · 变更需预览或应用后落盘</span>
    </div>
  );
}

function SaveBarControls(props: SettingsSaveBarProps & { dirty: boolean; busy: boolean }) {
  const {
    pendingProjectCount,
    pendingGlobalCount,
    saveStatus,
    isPreviewing,
    isApplying,
    readOnly,
    dirty,
    busy,
    onPreview,
    onApply,
    onDiscard,
  } = props;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle/80 pt-2">
      <div className="flex flex-wrap items-center gap-2 text-[11px]">
        <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
          <span className={`h-1.5 w-1.5 rounded-full ${dirty ? 'bg-warning' : 'bg-success'}`} />
          {dirty ? '待保存草稿' : '配置同步状态'}
        </span>
        <Badge variant={pendingProjectCount > 0 ? 'accent' : 'outline'}>项目层 {pendingProjectCount} 项</Badge>
        <Badge variant={pendingGlobalCount > 0 ? 'accent' : 'outline'}>全局层 {pendingGlobalCount} 项</Badge>
        {saveStatus && (
          <span data-testid="f2-save-status" className={saveStatusClass(saveStatus.kind)}>
            {saveStatus.message}
          </span>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <Button
          size="sm"
          variant="ghost"
          data-testid="f2-config-discard"
          disabled={readOnly || busy || !dirty}
          onClick={onDiscard}
        >
          放弃修改
        </Button>
        <Button
          size="sm"
          variant="outline"
          data-testid="f2-config-preview"
          disabled={readOnly || busy || !dirty}
          onClick={() => { void onPreview(); }}
        >
          {isPreviewing ? '预览中…' : '预览变更'}
        </Button>
        <Button
          size="sm"
          variant="default"
          data-testid="f2-config-apply"
          disabled={readOnly || busy || !dirty}
          onClick={() => { void onApply(); }}
        >
          {isApplying ? '保存中…' : '应用保存'}
        </Button>
      </div>
    </div>
  );
}

export function SettingsSaveBar(props: SettingsSaveBarProps) {
  const [previewOpen, setPreviewOpen] = React.useState(false);
  React.useEffect(() => {
    if (props.previewResult) setPreviewOpen(true);
  }, [props.previewResult]);
  const dirty = props.pendingProjectCount + props.pendingGlobalCount > 0;
  const active = dirty || Boolean(props.casConflict) || Boolean(props.saveStatus);
  const busy = props.isPreviewing || props.isApplying;
  return (
    <div
      data-testid={active ? 'f2-save-bar' : 'f2-write-scope-bar'}
      className={`sticky top-[64px] z-20 flex flex-col gap-2 rounded-xl border px-3.5 py-2.5 backdrop-blur-md transition-all ${
        dirty
          ? 'border-accent/45 bg-surface/95 shadow-[var(--synodx-shadow-md)] ring-1 ring-accent/15'
          : active
            ? 'border-border-strong bg-surface/95 shadow-[var(--synodx-shadow)]'
            : 'border-border-subtle/80 bg-surface-muted/45'
      }`}
    >
      <WriteScopeSwitcher
        targetScope={props.targetScope}
        disabled={props.readOnly || busy}
        onTargetScopeChange={props.onTargetScopeChange}
      />
      {active && <SaveBarControls {...props} dirty={dirty} busy={busy} />}
      {props.casConflict && (
        <CasConflictBanner casConflict={props.casConflict} isApplying={props.isApplying} onReload={props.onReload} />
      )}
      <PreviewDialog open={previewOpen} onOpenChange={setPreviewOpen} preview={props.previewResult} />
    </div>
  );
}
