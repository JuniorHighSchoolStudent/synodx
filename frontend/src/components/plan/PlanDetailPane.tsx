import type { PlanReviewDetailResponse } from '../../lib/planReviewApi';
import { UNKNOWN } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { planStateLabel, planStateTone } from '../trace/format';

const VERDICT_LABELS: Record<string, string> = {
  PASS: '通过',
  APPROVED: '已批准',
  CLEAR: '无异议',
  CONCERNS: '有关注',
  CHANGES_REQUESTED: '退回修改',
  REJECTED: '拒绝',
  FAIL: '未通过',
};

export function isBlindR1Isolated(detail: PlanReviewDetailResponse): boolean {
  return detail.blind_r1_redacted === true
    || detail.blind_isolated === true
    || detail.r1_sealed === false;
}

export function listedSha256s(detail: PlanReviewDetailResponse): string[] {
  const values = [
    ...(Array.isArray(detail.conflicting_plan_sha256s) ? detail.conflicting_plan_sha256s : []),
    ...(Array.isArray(detail.matched_plan_sha256s) ? detail.matched_plan_sha256s : []),
  ];
  return Array.from(new Set(values.filter((value) => typeof value === 'string' && value.trim())));
}

function displayCount(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : UNKNOWN;
}

function nonNegativeInt(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? Math.trunc(value)
    : null;
}

function collectionCount(value: unknown): number | null {
  if (Array.isArray(value)) return value.length;
  if (value !== null && typeof value === 'object') return Object.keys(value).length;
  return null;
}

function submissionList(value: unknown): Array<Record<string, unknown>> {
  if (Array.isArray(value)) {
    return value.filter((item): item is Record<string, unknown> => (
      item !== null && typeof item === 'object' && !Array.isArray(item)
    ));
  }
  if (value !== null && typeof value === 'object') {
    return Object.values(value).filter((item): item is Record<string, unknown> => (
      item !== null && typeof item === 'object' && !Array.isArray(item)
    ));
  }
  return [];
}

