import * as React from 'react';
import { DownloadCloud, FolderSearch, Globe2, Loader2 } from 'lucide-react';
import { ApiError } from '../../lib/api';
import {
  importRemoteProject,
  inspectProjectPath,
  onboardProjectPath,
  type ProjectInspection,
  type RemoteImportPayload,
} from '../../lib/interconnectApi';
import { describeApiError } from '../../lib/settingsApi';
import { UNKNOWN, asRecord } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import { PairingCard, TunnelCard } from './PairingTunnelCards';

export interface InterconnectPanelProps {
  projectId?: string;
  redacted?: boolean;
  refreshToken?: number;
  onProjectsChanged?: () => void;
  allowedImportRoots: string[];
  allowedRemoteHosts: string[];
  onUpdateGlobalRoots: (roots: string[]) => void;
  onUpdateGlobalHosts: (hosts: string[]) => void;
}

function inspectionFromConflict(error: unknown): ProjectInspection | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const raw = asRecord(asRecord(error.body).inspection);
  return Object.keys(raw).length > 0 ? (raw as ProjectInspection) : null;
}

function InspectionPreview({ inspection }: { inspection: ProjectInspection }) {
  const ecosystems = Array.isArray(inspection.detected_ecosystems) ? inspection.detected_ecosystems : [];
  const protectedPaths = Array.isArray(inspection.protected_paths) ? inspection.protected_paths : [];
  const conflictReasons = Array.isArray(inspection.ownership_conflict_reasons)
    ? inspection.ownership_conflict_reasons
    : [];
  const eligible = inspection.zero_intrusion_eligible === true;
  return (
    <div
      data-testid="f2-inspect-preview"
      className="flex flex-col gap-2.5 rounded-lg border border-border-subtle bg-surface-muted/40 p-3 text-[11px]"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <Badge variant={eligible ? 'success' : 'warning'}>
          {eligible ? '可零侵入（observe）' : '需本地 .synodx 边界'}
        </Badge>
        <Badge variant={inspection.is_git_repo ? 'outline' : 'default'}>
          {inspection.is_git_repo ? 'Git 仓库' : '非 Git 目录'}
        </Badge>
        {inspection.already_onboarded && <Badge variant="accent">已接入</Badge>}
        {inspection.ownership_conflict && <Badge variant="danger">所有权冲突</Badge>}
      </div>
      {inspection.ownership_conflict && (
        <div
          role="alert"
          data-testid="f2-inspect-conflict"
          className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger"
        >
          所有权冲突：{conflictReasons.length > 0 ? conflictReasons.join('、') : 'runtime_dir_ownership_conflict'}
        </div>
      )}
      <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
        <div className="flex flex-col gap-0.5">
          <span className="text-muted">项目 ID</span>
          <span className="font-mono">{inspection.project_id ?? UNKNOWN}</span>
        </div>
        <div className="flex flex-col gap-0.5">
          <span className="text-muted">Git 分支</span>
          <span className="font-mono">
            {inspection.git_branch ?? (inspection.is_git_repo ? UNKNOWN : '非 Git 目录')}
          </span>
        </div>
        <div className="flex flex-col gap-0.5 md:col-span-2">
          <span className="text-muted">目标目录</span>
          <span className="break-all font-mono">{inspection.target_root ?? UNKNOWN}</span>
        </div>
      </div>
      <div className="flex flex-col gap-1">
        <span className="text-muted">检测到的生态</span>
        <div className="flex flex-wrap gap-1">
          {ecosystems.length === 0 ? (
            <span className="text-muted">未检测到受支持生态</span>
          ) : (
            ecosystems.map((item) => <Badge key={item} variant="outline">{item}</Badge>)
          )}
        </div>
      </div>
      <div className="flex flex-col gap-1">
        <span className="text-muted">受保护路径</span>
        <div className="flex flex-wrap gap-1">
          {protectedPaths.length === 0 ? (
            <span className="text-muted">无受保护路径</span>
          ) : (
            protectedPaths.map((item) => (
              <code key={item} className="rounded bg-surface px-1.5 py-0.5 font-mono text-[10px]">{item}</code>
            ))
          )}
        </div>
      </div>
    </div>
  );
}

