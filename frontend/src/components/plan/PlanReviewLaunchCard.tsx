import * as React from 'react';
import { ChevronDown, ChevronRight, Loader2, ShieldCheck } from 'lucide-react';
import { ApiError } from '../../lib/api';
import {
  runAutomatedPlanReview,
  type RunAutomatedPlanReviewResponse,
} from '../../lib/planReviewApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { FORM_CONTROL_CLASS, FORM_TEXTAREA_CLASS } from '../ui/form-primitives';

const DEFAULT_PRIOR_TEMPLATE = `## 架构目标与改动边界
- 目标摘要：
- 拟改动模块 / write_set：

## 外部最新技术先验对标（必填）
- **Community（社区最新工程实践）**：
- **OpenAI（Agents SDK / Codex Plan & Guardrails 技术文档）**：
- **Google（Gemini / ADK / Antigravity Hooks 技术文档）**：
- **Anthropic（Claude Plan Mode / Effective Agents Harness 技术文档）**：
- **DeepSeek（Reasoning / Prefix-Cache & Verifier 技术文档）**：

## 核心设计与验收判据
1. 
2. `;

export interface PlanReviewLaunchCardProps {
  projectId?: string;
  onCompleted: (planId: string) => void;
}

export function PlanReviewLaunchCard({ projectId, onCompleted }: PlanReviewLaunchCardProps) {
  const [open, setOpen] = React.useState(false);
  const [authorFamily, setAuthorFamily] = React.useState('');
  const [planId, setPlanId] = React.useState('');
  const [writeSetText, setWriteSetText] = React.useState('');
  const [planMarkdown, setPlanMarkdown] = React.useState(DEFAULT_PRIOR_TEMPLATE);
  const [submitting, setSubmitting] = React.useState(false);
  const [result, setResult] = React.useState<RunAutomatedPlanReviewResponse | null>(null);
  const [errorText, setErrorText] = React.useState<string | null>(null);

  const handleRun = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!authorFamily.trim() || !planMarkdown.trim() || submitting) return;
    setSubmitting(true);
    setErrorText(null);
    setResult(null);
    try {
      const ws = writeSetText
        .split(',')
        .map((item) => item.trim())
        .filter(Boolean);
      const res = await runAutomatedPlanReview(
        {
          author_family: authorFamily,
          review_metadata: { kind: 'architecture_change' },
          plan_markdown: planMarkdown,
          ...(planId.trim() ? { plan_id: planId.trim() } : {}),
          ...(ws.length > 0 ? { write_set: ws } : {}),
          require_external_priors: true,
          cross_review_mode: 'always',
        },
        projectId,
      );
      setResult(res);
      if (res.plan_id) onCompleted(res.plan_id);
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setErrorText(`${err.message} (${err.code})`);
      } else {
        setErrorText(err instanceof Error ? err.message : '发起双轮异族方案评审失败');
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      data-testid="f1-plan-launch-card"
      className="rounded-xl border border-border-subtle bg-surface p-3.5 shadow-[var(--synodx-shadow)]"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          data-testid="f1-plan-launch-toggle"
          aria-expanded={open}
          onClick={() => setOpen((prev) => !prev)}
          className="inline-flex items-center gap-2 text-left text-xs font-semibold text-foreground hover:text-accent"
        >
          {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
          <ShieldCheck className="h-4 w-4 text-accent" />
          <span>发起架构方案异族双审（默认 R1 独立盲审 + R2 交叉互评）</span>
        </button>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant="outline" className="text-[10px]">
            社区 + OpenAI / Google / Anthropic / DeepSeek 先验对标
          </Badge>
          <Badge variant="outline" className="text-[10px]">2 轮全量交叉评审</Badge>
        </div>
      </div>
      {open && (
        <form onSubmit={(e) => void handleRun(e)} className="mt-3 flex flex-col gap-2.5 border-t border-border-subtle pt-3">
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            <label className="flex flex-col gap-1 text-[11px] text-muted">
              <span>起草者模型家族（自动避嫌）</span>
              <select
                data-testid="f1-plan-author-family"
                value={authorFamily}
                disabled={submitting}
                onChange={(e) => setAuthorFamily(e.target.value)}
                className={FORM_CONTROL_CLASS}
              >
                <option value="">-- 请选择起草模型家族 --</option>
                <option value="google-gemini">google-gemini</option>
                <option value="openai-gpt">openai-gpt</option>
                <option value="anthropic-claude">anthropic-claude</option>
                <option value="deepseek">deepseek</option>
                <option value="xai-grok">xai-grok</option>
              </select>
            </label>
            <label className="flex flex-col gap-1 text-[11px] text-muted">
              <span>计划 ID（可选，自动派生）</span>
              <input
                type="text"
                data-testid="f1-plan-input-id"
                value={planId}
                disabled={submitting}
                placeholder="如 plan-trading-arch-v1"
                onChange={(e) => setPlanId(e.target.value)}
                className={FORM_CONTROL_CLASS}
              />
            </label>
            <label className="flex flex-col gap-1 text-[11px] text-muted">
              <span>拟改动路径 write_set（逗号分隔，可选）</span>
              <input
                type="text"
                data-testid="f1-plan-input-writeset"
                value={writeSetText}
                disabled={submitting}
                placeholder="如 core_modules/router.py, docs/design.md"
                onChange={(e) => setWriteSetText(e.target.value)}
                className={FORM_CONTROL_CLASS}
              />
            </label>
          </div>
          <textarea
            data-testid="f1-plan-input-markdown"
            rows={10}
            value={planMarkdown}
            disabled={submitting}
            onChange={(e) => setPlanMarkdown(e.target.value)}
            className={FORM_TEXTAREA_CLASS}
          />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[11px] text-muted">
              自动排除起草家族，调度异族旗舰模型执行 R1 盲审 → 封存解封 → R2 交叉互评并签发批准回执
            </span>
            <Button
              type="submit"
              size="sm"
              data-testid="f1-plan-launch-submit"
              disabled={submitting || !authorFamily.trim() || !planMarkdown.trim()}
            >
              {submitting ? (
                <span className="inline-flex items-center gap-1.5">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  正在执行 R1+R2 异族双审…
                </span>
              ) : (
                '启动两轮异族方案双审'
              )}
            </Button>
          </div>
          {errorText && (
            <div data-testid="f1-plan-launch-error" className="rounded border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
              {errorText}
            </div>
          )}
          {result && (
            <div
              data-testid="f1-plan-launch-result"
              className={`rounded border px-2.5 py-1.5 text-[11px] ${
                result.approved
                  ? 'border-success/30 bg-success/10 text-success'
                  : 'border-warning/30 bg-warning/10 text-warning'
              }`}
            >
              方案 `{result.plan_id}` 已完成 {result.rounds_executed ?? 2} 轮评审 · 状态：{result.state}
              {result.approval_receipt_path ? ` · 已签发回执` : ' · 存在需修订意见'}
            </div>
          )}
        </form>
      )}
    </div>
  );
}
