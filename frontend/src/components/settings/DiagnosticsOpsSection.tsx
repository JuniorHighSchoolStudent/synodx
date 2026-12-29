import * as React from 'react';
import {
  fetchBootstrapStatus,
  fetchCostReport,
  isAbortError,
  runBootstrapIngest,
  runBootstrapRollback,
  runDocsAudit,
  runGcApply,
  runGcPlan,
  type BootstrapStatusResponse,
  type CostReportResponse,
  type DocsAuditGateResult,
  type DocsAuditResponse,
  type GcApplyResponse,
  type GcPlanResponse,
} from '../../lib/interconnectApi';
import { describeApiError } from '../../lib/settingsApi';
import { UNKNOWN, displayCount } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { FORM_CONTROL_CLASS } from '../ui/form-primitives';

export interface DiagnosticsOpsSectionProps {
  projectId?: string;
  redacted?: boolean;
  refreshToken?: number;
  costWindowDays: number;
}

function formatOpsBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return UNKNOWN;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatRatio(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return UNKNOWN;
  return `${(value * 100).toFixed(1)}%`;
}

function formatUsd(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return UNKNOWN;
  if (value === 0) return '$0.00';
  if (Math.abs(value) < 0.01) return `$${value.toFixed(4)}`;
  return `$${value.toFixed(2)}`;
}

function formatUnixTime(ts: number | null | undefined): string {
  if (typeof ts !== 'number' || !Number.isFinite(ts)) return UNKNOWN;
  return new Date(ts * 1000).toLocaleString();
}

function GcPlanSummary({ plan }: { plan: GcPlanResponse }) {
  const candidates = plan.gc_candidate_items ?? plan.gc_candidates ?? [];
  return (
    <div
      data-testid="f2-gc-plan-summary"
      className="flex flex-col gap-1 rounded border border-border-subtle bg-surface-muted/40 p-2 text-[11px]"
    >
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant="outline">候选对象 {candidates.length} 项</Badge>
        <Badge variant="outline">可回收 {formatOpsBytes(plan.reclaimable_bytes)}</Badge>
        {plan.dry_run !== false && <Badge variant="default">dry-run 计划</Badge>}
      </div>
      <span className="text-muted">
        plan_id：<code className="font-mono">{plan.plan_id ?? UNKNOWN}</code>
        {' · '}plan_digest：
        <code className="font-mono">
          {plan.plan_digest ? `${plan.plan_digest.slice(0, 16)}…` : UNKNOWN}
        </code>
      </span>
    </div>
  );
}

function GcApplySummary({ result }: { result: GcApplyResponse }) {
  return (
    <div data-testid="f2-gc-apply-summary" className="flex flex-wrap gap-2 text-[11px]">
      <Badge variant="success">已删除 {displayCount(result.deleted_count)}</Badge>
      <Badge variant="outline">跳过 {displayCount(result.skipped_count)}</Badge>
      <Badge variant={result.failed_count ? 'danger' : 'outline'}>
        失败 {displayCount(result.failed_count)}
      </Badge>
      <Badge variant="outline">释放 {formatOpsBytes(result.freed_bytes)}</Badge>
    </div>
  );
}