function useOnboardFlow(
  projectId: string | undefined,
  readOnly: boolean,
  onProjectsChanged?: () => void,
) {
  const [path, setPath] = React.useState('');
  const [inspecting, setInspecting] = React.useState(false);
  const [onboarding, setOnboarding] = React.useState(false);
  const [inspection, setInspection] = React.useState<ProjectInspection | null>(null);
  const [conflict, setConflict] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);

  React.useEffect(() => {
    setInspection(null);
    setConflict(null);
    setError(null);
    setNotice(null);
  }, [projectId]);

  const handleInspect = async () => {
    const target = path.trim();
    if (readOnly || inspecting || !target) return;
    setInspecting(true);
    setInspection(null);
    setConflict(null);
    setError(null);
    setNotice(null);
    try {
      const res = await inspectProjectPath(target);
      const snapshot = res.inspection ?? res;
      setInspection(snapshot);
      if (snapshot.ownership_conflict) {
        const reasons = snapshot.ownership_conflict_reasons ?? [];
        setConflict(`所有权冲突：${reasons.join('、') || 'runtime_dir_ownership_conflict'}`);
      }
    } catch (inspectError: unknown) {
      const conflictInspection = inspectionFromConflict(inspectError);
      if (conflictInspection) {
        const reasons = conflictInspection.ownership_conflict_reasons ?? [];
        setInspection({ ...conflictInspection, ownership_conflict: true });
        setConflict(`所有权冲突（409）：${reasons.join('、') || 'runtime_dir_ownership_conflict'}`);
      } else {
        setError(`目录检测失败：${describeApiError(inspectError)}`);
      }
    } finally {
      setInspecting(false);
    }
  };

  const handleOnboard = async () => {
    const target = path.trim();
    if (readOnly || onboarding || !target) return;
    setOnboarding(true);
    setError(null);
    setNotice(null);
    try {
      const res = await onboardProjectPath(target);
      const pid = res.onboard?.project_id ?? UNKNOWN;
      setNotice(`已以 observe 模式挂载项目：${String(pid)}（状态：${res.onboard?.onboarding_status ?? '未知'}）`);
      onProjectsChanged?.();
    } catch (onboardError: unknown) {
      setError(`观察模式挂载失败：${describeApiError(onboardError)}`);
    } finally {
      setOnboarding(false);
    }
  };

  return {
    path, setPath, inspecting, onboarding, inspection, conflict, error, notice,
    handleInspect, handleOnboard,
  };
}

