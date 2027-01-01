import * as React from 'react';
import { Eye, Loader2, Scale, ShieldCheck, Sparkles } from 'lucide-react';
import { ApiError } from '../../lib/api';
import {
  applyPreset,
  describeApiError,
  previewPreset,
  type PresetApplyResponse,
  type PresetFieldDiff,
  type PresetPreviewResponse,
  type QuorumFeasibility,
} from '../../lib/settingsApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../ui/dialog';
import { AuditSeatsSubsection, RoutingCostSubsection, TierMatrixSubsection } from './StrategySubsections';
import type { UseSettingsConfigResult } from './useSettingsConfig';
import type { PresetsResponse, SquadPresetItem } from '../../lib/settingsApi';

export interface StrategyPanelProps {
  config: UseSettingsConfigResult;
  readOnly: boolean;
}

export interface PresetFlowState {
  presetId: string;
  preview: PresetPreviewResponse | null;
  previewing: boolean;
  applying: boolean;
  error: string | null;
  notice: string | null;
  confirmGovernance: boolean;
  acknowledgeInfeasible: boolean;
  requireGovernance: boolean;
  requireInfeasible: boolean;
  governanceFields: string[];
  quorumFeasibility: QuorumFeasibility | null;
}

export interface PresetFlowHandle {
  state: PresetFlowState;
  selectPreset: (presetId: string) => Promise<void>;
  close: () => void;
  setConfirmGovernance: (value: boolean) => void;
  setAcknowledgeInfeasible: (value: boolean) => void;
  apply: () => Promise<void>;
}