function GcSection({ projectId, readOnly }: { projectId?: string; readOnly: boolean }) {
  const [plan, setPlan] = React.useState<GcPlanResponse | null>(null);
  const [result, setResult] = React.useState<GcApplyResponse | null>(null);
  const [busy, setBusy] = React.useState<'plan' | 'apply' | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);

  const handlePlan = async () => {
    if (readOnly || busy) return;
    setBusy('plan');
    setError(null);
    setNotice(null);
    setResult(null);
    try {
      setPlan(await runGcPlan(projectId));
    } catch (planError: unknown) {
      setPlan(null);
      setError(`预演清理计划失败：${describeApiError(planError)}`);
    } finally {
      setBusy(null);
    }
  };

  const handleApply = async () => {
    if (readOnly || busy || !plan?.plan_digest) return;
    setBusy('apply');
    setError(null);
    setNotice(null);
    try {
      const res = await runGcApply(plan.plan_digest, projectId);
      setResult(res);
      setNotice(`清理完成：删除 ${displayCount(res.deleted_count)} 项，释放 ${formatOpsBytes(res.freed_bytes)}`);
      setPlan(null);
    } catch (applyError: unknown) {
      setError(`执行清理失败：${describeApiError(applyError)}`);
    } finally {
      setBusy(null);
    }
  };

  return (
    <section data-testid="f2-ops-gc" className="flex flex-col gap-2 rounded-md border border-border-subtle bg-surface p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-xs font-semibold">运行态垃圾回收（GC）</h4>
          <p className="text-[10px] text-muted">预演仅生成确定性计划摘要；执行清理需 owner 且摘要一致。</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            size="sm"
            variant="outline"
            data-testid="f2-gc-plan-btn"
            disabled={readOnly || busy !== null}
            onClick={() => { void handlePlan(); }}
          >
            {busy === 'plan' ? '预演中…' : '预演清理计划'}
          </Button>
          <Button
            size="sm"
            variant="destructive"
            data-testid="f2-gc-apply-btn"
            disabled={readOnly || busy !== null || !plan?.plan_digest}
            onClick={() => { void handleApply(); }}
          >
            {busy === 'apply' ? '清理中…' : '执行清理'}
          </Button>
        </div>
      </div>
      {readOnly && <p className="text-[10px] text-warning">只读视图禁用 GC 预演与清理。</p>}
      {error && <p className="text-[11px] text-danger">{error}</p>}
      {notice && <p data-testid="f2-gc-result" className="text-[11px] text-success">{notice}</p>}
      {plan && <GcPlanSummary plan={plan} />}
      {result && <GcApplySummary result={result} />}
    </section>
  );
}

interface DocsGateBadge {
  key: string;
  label: string;
  state: 'pass' | 'fail' | 'skipped' | 'unknown';
}

function gateStateFromFlag(value: boolean | undefined): 'pass' | 'fail' | 'unknown' {
  if (value === true) return 'pass';
  if (value === false) return 'fail';
  return 'unknown';
}

function optionalGateState(
  node: DocsAuditGateResult | null | undefined,
  field: 'ok' | 'aligned',
): 'pass' | 'fail' | 'skipped' {
  if (node === null || node === undefined) return 'skipped';
  return node[field] === true ? 'pass' : 'fail';
}

function docsGateStates(audit: DocsAuditResponse): DocsGateBadge[] {
  return [
    { key: 'architecture', label: 'architecture', state: gateStateFromFlag(audit.architecture?.aligned) },
    { key: 'links_and_assets', label: 'links_and_assets', state: gateStateFromFlag(audit.links_and_assets?.ok) },
    { key: 'cli_doc_coverage', label: 'cli_doc_coverage', state: gateStateFromFlag(audit.cli_doc_coverage?.ok) },
    { key: 'roadmap_slice_table', label: 'roadmap_slice_table', state: gateStateFromFlag(audit.roadmap_slice_table?.ok) },
    { key: 'code_doc_bindings', label: 'code_doc_bindings', state: optionalGateState(audit.code_doc_bindings, 'aligned') },
    { key: 'doc_hygiene', label: 'doc_hygiene', state: optionalGateState(audit.doc_hygiene, 'ok') },
    { key: 'code_governance_gate', label: 'code_governance_gate', state: gateStateFromFlag(audit.code_governance_gate?.ok) },
    { key: 'aligned', label: 'aligned', state: gateStateFromFlag(audit.aligned) },
  ];
}

function gateStateLabel(state: DocsGateBadge['state']): string {
  if (state === 'pass') return '通过';
  if (state === 'fail') return '未通过';
  if (state === 'skipped') return '未启用';
  return '未知';
}

function gateBadgeVariant(state: DocsGateBadge['state']): 'success' | 'danger' | 'outline' | 'warning' {
  if (state === 'pass') return 'success';
  if (state === 'fail') return 'danger';
  if (state === 'skipped') return 'outline';
  return 'warning';
}