function OnboardCard({
  projectId,
  readOnly,
  onProjectsChanged,
}: {
  projectId?: string;
  readOnly: boolean;
  onProjectsChanged?: () => void;
}) {
  const flow = useOnboardFlow(projectId, readOnly, onProjectsChanged);
  const busy = flow.inspecting || flow.onboarding;
  return (
    <Card data-testid="f2-project-onboard-card">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <FolderSearch className="h-4 w-4 text-accent" />本地非侵入式项目接入
        </CardTitle>
        <CardDescription>
          第一步只读检测目录生态、保护路径与零侵入资格；第二步严格以 observe（观察）模式挂载，不修改目标仓库。
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <input
            type="text"
            data-testid="f2-inspect-path"
            value={flow.path}
            disabled={readOnly || busy}
            placeholder="目标项目目录的绝对路径"
            onChange={(event) => flow.setPath(event.target.value)}
            className="h-8 min-w-[240px] flex-1 rounded-md border border-border-subtle bg-surface px-2.5 font-mono text-xs disabled:cursor-not-allowed disabled:opacity-60"
          />
          <Button
            size="sm"
            variant="outline"
            data-testid="f2-inspect-btn"
            disabled={readOnly || busy || !flow.path.trim()}
            onClick={() => { void flow.handleInspect(); }}
          >
            {flow.inspecting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
            {flow.inspecting ? '检测中…' : '检测目录'}
          </Button>
          <Button
            size="sm"
            variant="default"
            data-testid="f2-onboard-btn"
            disabled={readOnly || busy || !flow.path.trim()}
            onClick={() => { void flow.handleOnboard(); }}
          >
            {flow.onboarding ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
            {flow.onboarding ? '挂载中…' : '以观察模式挂载 (observe)'}
          </Button>
        </div>
        {readOnly && <p className="text-[11px] text-warning">只读视图不可检测或挂载项目。</p>}
        {flow.error && <p className="text-[11px] text-danger">{flow.error}</p>}
        {flow.conflict && <p className="text-[11px] text-danger">{flow.conflict}</p>}
        {flow.notice && <p data-testid="f2-onboard-notice" className="text-[11px] text-success">{flow.notice}</p>}
        {flow.inspection && <InspectionPreview inspection={flow.inspection} />}
      </CardContent>
    </Card>
  );
}

function WhitelistEditor({
  label,
  items,
  disabled,
  testId,
  placeholder,
  onChange,
}: {
  label: string;
  items: string[];
  disabled: boolean;
  testId: string;
  placeholder: string;
  onChange: (items: string[]) => void;
}) {
  const [draft, setDraft] = React.useState('');
  const add = () => {
    const value = draft.trim();
    if (!value || disabled) return;
    if (!items.includes(value)) onChange([...items, value]);
    setDraft('');
  };
  return (
    <div className="flex flex-col gap-1.5" data-testid={testId}>
      <span className="text-[11px] text-muted">{label}</span>
      <div className="flex flex-wrap gap-1">
        {items.length === 0 ? (
          <span className="text-[10px] text-muted">当前为空（白名单为空时将拒绝相关接入/导入）</span>
        ) : (
          items.map((item) => (
            <span
              key={item}
              className="inline-flex items-center gap-1 rounded-full border border-border-subtle bg-surface px-2 py-0.5 font-mono text-[10px]"
            >
              {item}
              <button
                type="button"
                aria-label={`移除 ${item}`}
                disabled={disabled}
                onClick={() => onChange(items.filter((existing) => existing !== item))}
                className="text-muted hover:text-danger disabled:opacity-50"
              >
                ×
              </button>
            </span>
          ))
        )}
      </div>
      <div className="flex items-center gap-1.5">
        <input
          type="text"
          data-testid={`${testId}-input`}
          value={draft}
          disabled={disabled}
          placeholder={placeholder}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              add();
            }
          }}
          className="h-7 min-w-0 flex-1 rounded-md border border-border-subtle bg-surface px-2 text-[11px] disabled:cursor-not-allowed disabled:opacity-60"
        />
        <Button
          size="sm"
          variant="outline"
          data-testid={`${testId}-add`}
          disabled={disabled || !draft.trim()}
          onClick={add}
        >
          添加
        </Button>
      </div>
    </div>
  );
}

