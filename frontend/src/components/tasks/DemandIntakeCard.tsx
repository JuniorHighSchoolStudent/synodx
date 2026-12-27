import * as React from 'react';
import { ApiError, type DashboardSnapshot } from '../../lib/api';
import { asRecord, cn, displayValue, UNKNOWN } from '../../lib/utils';
import { isObserveOnlyProject } from '../../lib/workbenchMetrics';
import {
  submitVoiceIntake,
  type TurnMode,
  type VoiceIntakeRecord,
} from '../../lib/workbenchApi';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';

interface ActionStatus {
  tone: 'ok' | 'error';
  text: string;
}

function describeIntakeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return `无权限提交需求录入（403 ${error.code}）`;
    return `${error.message}（${error.status} / ${error.code}）`;
  }
  return error instanceof Error ? error.message : '提交失败';
}

function sourceLabel(value: unknown): string {
  if (value === 'manual_transcript') return '手动录入';
  if (value === 'keyboard_dictation') return '键盘口述';
  if (value === 'browser_web_speech') return '浏览器语音';
  if (value === 'local_stt') return '本地语音识别';
  return UNKNOWN;
}

function parseTimestamp(value: unknown): Date | null {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    const stamp = value < 1e12 ? value * 1000 : value;
    const date = new Date(stamp);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  if (typeof value === 'string' && value.trim()) {
    const normalized = value.trim().replace(/(\.\d{3})\d+/, '$1');
    const ms = Date.parse(normalized);
    return Number.isFinite(ms) ? new Date(ms) : null;
  }
  return null;
}

function formatTimestamp(value: unknown): string {
  const date = parseTimestamp(value);
  if (!date) {
    return typeof value === 'string' && value.trim() ? value.trim() : UNKNOWN;
  }
  try {
    return date.toLocaleString('zh-CN', { hour12: false });
  } catch {
    return date.toISOString();
  }
}

function IntakeStatusLine({ status }: { status: ActionStatus | null }) {
  return (
    <div
      data-testid="f3-intake-status"
      role="status"
      aria-live="polite"
      className={cn(
        'min-h-[16px] break-words text-[11px]',
        status?.tone === 'error' ? 'text-danger' : (status ? 'text-success' : 'text-muted'),
      )}
    >
      {status?.text ?? ''}
    </div>
  );
}

function useDemandIntakeForm(
  snapshot: DashboardSnapshot | undefined,
  activeProjectId: string | undefined,
  canWrite: boolean,
  onReload: () => void,
) {
  const observeOnly = isObserveOnlyProject(snapshot);
  const [text, setText] = React.useState('');
  const [submitAsHelp, setSubmitAsHelp] = React.useState(false);
  const [title, setTitle] = React.useState('');
  const [mode, setMode] = React.useState<TurnMode>('ask');
  const [submitting, setSubmitting] = React.useState(false);
  const [status, setStatus] = React.useState<ActionStatus | null>(null);

  React.useEffect(() => {
    if (observeOnly && mode === 'work') setMode('ask');
  }, [observeOnly, mode]);

  const canSubmit = canWrite
    && text.trim().length > 0
    && !submitting
    && !(observeOnly && mode === 'work');

  const handleSubmit = async () => {
    const trimmed = text.trim();
    if (!canSubmit || !trimmed) return;
    setSubmitting(true);
    setStatus(null);
    try {
      const trimmedTitle = title.trim();
      await submitVoiceIntake({
        raw_transcript: trimmed,
        source: 'manual_transcript',
        locale: 'zh-CN',
        submit_as_help_request: submitAsHelp,
        dispatch_turn: submitAsHelp,
        mode,
        ...(submitAsHelp && trimmedTitle ? { title: trimmedTitle } : {}),
        ...(activeProjectId ? { project_id: activeProjectId } : {}),
      }, activeProjectId);
      setStatus({ tone: 'ok', text: '已提交需求录入' });
      setText('');
      setTitle('');
      onReload();
    } catch (error) {
      setStatus({ tone: 'error', text: describeIntakeError(error) });
    } finally {
      setSubmitting(false);
    }
  };

  return {
    observeOnly, text, setText, submitAsHelp, setSubmitAsHelp, title, setTitle,
    mode, setMode, submitting, status, canSubmit, handleSubmit,
  };
}