function textValue(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function verdictLabel(value: unknown): string {
  const raw = textValue(value);
  if (!raw) return UNKNOWN;
  return VERDICT_LABELS[raw.toUpperCase()] ?? raw;
}

function countFindings(item: Record<string, unknown>): number {
  let total = 0;
  for (const key of ['findings', 'new_findings']) {
    const found = collectionCount(item[key]);
    if (found !== null) total += found;
  }
  return total;
}

export interface PlanReviewCounts {
  r1: number | null;
  r2: number | null;
  required: number | null;
}

export function planReviewCounts(detail: PlanReviewDetailResponse): PlanReviewCounts {
  const r1 = nonNegativeInt(detail.r1_count)
    ?? collectionCount(detail.r1_submissions)
    ?? (Array.isArray(detail.r1_reviews) ? detail.r1_reviews.length : null);
  const r2 = nonNegativeInt(detail.r2_count)
    ?? collectionCount(detail.r2_submissions)
    ?? (Array.isArray(detail.r2_reviews) ? detail.r2_reviews.length : null);
  const required = nonNegativeInt(detail.required_seat_count)
    ?? (Array.isArray(detail.required_seats) ? detail.required_seats.length : null);
  return { r1, r2, required };
}

export interface VersionSelectorProps {
  shas: string[];
  selectedSha?: string;
  onSelect: (sha: string) => void;
}

export function VersionSelector({ shas, selectedSha, onSelect }: VersionSelectorProps) {
  if (shas.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <span className="text-[10px] text-muted">选择冲突版本：</span>
      {shas.map((sha, index) => (
        <button
          key={sha}
          type="button"
          data-testid="f1-plan-sha-select"
          data-plan-sha256={sha}
          aria-pressed={selectedSha === sha}
          className={`rounded border px-2 py-0.5 font-mono text-[10px] ${
            selectedSha === sha
              ? 'border-accent/40 bg-accent/10 text-foreground'
              : 'border-border-subtle bg-surface text-muted hover:text-foreground'
          }`}
          onClick={() => onSelect(sha)}
        >
          {`v${index + 1} · ${sha.slice(0, 10)}`}
        </button>
      ))}
    </div>
  );
}

export interface DetailStatusFlagsProps {
  detail: PlanReviewDetailResponse;
}

export function DetailStatusFlags({ detail }: DetailStatusFlagsProps) {
  return (
    <div className="space-y-2">
      {detail.complete_scan === false && (
        <div className="rounded-md border border-warning/40 bg-warning/10 px-2.5 py-1.5 text-[11px] text-warning">
          计划账本扫描未完成，暂无法验证唯一性
        </div>
      )}
      {(detail.ambiguous_plan_id === true || detail.plan === null) && (
        <div className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
          <div>
            {detail.ambiguous_plan_id === true
              ? '计划 ID 存在多版本冲突，无法唯一定位'
              : '未找到唯一方案评审记录'}
          </div>
          <div className="mt-0.5 text-[10px]">
            冲突版本数 {displayCount(detail.conflicting_version_count)}
            {' · '}匹配版本数 {displayCount(detail.matched_version_count)}
          </div>
        </div>
      )}
      {detail.redacted === true && <Badge variant="warning">只读脱敏</Badge>}
    </div>
  );
}

export interface BlindIsolationBannerProps {
  detail: PlanReviewDetailResponse;
}

export function BlindIsolationBanner({ detail }: BlindIsolationBannerProps) {
  const counts = planReviewCounts(detail);
  const r1 = counts.r1
    ?? nonNegativeInt(detail.r1_submitted_count)
    ?? (Array.isArray(detail.r1_reviews) ? detail.r1_reviews.length : null);
  return (
    <div className="rounded-md border border-warning/40 bg-warning/10 px-3 py-2">
      <div className="text-xs font-medium text-warning">
        盲审 R1 隔离中：封轮前隐藏同轮评审原文
      </div>
      <div className="mt-1 text-[11px] text-muted">
        当前状态：{planStateLabel(detail.state)}
        {' · '}R1 进度 {displayCount(r1)} / {displayCount(counts.required)}
      </div>
      {typeof detail.advisory_count === 'number' && (
        <div className="text-[10px] text-muted">顾问提示 {detail.advisory_count} 条</div>
      )}
    </div>
  );
}

interface SeatConclusion {
  round: 'R1' | 'R2';
  seat: string;
  family: string;
  verdict: string;
  findings: number;
}

function seatConclusions(detail: PlanReviewDetailResponse): SeatConclusion[] {
  const r1List = submissionList(detail.r1_submissions);
  const r2List = submissionList(detail.r2_submissions);
  const r1Fallback = r1List.length > 0 ? r1List : submissionList(detail.r1_reviews);
  const r2Fallback = r2List.length > 0 ? r2List : submissionList(detail.r2_reviews);
  const rows: SeatConclusion[] = [];
  for (const [round, list] of [['R1', r1Fallback], ['R2', r2Fallback]] as const) {
    list.forEach((item, index) => {
      rows.push({
        round,
        seat: textValue(item.seat) ?? textValue(item.role) ?? `席位 ${index + 1}`,
        family: textValue(item.origin_family) ?? UNKNOWN,
        verdict: verdictLabel(item.verdict),
        findings: countFindings(item),
      });
    });
  }
  return rows;
}

function verdictTone(verdict: string): 'success' | 'danger' | 'warning' | 'default' {
  if (verdict === '通过' || verdict === '已批准' || verdict === '无异议') return 'success';
  if (verdict === '退回修改' || verdict === '拒绝' || verdict === '未通过') return 'danger';
  if (verdict === '有关注') return 'warning';
  return 'default';
}

function SeatConclusionsSection({ detail }: { detail: PlanReviewDetailResponse }) {
  const rows = seatConclusions(detail);
  return (
    <section className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">各席评审结论</h4>
      {rows.length === 0 ? (
        <p className="text-[11px] text-muted">暂无各席评审结论</p>
      ) : (
        <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
          {rows.map((row, index) => (
            <div
              key={`${row.round}-${row.seat}-${index}`}
              className="flex flex-wrap items-center gap-1.5 rounded border border-border-subtle bg-surface-muted/50 px-2 py-1.5"
            >
              <Badge variant="outline" className="text-[10px]">{row.round}</Badge>
              <span className="text-[11px] font-medium">{row.seat}</span>
              <span className="text-[10px] text-muted">{row.family}</span>
              <Badge variant={verdictTone(row.verdict)} className="text-[10px]">{row.verdict}</Badge>
              {row.findings > 0 && <span className="text-[10px] text-muted">意见 {row.findings}</span>}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

function receiptDigestOf(detail: PlanReviewDetailResponse): string | null {
  const receipt = detail.approval_receipt;
  if (receipt && typeof receipt === 'object') {
    const digest = textValue((receipt as Record<string, unknown>).receipt_digest);
    if (digest) return digest;
  }
  return textValue(detail.approval_receipt_digest);
}

function ApprovalReceiptSummary({ detail }: { detail: PlanReviewDetailResponse }) {
  const receipt = detail.approval_receipt && typeof detail.approval_receipt === 'object'
    ? detail.approval_receipt as Record<string, unknown>
    : null;
  const digest = receiptDigestOf(detail);
  const requiredSeats = Array.isArray(detail.required_seats)
    ? detail.required_seats
    : Array.isArray(receipt?.required_seats)
      ? (receipt?.required_seats as unknown[]).filter((item): item is string => typeof item === 'string')
      : [];
  const receiptStatus = textValue(receipt?.status);
  const hasAny = Boolean(receipt || digest || detail.has_approval_receipt === true);
  return (
    <section className="space-y-1.5">
      <h4 className="text-[11px] font-semibold">批准回执摘要</h4>
      {!hasAny ? (
        <p className="text-[11px] text-muted">暂无批准回执</p>
      ) : (
        <div className="space-y-1 rounded border border-border-subtle bg-surface-muted/50 px-2 py-1.5 text-[11px]">
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge variant={detail.has_approval_receipt ? 'success' : 'outline'} className="text-[10px]">
              {receiptStatus ? planStateLabel(receiptStatus) : '已签发批准回执'}
            </Badge>
            {requiredSeats.length > 0 && (
              <span className="text-[10px] text-muted">必需席位：{requiredSeats.join(' / ')}</span>
            )}
          </div>
          {digest && (
            <div className="break-all font-mono text-[10px] text-muted">回执摘要：{digest}</div>
          )}
        </div>
      )}
    </section>
  );
}

export interface PlanDetailBodyProps {
  detail: PlanReviewDetailResponse;
}

export function PlanDetailBody({ detail }: PlanDetailBodyProps) {
  if (isBlindR1Isolated(detail) || detail.plan === null) return null;
  const counts = planReviewCounts(detail);
  const isRedacted = detail.redacted === true;
  return (
    <div className="space-y-2 text-[11px]">
      <div className="flex flex-wrap items-center gap-1.5">
        <Badge variant={planStateTone(detail.state)}>状态：{planStateLabel(detail.state)}</Badge>
        <Badge variant={detail.has_approval_receipt ? 'success' : 'outline'}>
          {detail.has_approval_receipt ? '已签发批准回执' : '暂无批准回执'}
        </Badge>
        {detail.conflicting === true && <Badge variant="danger">版本冲突</Badge>}
        {isRedacted && <Badge variant="warning">只读脱敏</Badge>}
      </div>
      <dl className="grid grid-cols-3 gap-1.5">
        <div className="rounded border border-border-subtle bg-surface-muted px-2 py-1.5">
          <dt className="text-[10px] text-muted">R1 评审</dt>
          <dd>{displayCount(counts.r1)}</dd>
        </div>
        <div className="rounded border border-border-subtle bg-surface-muted px-2 py-1.5">
          <dt className="text-[10px] text-muted">R2 评审</dt>
          <dd>{displayCount(counts.r2)}</dd>
        </div>
        <div className="rounded border border-border-subtle bg-surface-muted px-2 py-1.5">
          <dt className="text-[10px] text-muted">必需席位</dt>
          <dd>{displayCount(counts.required)}</dd>
        </div>
      </dl>
      {typeof detail.plan_sha256 === 'string' && detail.plan_sha256 && !isRedacted && (
        <div className="break-all font-mono text-[10px] text-muted">sha256: {detail.plan_sha256}</div>
      )}
      {detail.state && (
        <span className="font-mono text-[10px] text-muted">协议状态：{detail.state}</span>
      )}
      {!isRedacted && <SeatConclusionsSection detail={detail} />}
      {!isRedacted && <ApprovalReceiptSummary detail={detail} />}
    </div>
  );
}