function GlobalWhitelistEditor({
  readOnly,
  allowedImportRoots,
  allowedRemoteHosts,
  onUpdateGlobalRoots,
  onUpdateGlobalHosts,
}: {
  readOnly: boolean;
  allowedImportRoots: string[];
  allowedRemoteHosts: string[];
  onUpdateGlobalRoots: (roots: string[]) => void;
  onUpdateGlobalHosts: (hosts: string[]) => void;
}) {
  return (
    <details
      data-testid="f2-global-whitelist"
      className="rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-2 text-[11px]"
    >
      <summary className="cursor-pointer select-none text-muted">
        全局导入白名单（allowed_import_roots / allowed_remote_hosts · 全局层 owner 配置）
      </summary>
      <div className="mt-2.5 flex flex-col gap-3">
        {readOnly && (
          <p className="text-warning">只读视图不可编辑全局白名单；以下为当前生效配置。</p>
        )}
        <WhitelistEditor
          label="允许导入的本地根目录（allowed_import_roots）"
          items={allowedImportRoots}
          disabled={readOnly}
          testId="f2-whitelist-roots"
          placeholder="输入绝对目录路径后添加"
          onChange={onUpdateGlobalRoots}
        />
        <WhitelistEditor
          label="允许导入的远程主机（allowed_remote_hosts）"
          items={allowedRemoteHosts}
          disabled={readOnly}
          testId="f2-whitelist-hosts"
          placeholder="输入远程主机名（如 git.example.com）后添加"
          onChange={onUpdateGlobalHosts}
        />
        <p className="text-[10px] text-muted">
          白名单修改写入全局层草稿，请在顶部保存条中预览并应用保存。
        </p>
      </div>
    </details>
  );
}

function useRemoteImport(readOnly: boolean, onProjectsChanged?: () => void) {
  const [repoUrl, setRepoUrl] = React.useState('');
  const [destParent, setDestParent] = React.useState('');
  const [destName, setDestName] = React.useState('');
  const [importing, setImporting] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);

  const handleImport = async () => {
    const url = repoUrl.trim();
    const parent = destParent.trim();
    if (readOnly || importing) return;
    if (!url || !parent) {
      setError('请填写仓库地址与目标父目录');
      return;
    }
    setImporting(true);
    setError(null);
    setNotice(null);
    try {
      const payload: RemoteImportPayload = { repo_url: url, dest_parent: parent };
      if (destName.trim()) payload.dest_name = destName.trim();
      const res = await importRemoteProject(payload);
      const imported = res.import ?? {};
      const pid = res.project_id ?? imported.project_id ?? UNKNOWN;
      setNotice(`远程仓库导入成功：${String(pid)}`);
      onProjectsChanged?.();
    } catch (importError: unknown) {
      setError(`远程导入失败：${describeApiError(importError)}`);
    } finally {
      setImporting(false);
    }
  };

  return {
    repoUrl, setRepoUrl, destParent, setDestParent, destName, setDestName,
    importing, error, notice, handleImport,
  };
}

function RemoteImportFields({
  readOnly,
  importing,
  repoUrl,
  destParent,
  destName,
  onRepoUrlChange,
  onDestParentChange,
  onDestNameChange,
}: {
  readOnly: boolean;
  importing: boolean;
  repoUrl: string;
  destParent: string;
  destName: string;
  onRepoUrlChange: (value: string) => void;
  onDestParentChange: (value: string) => void;
  onDestNameChange: (value: string) => void;
}) {
  const disabled = readOnly || importing;
  const inputClass = 'h-8 w-full rounded-md border border-border-subtle bg-surface px-2.5 font-mono text-xs disabled:cursor-not-allowed disabled:opacity-60';
  return (
    <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2">
      <label className="flex flex-col gap-1 text-[11px]">
        <span className="text-muted">仓库地址（repo_url）</span>
        <input
          type="text"
          data-testid="f2-remote-repo-url"
          value={repoUrl}
          disabled={disabled}
          placeholder="https://git.example.com/org/repo.git"
          onChange={(event) => onRepoUrlChange(event.target.value)}
          className={inputClass}
        />
      </label>
      <label className="flex flex-col gap-1 text-[11px]">
        <span className="text-muted">目标父目录（dest_parent）</span>
        <input
          type="text"
          data-testid="f2-remote-dest-parent"
          value={destParent}
          disabled={disabled}
          placeholder="目标父目录绝对路径"
          onChange={(event) => onDestParentChange(event.target.value)}
          className={inputClass}
        />
      </label>
      <label className="flex flex-col gap-1 text-[11px] md:col-span-2">
        <span className="text-muted">目标目录名（dest_name，可选）</span>
        <input
          type="text"
          data-testid="f2-remote-dest-name"
          value={destName}
          disabled={disabled}
          placeholder="留空则从仓库地址推导"
          onChange={(event) => onDestNameChange(event.target.value)}
          className={inputClass}
        />
      </label>
    </div>
  );
}