function IntakeHistory({ intakes, visible }: { intakes: VoiceIntakeRecord[]; visible: boolean }) {
  return (
    <div data-testid="f3-intake-history" className="flex flex-col gap-2">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium">近期需求录入</span>
        {visible && <Badge variant="outline">{intakes.length} 条</Badge>}
      </div>
      {!visible ? (
        <p className="rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-2 text-[11px] text-muted">
          当前为只读视图，需求录入历史已按权限隐藏
        </p>
      ) : intakes.length === 0 ? (
        <p className="text-[11px] text-muted">暂无需求录入记录</p>
      ) : (
        <ul className="flex flex-col gap-1.5">
          {intakes.slice(0, 8).map((item, index) => {
            const help = asRecord(item.help_request);
            const turn = asRecord(item.turn);
            return (
              <li
                key={item.intake_id ?? `intake-${index}`}
                className="rounded-md border border-border-subtle bg-surface-muted/40 px-2.5 py-1.5 text-[11px]"
              >
                <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-muted">
                  <span>{sourceLabel(item.source)}</span>
                  <span>{formatTimestamp(item.created_at)}</span>
                  {typeof help.help_id === 'string' && help.help_id && <span>已生成求助</span>}
                  {typeof turn.turn_id === 'string' && turn.turn_id && <span>已派发回合</span>}
                </div>
                <p className="mt-1 break-words">
                  {displayValue(item.cleaned_text ?? item.raw_transcript, UNKNOWN)}
                </p>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

export interface DemandIntakeCardProps {
  snapshot?: DashboardSnapshot;
  activeProjectId?: string;
  canWrite: boolean;
  canAccessSensitive: boolean;
  intakes: VoiceIntakeRecord[];
  onReload: () => void;
}

export function DemandIntakeCard({
  snapshot,
  activeProjectId,
  canWrite,
  canAccessSensitive,
  intakes,
  onReload,
}: DemandIntakeCardProps) {
  const form = useDemandIntakeForm(snapshot, activeProjectId, canWrite, onReload);
  const inputDisabled = !canWrite || form.submitting;
  return (
    <Card data-testid="f3-demand-intake-card" className="min-w-0">
      <CardHeader>
        <CardTitle>快速需求录入与提炼</CardTitle>
        <CardDescription>输入需求描述或口述要点，可同时创建待答复求助并派发回合</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <form
          className="flex flex-col gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            void form.handleSubmit();
          }}
        >
          <textarea
            data-testid="f3-intake-text"
            value={form.text}
            disabled={inputDisabled}
            rows={4}
            placeholder="输入需要协作处理的需求描述或口述要点…"
            onChange={(event) => form.setText(event.target.value)}
            className="w-full resize-y rounded-md border border-border-subtle bg-surface px-2.5 py-2 text-xs disabled:cursor-not-allowed disabled:opacity-60"
          />
          <label className="inline-flex items-center gap-1.5 text-[11px]">
            <input
              type="checkbox"
              data-testid="f3-intake-as-help"
              checked={form.submitAsHelp}
              disabled={inputDisabled}
              onChange={(event) => form.setSubmitAsHelp(event.target.checked)}
            />
            同时创建待答复求助并派发回合
          </label>
          {form.submitAsHelp && (
            <input
              type="text"
              data-testid="f3-intake-title"
              value={form.title}
              disabled={inputDisabled}
              placeholder="求助标题（可选）"
              onChange={(event) => form.setTitle(event.target.value)}
              className="h-8 w-full rounded-md border border-border-subtle bg-surface px-2.5 text-xs disabled:cursor-not-allowed disabled:opacity-60"
            />
          )}
          <div className="flex flex-wrap items-center gap-2">
            <select
              data-testid="f3-intake-mode"
              value={form.mode}
              disabled={inputDisabled}
              onChange={(event) => form.setMode(event.target.value === 'work' ? 'work' : 'ask')}
              className="h-7 rounded-md border border-border-subtle bg-surface px-2 text-xs disabled:cursor-not-allowed disabled:opacity-60"
            >
              <option value="ask">只读分析</option>
              <option value="work" disabled={form.observeOnly}>
                {form.observeOnly ? '隔离执行（只读观察项目不可用）' : '隔离执行'}
              </option>
            </select>
            <Button
              data-testid="f3-intake-submit"
              type="submit"
              size="sm"
              disabled={!form.canSubmit}
            >
              {form.submitting ? '提交中…' : '提交需求录入'}
            </Button>
          </div>
          {!canWrite && (
            <p className="text-[11px] text-muted">当前为只读视图或身份未确认，需求录入已禁用。</p>
          )}
          <IntakeStatusLine status={form.status} />
        </form>
        <IntakeHistory intakes={intakes} visible={canAccessSensitive} />
      </CardContent>
    </Card>
  );
}