function initialPresetFlow(): PresetFlowState {
  return {
    presetId: '',
    preview: null,
    previewing: false,
    applying: false,
    error: null,
    notice: null,
    confirmGovernance: false,
    acknowledgeInfeasible: false,
    requireGovernance: false,
    requireInfeasible: false,
    governanceFields: [],
    quorumFeasibility: null,
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function formatPresetValue(value: unknown): string {
  if (value === undefined) return '未设置';
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function feasibilityLabel(status: string | undefined): string {
  if (status === 'feasible') return '可行';
  if (status === 'infeasible') return '不可行';
  return '未知';
}

const PRESET_LABELS: Record<string, string> = {
  observe_audit: '观察审计预设',
  balanced: '均衡协作预设',
  balanced_delivery: '均衡协作预设',
  strict_governance: '严格治理预设',
  custom: '自定义组合',
};

const PRESET_FIELD_LABELS: Record<string, string> = {
  mode: '运行模式',
  cost_balance_mode: '成本均衡模式',
  quorum_min_reviewers: '内容评审最低人数',
  quorum_min_supervisors: '独立监督最低人数',
  audit_role_min_tiers: '审监角色最低档',
  'audit_role_min_tiers.REVIEW': '内容评审最低档',
  'audit_role_min_tiers.SUP': '独立监督最低档',
  require_plan_review: '强制方案计划评审',
  s1_review_mode: 'S1 正式评审策略',
  plan_cross_review_mode: '方案跨审模式',
  audit_quorum_shortage_strategy: '审监短缺策略',
  session_rotation_policy: '会话轮换策略',
  'session_rotation_policy.enabled': '自动会话轮换',
  advisory_seats_enabled: '启用同源顾问席',
  advisory_seat_count: '顾问席人数',
  advisory_paid_cost_cap_ratio: '顾问付费成本上限比例',
};

function presetLabel(presetId: string): string {
  const key = presetId.trim();
  if (!key) return PRESET_LABELS.custom;
  return PRESET_LABELS[key] ?? PRESET_LABELS[key.toLowerCase()] ?? key;
}

function presetDisplayLabel(presetId: string, fallback?: string): string {
  const key = presetId.trim();
  if (!key) return PRESET_LABELS.custom;
  const mapped = PRESET_LABELS[key] ?? PRESET_LABELS[key.toLowerCase()];
  return mapped ?? fallback ?? key;
}

function presetFieldLabel(field?: string): string {
  const key = typeof field === 'string' ? field.trim() : '';
  if (!key) return '未命名字段';
  return PRESET_FIELD_LABELS[key] ?? key;
}

function presetApplyErrorState(error: unknown, prev: PresetFlowState): Partial<PresetFlowState> {
  if (error instanceof ApiError && error.status === 409) {
    const body = error.body ?? {};
    if (error.code === 'governance_change_confirmation_required') {
      const rawFields = body.governance_downgrade_fields;
      const fields = Array.isArray(rawFields)
        ? rawFields.filter((item): item is string => typeof item === 'string')
        : prev.governanceFields;
      return {
        requireGovernance: true,
        governanceFields: fields,
        error: '该预设涉及治理变更或降级，请勾选确认后重试。',
      };
    }
    if (error.code === 'infeasible_quorum_confirmation_required') {
      const feasibility = isRecord(body.quorum_feasibility)
        ? (body.quorum_feasibility as QuorumFeasibility)
        : prev.quorumFeasibility;
      return {
        requireInfeasible: true,
        quorumFeasibility: feasibility,
        error: '当前审监配额不可行，请勾选确认后重试。',
      };
    }
  }
  return { error: `应用失败：${describeApiError(error)}` };
}

function usePresetFlow(
  projectId: string | undefined,
  readOnly: boolean,
  onApplied: () => void | Promise<void>,
): PresetFlowHandle {
  const [state, setState] = React.useState<PresetFlowState>(initialPresetFlow);
  const seqRef = React.useRef(0);
  const selectPreset = React.useCallback(async (presetId: string) => {
    if (readOnly || !presetId) return;
    const seq = ++seqRef.current;
    setState({ ...initialPresetFlow(), presetId, previewing: true });
    try {
      const preview = await previewPreset(presetId, projectId);
      if (seq !== seqRef.current) return;
      const feasibility = preview.quorum_feasibility ?? null;
      setState({
        ...initialPresetFlow(),
        presetId,
        preview,
        requireGovernance: preview.requires_governance_confirmation === true,
        requireInfeasible: feasibility?.status !== 'feasible',
        governanceFields: preview.governance_downgrade_fields ?? [],
        quorumFeasibility: feasibility,
      });
    } catch (error) {
      if (seq !== seqRef.current) return;
      setState({ ...initialPresetFlow(), presetId, error: `预览失败：${describeApiError(error)}` });
    }
  }, [projectId, readOnly]);
  const close = React.useCallback(() => {
    seqRef.current += 1;
    setState(initialPresetFlow());
  }, []);
  const setConfirmGovernance = React.useCallback((value: boolean) => {
    setState((prev) => ({ ...prev, confirmGovernance: value }));
  }, []);
  const setAcknowledgeInfeasible = React.useCallback((value: boolean) => {
    setState((prev) => ({ ...prev, acknowledgeInfeasible: value }));
  }, []);
  const apply = React.useCallback(async () => {
    const { preview, presetId, previewing, applying, requireGovernance, requireInfeasible } = state;
    if (!preview || !presetId || previewing || applying || readOnly) return;
    if (requireGovernance && !state.confirmGovernance) return;
    if (requireInfeasible && !state.acknowledgeInfeasible) return;
    setState((prev) => ({ ...prev, applying: true, error: null }));
    try {
      const result: PresetApplyResponse = await applyPreset({
        preset_id: presetId,
        expected_sha256: preview.expected_sha256 ?? null,
        expected_effective_digest: preview.expected_effective_digest ?? '',
        confirm_governance_change: state.confirmGovernance,
        acknowledge_infeasible_quorum: state.acknowledgeInfeasible,
        project_id: projectId,
      });
      const appliedId = result.preset_id || presetId;
      seqRef.current += 1;
      setState({
        ...initialPresetFlow(),
        notice: `已应用预设：${presetDisplayLabel(appliedId)}（${appliedId}）`,
      });
      await onApplied();
    } catch (error) {
      setState((prev) => ({ ...prev, ...presetApplyErrorState(error, state), applying: false }));
    }
  }, [onApplied, projectId, readOnly, state]);
  return { state, selectPreset, close, setConfirmGovernance, setAcknowledgeInfeasible, apply };
}

function PresetIcon({ presetId, active }: { presetId: string; active: boolean }) {
  const tone = active
    ? 'border-accent/30 bg-accent/12 text-accent'
    : 'border-border-subtle bg-surface-muted text-muted';
  const Icon = presetId === 'observe_audit'
    ? Eye
    : presetId === 'strict_governance'
      ? ShieldCheck
      : presetId.startsWith('balanced')
        ? Scale
        : Sparkles;
  return (
    <span className={`inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border ${tone}`}>
      <Icon className="h-3.5 w-3.5" />
    </span>
  );
}

function PresetCard({
  preset,
  active,
  readOnly,
  onSelect,
}: {
  preset: SquadPresetItem;
  active: boolean;
  readOnly: boolean;
  onSelect: (presetId: string) => void;
}) {
  const presetId = preset.preset_id ?? '';
  const label = presetDisplayLabel(presetId, preset.label);
  return (
    <button
      type="button"
      data-testid={`f2-preset-${presetId}`}
      data-preset-id={presetId}
      data-active={active ? 'true' : 'false'}
      disabled={readOnly}
      title={presetId || undefined}
      onClick={() => onSelect(presetId)}
      className={`group flex flex-col gap-2 rounded-xl border p-3.5 text-left transition-all disabled:cursor-not-allowed disabled:opacity-60 ${
        active
          ? 'border-accent/45 bg-accent/[0.06] shadow-xs ring-1 ring-accent/15'
          : 'border-border-subtle bg-surface hover:border-border-strong hover:bg-surface-muted/40'
      }`}
    >
      <span className="flex items-center justify-between gap-2">
        <span className="flex min-w-0 items-center gap-2">
          <PresetIcon presetId={presetId} active={active} />
          <span className="truncate text-xs font-semibold text-foreground">{label}</span>
        </span>
        {active && <Badge variant="accent" className="text-[10px]">当前生效</Badge>}
      </span>
      <span className="block text-[11px] leading-4.5 text-muted">{preset.summary || ''}</span>
    </button>
  );
}

function TeamPresetsBar({
  presets,
  presetsError,
  activePreset,
  readOnly,
  flow,
}: {
  presets: PresetsResponse | null;
  presetsError: string | null;
  activePreset: string;
  readOnly: boolean;
  flow: PresetFlowHandle;
}) {
  const items = presets?.presets ?? [];
  const [selecting, setSelecting] = React.useState(false);
  const activeCode = activePreset || 'custom';
  const activeLabel = presetDisplayLabel(activeCode);
  const handleSelect = (presetId: string) => {
    setSelecting(true);
    void flow.selectPreset(presetId).finally(() => setSelecting(false));
  };
  return (
    <Card data-testid="f2-presets-bar">
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-2">
        <div>
          <CardTitle>团队预设速配</CardTitle>
          <CardDescription>
            一键预览并应用预定义治理组合；当前预设：
            <span title={activeCode}>{activeLabel}</span>
            {presets?.read_only ? ' · 只读' : ''}
          </CardDescription>
        </div>
        <Badge variant={activeCode === 'custom' ? 'outline' : 'accent'} title={activeCode}>
          {activeCode === 'custom' ? presetLabel('custom') : `当前：${activeLabel}`}
        </Badge>
      </CardHeader>
      <CardContent className="space-y-2">
        {presetsError && <p className="text-[11px] text-warning">团队预设读取失败：{presetsError}</p>}
        {items.length === 0 ? (
          <p className="text-[11px] text-muted">{presets ? '未返回可用预设' : '预设加载中…'}</p>
        ) : (
          <div className="grid grid-cols-1 gap-2 md:grid-cols-3">
            {items.map((preset) => (
              <PresetCard
                key={preset.preset_id ?? ''}
                preset={preset}
                active={preset.preset_id === activePreset}
                readOnly={readOnly || selecting}
                onSelect={handleSelect}
              />
            ))}
          </div>
        )}
        {flow.state.notice && (
          <p data-testid="f2-preset-notice" className="text-[11px] text-success">{flow.state.notice}</p>
        )}
      </CardContent>
    </Card>
  );
}

function PresetDiffTable({ diffs }: { diffs: PresetFieldDiff[] }) {
  return (
    <section className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">字段变更（{diffs.length}）</h4>
      {diffs.length === 0 ? (
        <p className="text-[11px] text-muted">当前配置已与该预设一致，无字段变更。</p>
      ) : (
        <div className="overflow-x-auto rounded-md border border-border-subtle">
          <table className="w-full min-w-[480px] text-left text-[11px]">
            <thead>
              <tr className="bg-surface-muted text-[10px] text-muted">
                <th className="px-2 py-1.5 font-medium">字段</th>
                <th className="px-2 py-1.5 font-medium">当前值</th>
                <th className="px-2 py-1.5 font-medium">应用后</th>
              </tr>
            </thead>
            <tbody>
              {diffs.map((diff, index) => (
                <tr key={`${diff.field ?? 'field'}-${index}`} className="border-t border-border-subtle align-top">
                  <td className="px-2 py-1.5" title={diff.field}>
                    {presetFieldLabel(diff.field)}
                  </td>
                  <td className="max-w-[220px] break-all px-2 py-1.5 font-mono text-muted">
                    {formatPresetValue(diff.before)}
                  </td>
                  <td className="max-w-[220px] break-all px-2 py-1.5 font-mono">
                    {formatPresetValue(diff.after)}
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

function PresetFeasibilityBox({ feasibility }: { feasibility: QuorumFeasibility | null }) {
  const status = feasibility?.status;
  return (
    <section className="rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-2 text-[11px]">
      <div className="font-semibold">审监可行性</div>
      <div className="mt-0.5 text-muted">
        状态：{feasibilityLabel(status)}
        {feasibility?.reason ? ` · 原因：${feasibility.reason}` : ''}
      </div>
    </section>
  );
}

function PresetConfirmations({
  state,
  flow,
  requireGovernance,
  requireInfeasible,
}: {
  state: PresetFlowState;
  flow: PresetFlowHandle;
  requireGovernance: boolean;
  requireInfeasible: boolean;
}) {
  if (!requireGovernance && !requireInfeasible) return null;
  return (
    <div className="flex flex-col gap-2">
      {requireGovernance && (
        <label className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning/10 px-2.5 py-2 text-[11px] text-warning">
          <input
            type="checkbox"
            data-testid="f2-preset-confirm-governance"
            checked={state.confirmGovernance}
            disabled={state.applying}
            onChange={(event) => flow.setConfirmGovernance(event.target.checked)}
            className="mt-0.5 h-3.5 w-3.5 accent-accent"
          />
          <span title={state.governanceFields.join('、') || undefined}>
            我确认接受治理变更/降级并继续应用
            {state.governanceFields.length
              ? `（涉及：${state.governanceFields.map(presetFieldLabel).join('、')}）`
              : ''}
          </span>
        </label>
      )}
      {requireInfeasible && (
        <label className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning/10 px-2.5 py-2 text-[11px] text-warning">
          <input
            type="checkbox"
            data-testid="f2-preset-confirm-quorum"
            checked={state.acknowledgeInfeasible}
            disabled={state.applying}
            onChange={(event) => flow.setAcknowledgeInfeasible(event.target.checked)}
            className="mt-0.5 h-3.5 w-3.5 accent-accent"
          />
          <span>我已知悉当前审监配额不可行，仍确认应用该预设</span>
        </label>
      )}
    </div>
  );
}

function PresetConfirmDialog({ flow }: { flow: PresetFlowHandle }) {
  const state = flow.state;
  const open = state.presetId !== '';
  const diffs = state.preview?.field_diffs ?? [];
  const feasibility = state.preview?.quorum_feasibility ?? state.quorumFeasibility;
  const requireGovernance = state.requireGovernance || state.preview?.requires_governance_confirmation === true;
  const requireInfeasible = state.requireInfeasible || (feasibility?.status ?? 'unknown') !== 'feasible';
  const canApply = Boolean(state.preview)
    && !state.previewing
    && !state.applying
    && (!requireGovernance || state.confirmGovernance)
    && (!requireInfeasible || state.acknowledgeInfeasible);
  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) flow.close(); }}>
      <DialogContent className="w-[min(94vw,680px)]">
        <div className="flex max-h-[80vh] flex-col gap-3 overflow-y-auto p-4" data-testid="f2-preset-dialog">
          <DialogTitle className="text-sm font-semibold" title={state.presetId}>
            应用团队预设：{presetDisplayLabel(state.presetId)}
          </DialogTitle>
          <DialogDescription className="text-xs text-muted">
            确认字段差异与审监可行性后应用；治理降级或审监不可行时必须显式勾选确认。
          </DialogDescription>
          {state.previewing && (
            <div className="flex items-center gap-2 text-xs text-muted">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />正在计算预设预览…
            </div>
          )}
          {state.error && (
            <div className="rounded border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
              {state.error}
            </div>
          )}
          {state.preview && (
            <>
              <PresetDiffTable diffs={diffs} />
              <PresetFeasibilityBox feasibility={feasibility} />
              <PresetConfirmations
                state={state}
                flow={flow}
                requireGovernance={requireGovernance}
                requireInfeasible={requireInfeasible}
              />
            </>
          )}
          <div className="flex flex-wrap items-center justify-end gap-2">
            <Button
              size="sm"
              variant="ghost"
              data-testid="f2-preset-cancel"
              disabled={state.applying}
              onClick={flow.close}
            >
              取消
            </Button>
            <Button
              size="sm"
              variant="default"
              data-testid="f2-preset-apply"
              disabled={!canApply}
              onClick={() => { void flow.apply(); }}
            >
              {state.applying ? '应用中…' : '确认应用预设'}
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

export function StrategyPanel({ config, readOnly }: StrategyPanelProps) {
  const flow = usePresetFlow(config.projectId, readOnly, config.reload);
  const activePreset = config.presets?.active_preset ?? 'custom';
  return (
    <div className="flex flex-col gap-4" data-testid="f2-strategy-panel">
      <TeamPresetsBar
        presets={config.presets}
        presetsError={config.presetsError}
        activePreset={activePreset}
        readOnly={readOnly}
        flow={flow}
      />
      <PresetConfirmDialog flow={flow} />
      <AuditSeatsSubsection config={config} readOnly={readOnly} />
      <RoutingCostSubsection config={config} readOnly={readOnly} />
      <TierMatrixSubsection config={config} readOnly={readOnly} />
    </div>
  );
}