function RemoteImportCard(props: {
  readOnly: boolean;
  onProjectsChanged?: () => void;
  allowedImportRoots: string[];
  allowedRemoteHosts: string[];
  onUpdateGlobalRoots: (roots: string[]) => void;
  onUpdateGlobalHosts: (hosts: string[]) => void;
}) {
  const flow = useRemoteImport(props.readOnly, props.onProjectsChanged);
  return (
    <Card data-testid="f2-remote-import-card">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <DownloadCloud className="h-4 w-4 text-accent" />远程 Git 仓库导入
        </CardTitle>
        <CardDescription>
          受控克隆远程仓库并自动以 observe 模式登记到项目注册表，需满足全局来源根目录与远程主机双白名单。
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <RemoteImportFields
          readOnly={props.readOnly}
          importing={flow.importing}
          repoUrl={flow.repoUrl}
          destParent={flow.destParent}
          destName={flow.destName}
          onRepoUrlChange={flow.setRepoUrl}
          onDestParentChange={flow.setDestParent}
          onDestNameChange={flow.setDestName}
        />
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="default"
            data-testid="f2-remote-import-btn"
            disabled={props.readOnly || flow.importing}
            onClick={() => { void flow.handleImport(); }}
          >
            {flow.importing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
            {flow.importing ? '导入中…' : '导入远程仓库'}
          </Button>
          {props.readOnly && <span className="text-[11px] text-warning">只读视图不可导入远程仓库。</span>}
        </div>
        {flow.error && <p className="text-[11px] text-danger">{flow.error}</p>}
        {flow.notice && <p data-testid="f2-import-notice" className="text-[11px] text-success">{flow.notice}</p>}
        <GlobalWhitelistEditor
          readOnly={props.readOnly}
          allowedImportRoots={props.allowedImportRoots}
          allowedRemoteHosts={props.allowedRemoteHosts}
          onUpdateGlobalRoots={props.onUpdateGlobalRoots}
          onUpdateGlobalHosts={props.onUpdateGlobalHosts}
        />
      </CardContent>
    </Card>
  );
}

export function InterconnectPanel({
  projectId,
  redacted,
  refreshToken,
  onProjectsChanged,
  allowedImportRoots,
  allowedRemoteHosts,
  onUpdateGlobalRoots,
  onUpdateGlobalHosts,
}: InterconnectPanelProps) {
  const readOnly = redacted === true;
  return (
    <div className="flex flex-col gap-3" data-testid="f2-interconnect-panel">
      <OnboardCard
        projectId={projectId}
        readOnly={readOnly}
        onProjectsChanged={onProjectsChanged}
      />
      <RemoteImportCard
        readOnly={readOnly}
        onProjectsChanged={onProjectsChanged}
        allowedImportRoots={allowedImportRoots}
        allowedRemoteHosts={allowedRemoteHosts}
        onUpdateGlobalRoots={onUpdateGlobalRoots}
        onUpdateGlobalHosts={onUpdateGlobalHosts}
      />
      <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
        <PairingCard redacted={readOnly} refreshToken={refreshToken} />
        <TunnelCard redacted={readOnly} refreshToken={refreshToken} />
      </div>
      <div className="flex items-center gap-1.5 text-[10px] text-muted">
        <Globe2 className="h-3 w-3" />
        远程互联能力仅对显式授权的 owner/operator 生效；所有写入均经服务端权威校验与审计留痕。
      </div>
    </div>
  );
}