function DocsAuditSection({ projectId, readOnly }: { projectId?: string; readOnly: boolean }) {
  const [audit, setAudit] = React.useState<DocsAuditResponse | null>(null);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  const handleRun = async () => {
    if (readOnly || busy) return;
    setBusy(true);
    setError(null);
    try {
      setAudit(await runDocsAudit(projectId));
    } catch (auditError: unknown) {
      setAudit(null);
      setError(`文档与治理审计失败：${describeApiError(auditError)}`);
    } finally {
      setBusy(false);
    }
  };

  const gates = audit ? docsGateStates(audit) : [];
  return (
    <section data-testid="f2-ops-docs" className="flex flex-col gap-2 rounded-md border border-border-subtle bg-surface p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-xs font-semibold">文档与治理审计</h4>
          <p className="text-[10px] text-muted">一次性校验架构、链接资源、CLI 文档覆盖、路线图、绑定、卫生与代码门禁。</p>
        </div>
        <Button
          size="sm"
          variant="outline"
          data-testid="f2-docs-audit-btn"
          disabled={readOnly || busy}
          onClick={() => { void handleRun(); }}
        >
          {busy ? '审计中…' : '运行文档与治理审计'}
        </Button>
      </div>
      {readOnly && <p className="text-[10px] text-warning">只读视图禁用写入门禁审计。</p>}
      {error && <p className="text-[11px] text-danger">{error}</p>}
      {audit && (
        <div className="flex flex-col gap-1.5" data-testid="f2-docs-gates">
          {audit.skipped_by_soft_plugin && (
            <p className="text-[10px] text-muted">
              文档治理软插件未启用（{audit.plugin_id ?? 'builtin.doc_governance'}），审计已跳过。
            </p>
          )}
          <div className="flex flex-wrap gap-1.5">
            {gates.map((gate) => (
              <Badge
                key={gate.key}
                variant={gateBadgeVariant(gate.state)}
                data-testid={`f2-docs-gate-${gate.key}`}
              >
                {gate.label} · {gateStateLabel(gate.state)}
              </Badge>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}

function resolveBootstrapActiveTrialText(
  summary: BootstrapStatusResponse['bootstrap_eval'] extends infer E
    ? E extends { summary?: infer S } ? S : undefined
    : undefined,
  evalPayload: BootstrapStatusResponse['bootstrap_eval'],
): string {
  if (summary) {
    return `${summary.active_trial_id ?? '无'}${summary.active_trial?.status ? `（${summary.active_trial.status}）` : ''}`;
  }
  const raw = typeof evalPayload?.active_trial_status === 'string' ? evalPayload.active_trial_status.trim() : '';
  if (!raw || raw === 'unknown') return UNKNOWN;
  if (raw === 'none') return '无';
  const used = evalPayload?.active_trial_samples_used;
  const max = evalPayload?.active_trial_max_samples;
  const progress = typeof used === 'number' && typeof max === 'number' ? ` · 样本 ${used}/${max}` : '';
  return `状态：${raw}${progress}`;
}

function BootstrapSummaryView({
  status,
  loading,
  error,
}: {
  status: BootstrapStatusResponse | null;
  loading: boolean;
  error: string | null;
}) {
  if (error) {
    return <p className="text-[11px] text-danger">自举状态加载失败：{error}</p>;
  }
  if (loading && !status) {
    return <p className="text-[11px] text-muted">正在加载自举经验评估状态…</p>;
  }
  const evalPayload = status?.bootstrap_eval;
  const summary = evalPayload?.summary;
  const lessonCounts = summary?.lesson_counts ?? summary?.lessons_by_state ?? evalPayload?.lesson_counts ?? {};
  const lessonEntries = Object.entries(lessonCounts);
  const derivedLessonTotal = typeof summary?.lesson_total === 'number'
    ? summary.lesson_total
    : (lessonEntries.length > 0 && lessonEntries.every(([, count]) => typeof count === 'number' && Number.isFinite(count))
      ? lessonEntries.reduce((acc, [, count]) => acc + Number(count), 0)
      : undefined);
  const obsCount = summary?.observation_count ?? summary?.total_observations ?? evalPayload?.observation_count;
  const holdoutCount = summary?.holdout_eval_count ?? evalPayload?.holdout_eval_count;
  const hubJob = evalPayload?.hub_job;
  const hubJobText = hubJob
    ? `${hubJob.should_run ? '待运行' : '无待处理'} · ${hubJob.reason ?? UNKNOWN}`
    : typeof evalPayload?.has_pending_evidence === 'boolean'
      ? (evalPayload.has_pending_evidence ? '待运行（存在待评估证据）' : '无待处理')
      : UNKNOWN;
  return (
    <div
      data-testid="f2-bootstrap-summary"
      className="grid grid-cols-1 gap-2 rounded border border-border-subtle bg-surface-muted/40 p-2 text-[11px] md:grid-cols-2"
    >
      {status?.redacted && (
        <p className="text-[10px] text-warning md:col-span-2">只读视图：自举明细由服务端脱敏返回。</p>
      )}
      <div className="flex flex-col gap-0.5">
        <span className="text-muted">观测记录数</span>
        <span>{displayCount(obsCount)}</span>
      </div>
      <div className="flex flex-col gap-0.5">
        <span className="text-muted">经验条目与评估</span>
        <span>
          条目 {displayCount(derivedLessonTotal)} · 留出评估 {displayCount(holdoutCount)} 次 · 通过率 {formatRatio(summary?.holdout_pass_rate)}
        </span>
      </div>
      <div className="flex flex-col gap-0.5">
        <span className="text-muted">经验状态分布</span>
        <div className="flex flex-wrap gap-1">
          {lessonEntries.length === 0 ? (
            <span>{UNKNOWN}</span>
          ) : (
            lessonEntries.map(([key, count]) => (
              <Badge key={key} variant="outline">{key} {displayCount(count)}</Badge>
            ))
          )}
        </div>
      </div>
      <div className="flex flex-col gap-0.5">
        <span className="text-muted">活动 L2 试用</span>
        <span>{resolveBootstrapActiveTrialText(summary, evalPayload)}</span>
      </div>
      <div className="flex flex-col gap-0.5 md:col-span-2">
        <span className="text-muted">经验评估作业（hub_job）</span>
        <span>{hubJobText}</span>
      </div>
    </div>
  );
}

function useBootstrapStatusLoader(
  projectId: string | undefined,
  refreshToken: number | undefined,
  reloadTick: number,
) {
  const [status, setStatus] = React.useState<BootstrapStatusResponse | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const seqRef = React.useRef(0);

  React.useEffect(() => {
    const seq = ++seqRef.current;
    const controller = new AbortController();
    setStatus(null);
    setError(null);
    setLoading(true);
    fetchBootstrapStatus(projectId, controller.signal)
      .then((res) => {
        if (seq !== seqRef.current) return;
        setStatus(res);
        setLoading(false);
      })
      .catch((loadError: unknown) => {
        if (seq !== seqRef.current || isAbortError(loadError)) return;
        setStatus(null);
        setLoading(false);
        setError(describeApiError(loadError));
      });
    return () => controller.abort();
  }, [projectId, refreshToken, reloadTick]);

  return { status, loading, error };
}

function BootstrapRollbackControls({
  readOnly,
  busy,
  trialId,
  reason,
  onTrialIdChange,
  onReasonChange,
  onRollback,
}: {
  readOnly: boolean;
  busy: 'ingest' | 'rollback' | null;
  trialId: string;
  reason: string;
  onTrialIdChange: (value: string) => void;
  onReasonChange: (value: string) => void;
  onRollback: () => void;
}) {
  const disabled = readOnly || busy !== null;
  return (
    <div className="flex flex-wrap items-end gap-2.5 border-t border-border-subtle/70 pt-2.5">
      <label className="flex flex-col gap-1" title="trial_id">
        <span className="text-[11px] font-medium text-foreground/85">目标试用编号</span>
        <input
          type="text"
          data-testid="f2-bootstrap-trial-id"
          value={trialId}
          disabled={disabled}
          placeholder="trial-…"
          onChange={(event) => onTrialIdChange(event.target.value)}
          className={`${FORM_CONTROL_CLASS} min-w-[160px] font-mono`}
        />
      </label>
      <label className="flex min-w-[200px] flex-1 flex-col gap-1" title="reason">
        <span className="text-[11px] font-medium text-foreground/85">回退原因说明</span>
        <input
          type="text"
          data-testid="f2-bootstrap-reason"
          value={reason}
          disabled={disabled}
          placeholder="输入回退原因"
          onChange={(event) => onReasonChange(event.target.value)}
          className={FORM_CONTROL_CLASS}
        />
      </label>
      <Button
        size="sm"
        variant="destructive"
        data-testid="f2-bootstrap-rollback-btn"
        disabled={disabled || !trialId.trim() || !reason.trim()}
        onClick={onRollback}
      >
        {busy === 'rollback' ? '回退中…' : '回退 L2 试用'}
      </Button>
    </div>
  );
}

function BootstrapStatusPanel({
  projectId,
  readOnly,
  refreshToken,
}: {
  projectId?: string;
  readOnly: boolean;
  refreshToken?: number;
}) {
  const [busy, setBusy] = React.useState<'ingest' | 'rollback' | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const [actionError, setActionError] = React.useState<string | null>(null);
  const [trialId, setTrialId] = React.useState('');
  const [reason, setReason] = React.useState('');
  const [reloadTick, setReloadTick] = React.useState(0);
  const reload = () => setReloadTick((value) => value + 1);
  const { status, loading, error } = useBootstrapStatusLoader(projectId, refreshToken, reloadTick);

  const handleIngest = async () => {
    if (readOnly || busy) return;
    setBusy('ingest');
    setNotice(null);
    setActionError(null);
    try {
      const res = await runBootstrapIngest(projectId);
      setNotice(`已采集新观测：新增 ${displayCount(res.added)} 条，累计 ${displayCount(res.total_observations)} 条`);
      reload();
    } catch (ingestError: unknown) {
      setActionError(`采集新观测失败：${describeApiError(ingestError)}`);
    } finally {
      setBusy(null);
    }
  };

  const handleRollback = async () => {
    if (readOnly || busy || !trialId.trim() || !reason.trim()) return;
    setBusy('rollback');
    setNotice(null);
    setActionError(null);
    try {
      const res = await runBootstrapRollback(trialId.trim(), reason.trim(), projectId);
      setNotice(`已回退 L2 试用：${res.trial_id ?? trialId.trim()}（状态：${res.status ?? '未知'}）`);
      setTrialId('');
      setReason('');
      reload();
    } catch (rollbackError: unknown) {
      setActionError(`回退 L2 试用失败：${describeApiError(rollbackError)}`);
    } finally {
      setBusy(null);
    }
  };

  return (
    <section data-testid="f2-ops-bootstrap" className="flex flex-col gap-2 rounded-md border border-border-subtle bg-surface p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-xs font-semibold">自举经验评估 L2</h4>
          <p className="text-[10px] text-muted">读取经验评估账本摘要，采集新观测或回退指定 L2 试用。</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            size="sm"
            variant="outline"
            data-testid="f2-bootstrap-refresh-btn"
            disabled={loading}
            onClick={reload}
          >
            {loading ? '刷新中…' : '刷新状态'}
          </Button>
          <Button
            size="sm"
            variant="default"
            data-testid="f2-bootstrap-ingest-btn"
            disabled={readOnly || busy !== null}
            onClick={() => { void handleIngest(); }}
          >
            {busy === 'ingest' ? '采集中…' : '采集新观测'}
          </Button>
        </div>
      </div>
      {readOnly && <p className="text-[10px] text-warning">只读视图禁用观测采集与 L2 回退。</p>}
      {actionError && <p className="text-[11px] text-danger">{actionError}</p>}
      {notice && <p data-testid="f2-bootstrap-notice" className="text-[11px] text-success">{notice}</p>}
      <BootstrapSummaryView status={status} loading={loading} error={error} />
      <BootstrapRollbackControls
        readOnly={readOnly}
        busy={busy}
        trialId={trialId}
        reason={reason}
        onTrialIdChange={setTrialId}
        onReasonChange={setReason}
        onRollback={() => { void handleRollback(); }}
      />
    </section>
  );
}

function CostReportView({ report }: { report: CostReportResponse }) {
  const summary = report.cost_summary;
  const rows = Array.isArray(report.by_seat) ? report.by_seat : [];
  return (
    <div className="flex flex-col gap-2" data-testid="f2-cost-report-result">
      <div className="grid grid-cols-2 gap-2 rounded border border-border-subtle bg-surface-muted/40 p-2 text-[11px] md:grid-cols-4">
        <div><div className="text-muted">记录数</div><div>{displayCount(report.record_count)}</div></div>
        <div><div className="text-muted">窗口（天）</div><div>{displayCount(report.window_days)}</div></div>
        <div><div className="text-muted">生成时间</div><div>{formatUnixTime(report.generated_at)}</div></div>
        <div><div className="text-muted">总调用</div><div>{displayCount(summary?.total_calls)}</div></div>
        <div><div className="text-muted">执行 / 审监调用</div><div>{displayCount(summary?.exec_calls)} / {displayCount(summary?.audit_calls)}</div></div>
        <div><div className="text-muted">免费 / 付费 / 未知成本</div><div>{displayCount(summary?.free_calls)} / {displayCount(summary?.paid_calls)} / {displayCount(summary?.unknown_cost_calls)}</div></div>
        <div>
          <div className="text-muted">已知成本</div>
          <div>{summary?.total_cost_usd == null ? UNKNOWN : formatUsd(summary.total_cost_usd)}</div>
        </div>
        <div><div className="text-muted">成本覆盖率</div><div>{formatRatio(summary?.cost_coverage_ratio)}</div></div>
        <div><div className="text-muted">Token 覆盖率</div><div>{formatRatio(summary?.token_coverage_ratio)}</div></div>
        <div><div className="text-muted">成本来源</div><div>{summary?.cost_source ?? UNKNOWN}</div></div>
        <div><div className="text-muted">用量来源</div><div>{summary?.usage_source ?? UNKNOWN}</div></div>
      </div>
      {rows.length === 0 ? (
        <p className="text-[11px] text-muted">成本报告没有按席位分账明细。</p>
      ) : (
        <div className="max-h-64 overflow-auto rounded-md border border-border-subtle">
          <table className="w-full min-w-[620px] text-left text-[11px]" data-testid="f2-cost-report-table">
            <thead>
              <tr className="bg-surface-muted text-[10px] text-muted">
                <th className="px-2 py-1.5 font-medium">源池</th>
                <th className="px-2 py-1.5 font-medium">模型</th>
                <th className="px-2 py-1.5 font-medium">角色</th>
                <th className="px-2 py-1.5 font-medium">调用</th>
                <th className="px-2 py-1.5 font-medium">成功率</th>
                <th className="px-2 py-1.5 font-medium">已知成本</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => (
                <tr key={`${row.pool ?? ''}-${row.model ?? ''}-${row.role ?? ''}-${index}`} className="border-t border-border-subtle">
                  <td className="px-2 py-1.5 font-mono">{row.pool ?? UNKNOWN}</td>
                  <td className="px-2 py-1.5 font-mono">{row.model ?? UNKNOWN}</td>
                  <td className="px-2 py-1.5">{row.role ?? UNKNOWN}</td>
                  <td className="px-2 py-1.5">{displayCount(row.calls)}</td>
                  <td className="px-2 py-1.5">{formatRatio(row.ok_rate)}</td>
                  <td className="px-2 py-1.5">{row.cost_usd == null ? UNKNOWN : formatUsd(row.cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function CostReportSection({
  projectId,
  days,
}: {
  projectId?: string;
  days: number;
}) {
  const [report, setReport] = React.useState<CostReportResponse | null>(null);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  const handleLoad = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      setReport(await fetchCostReport(projectId, days));
    } catch (loadError: unknown) {
      setReport(null);
      setError(`加载成本报告失败：${describeApiError(loadError)}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section data-testid="f2-ops-cost" className="flex flex-col gap-2 rounded-md border border-border-subtle bg-surface p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-xs font-semibold">成本报告明细</h4>
          <p className="text-[10px] text-muted">按需加载分层成本与席位分账报告（GET，只读安全）。</p>
        </div>
        <Button
          size="sm"
          variant="outline"
          data-testid="f2-cost-report-load"
          disabled={busy}
          onClick={() => { void handleLoad(); }}
        >
          {busy ? '加载中…' : '加载成本报告'}
        </Button>
      </div>
      {error && <p className="text-[11px] text-danger">{error}</p>}
      {report && <CostReportView report={report} />}
    </section>
  );
}

export function DiagnosticsOpsSection({
  projectId,
  redacted,
  refreshToken,
  costWindowDays,
}: DiagnosticsOpsSectionProps) {
  const readOnly = redacted === true;
  return (
    <details
      data-testid="f2-ops-section"
      className="overflow-hidden rounded-xl border border-border-subtle bg-surface shadow-[var(--synodx-shadow)]"
    >
      <summary
        data-testid="f2-ops-toggle"
        className="cursor-pointer select-none bg-surface-muted/30 px-4 py-3 text-xs font-semibold text-foreground transition-colors hover:bg-surface-muted/60"
      >
        运维与治理工具箱（运行态 GC · 文档与治理审计 · 自举经验评估 L2 · 分层成本报告）
      </summary>
      <div className="grid grid-cols-1 gap-3.5 border-t border-border-subtle p-3.5 xl:grid-cols-2">
        <GcSection projectId={projectId} readOnly={readOnly} />
        <DocsAuditSection projectId={projectId} readOnly={readOnly} />
        <BootstrapStatusPanel
          projectId={projectId}
          readOnly={readOnly}
          refreshToken={refreshToken}
        />
        <CostReportSection projectId={projectId} days={costWindowDays} />
      </div>
    </details>
  );
}
