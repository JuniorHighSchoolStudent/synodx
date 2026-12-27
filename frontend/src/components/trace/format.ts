import { UNKNOWN } from '../../lib/utils';
import type { TraceBadge, TraceCost, TraceTokenUsage } from '../../lib/traceApi';

const NUMBER_FORMATTER = new Intl.NumberFormat('zh-CN');

const FREEZE_PREFIX_RE = /^冻结实施(?:计划|方案)\s*(?:[（(][^）)]{1,40}[）)]|\s*v\d+(?:\.\d+)*)?\s*[:：]\s*/u;
const INTEGRATION_PREFIX_RE = /^__integration__\s*(?:[·•\-:：|]\s*)?/u;
const INTEGRATION_FULL_RE = /^(?:跨包)?集成联调.*验收$/u;

const REASON_CODE_LABELS: Record<string, string> = {
  selected: '策略选中',
  free_first_weighted: '免费优先 · 权重均衡',
  free_first_weighted_selected: '免费优先 · 权重均衡选中',
  capacity_fallback: '容量回退',
  fallback: '回退选择',
  cost_first: '成本优先',
  weighted_then_cost: '权重优先 · 成本次优',
  weighted: '权重均衡',
  weighted_pressure: '权重压力均衡',
  free_tier: '免费额度策略',
  free_first: '免费优先',
  pool_gate_disabled: '源池门禁停用',
  tainted_origin_family: '异族隔离拦截',
  cooldown_active: '冷却中',
  quota_exhausted: '配额耗尽',
  probe_failed: '能力探测失败',
  capability_floor_violation: '能力档位不足',
  auditor_capability_floor_violation: '审监能力档位不足',
  tier_mismatch: '档位不匹配',
  probe_budget_deferred: '探测预算延后',
  unprobed_or_expired: '未探测或已过期',
  family_tainted: '同源家族隔离',
  manual_override: '人工指定',
  unknown: '未知',
};

const PLAN_STATE_LABELS: Record<string, string> = {
  approved: '已批准',
  r2_cross: '交叉复审中',
  r1_blind: '盲审中',
  superseded: '已替代',
  frozen: '已冻结',
  draft: '草稿',
  changes_requested: '退回修改',
  rejected: '已拒绝',
  withdrawn: '已撤回',
  gc_archived: '已归档',
};

const TIER_LABELS: Record<string, string> = {
  tier_s1: 'S1 旗舰',
  tier_s2: 'S2 次旗舰',
  tier_s3: 'S3 轻量',
  tier_e1: 'E1 强化',
  tier_e2: 'E2 主力',
  tier_e3: 'E3 基础',
};

export const LANE_LABEL_FALLBACKS: Record<string, string> = {
  'cli execution': '开发实现',
  'cli review': '代码评审',
  'cli supervision': '独立监督',
  'cli advisory': '顾问席',
  'mobile turns': '移动会话',
  'project stages': '项目阶段',
  'plan cross review': '计划交叉评审',
  'trellis spec': '规范与契约',
  'watched exec': '受控命令',
  'session ledger': '会话账本',
};

export function formatNumber(value?: number | null): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return UNKNOWN;
  return NUMBER_FORMATTER.format(value);
}

// Keep 5-digit Token counts ungrouped to preserve the legacy F-1 E2E wording
// (`总计 43210`); group larger counts such as `3,116,526` per contract.
const TOKEN_GROUPING_THRESHOLD = 100_000;

export function formatTokenCount(value: number): string {
  return Math.abs(value) >= TOKEN_GROUPING_THRESHOLD ? formatNumber(value) : String(value);
}

export function formatDuration(ms?: number | null): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return UNKNOWN;
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)}s`;
  const minutes = Math.floor(ms / 60_000);
  const seconds = Math.round((ms % 60_000) / 1000);
  return seconds > 0 ? `${minutes}m ${seconds}s` : `${minutes}m`;
}

export function formatIdleSpan(ms?: number | null): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return UNKNOWN;
  const totalMinutes = Math.max(1, Math.round(ms / 60_000));
  if (totalMinutes < 60) return `${totalMinutes}m`;
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
}

export function cleanDisplayTitle(raw?: string | null): string {
  if (typeof raw !== 'string') return '';
  let text = raw.trim().replace(FREEZE_PREFIX_RE, '').trim();
  if (INTEGRATION_PREFIX_RE.test(text)) {
    const rest = text.replace(INTEGRATION_PREFIX_RE, '').trim();
    if (!rest || INTEGRATION_FULL_RE.test(rest)) return '集成联调与验收';
    return `集成联调与验收 · ${rest}`;
  }
  return text;
}

export function formatLaneLabel(raw?: string | null): string {
  if (typeof raw !== 'string' || !raw.trim()) return '执行泳道';
  const text = raw.trim();
  if (INTEGRATION_PREFIX_RE.test(text)) {
    const rest = text.replace(INTEGRATION_PREFIX_RE, '').trim();
    if (!rest || INTEGRATION_FULL_RE.test(rest) || /集成联调/u.test(rest)) return '集成联调与验收';
    return `集成联调与验收 · ${rest}`;
  }
  const fallback = LANE_LABEL_FALLBACKS[text.toLowerCase()];
  if (fallback) return fallback;
  return cleanDisplayTitle(text) || '执行泳道';
}

export function reasonCodeLabel(code?: string | null): string {
  if (typeof code !== 'string' || !code.trim()) return UNKNOWN;
  const trimmed = code.trim();
  const base = trimmed.split(':', 1)[0].trim().toLowerCase();
  return REASON_CODE_LABELS[base] ?? trimmed;
}

export function planStateLabel(state?: string | null): string {
  if (typeof state !== 'string' || !state.trim()) return UNKNOWN;
  const trimmed = state.trim();
  return PLAN_STATE_LABELS[trimmed.toLowerCase()] ?? trimmed;
}

export function planStateTone(
  state?: string | null,
): 'success' | 'warning' | 'danger' | 'default' | 'accent' {
  const key = typeof state === 'string' ? state.trim().toLowerCase() : '';
  if (key === 'approved') return 'success';
  if (key === 'changes_requested' || key === 'rejected') return 'danger';
  if (key === 'r1_blind' || key === 'r2_cross' || key === 'frozen') return 'accent';
  if (key === 'draft') return 'warning';
  return 'default';
}

export function tierLabel(tier?: string | null): string {
  if (typeof tier !== 'string' || !tier.trim()) return UNKNOWN;
  const trimmed = tier.trim();
  return TIER_LABELS[trimmed.toLowerCase()] ?? trimmed;
}

export function formatTimestamp(ms?: number | null): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return UNKNOWN;
  try {
    return new Date(ms).toLocaleString('zh-CN', { hour12: false });
  } catch {
    return UNKNOWN;
  }
}

export function formatUsd(usd?: number | null): string {
  return typeof usd === 'number' && Number.isFinite(usd) ? `$${usd.toFixed(4)}` : UNKNOWN;
}

export function formatCost(cost?: TraceCost | null): string {
  if (!cost) return UNKNOWN;
  const state = cost.state ?? 'unknown';
  if (state === 'priced') return formatUsd(cost.usd);
  if (state === 'free_tier_policy') return '免费额度策略';
  if (state === 'total_tokens_unsplit') return '仅总 Token（未拆分）';
  return UNKNOWN;
}

export function formatTokenUsage(usage?: TraceTokenUsage | null): string {
  if (!usage) return UNKNOWN;
  const parts: string[] = [];
  if (typeof usage.total_tokens === 'number') parts.push(`总计 ${formatTokenCount(usage.total_tokens)}`);
  if (typeof usage.input_tokens === 'number') parts.push(`输入 ${formatTokenCount(usage.input_tokens)}`);
  if (typeof usage.output_tokens === 'number') parts.push(`输出 ${formatTokenCount(usage.output_tokens)}`);
  if (typeof usage.cached_input_tokens === 'number') {
    parts.push(`缓存 ${formatTokenCount(usage.cached_input_tokens)}`);
  }
  if (typeof usage.reasoning_tokens === 'number') {
    parts.push(`推理 ${formatTokenCount(usage.reasoning_tokens)}`);
  }
  return parts.length > 0 ? parts.join(' · ') : UNKNOWN;
}

export function badgeTone(badge?: TraceBadge | null): 'success' | 'warning' | 'danger' | 'default' {
  const tone = badge?.tone ?? '';
  if (tone === 'success' || badge?.code === 'succeeded' || badge?.code === 'ok' || badge?.code === 'passed') {
    return 'success';
  }
  if (tone === 'danger' || badge?.code === 'failed' || badge?.code === 'error') return 'danger';
  if (tone === 'warning' || badge?.code === 'blocked' || badge?.code === 'in_progress') return 'warning';
  return 'default';
}

export function badgeLabel(badge?: TraceBadge | null, fallbackStatus?: string | null): string {
  return badge?.label || fallbackStatus || UNKNOWN;
}

export function usageSummaryLine(summary?: Record<string, unknown> | null): string {
  if (!summary) return UNKNOWN;
  const tokens = typeof summary.known_total_tokens_subtotal === 'number'
    ? summary.known_total_tokens_subtotal
    : summary.total_tokens;
  const tokenPart = typeof tokens === 'number' && Number.isFinite(tokens)
    ? `${formatNumber(tokens)} Token`
    : UNKNOWN;
  const costState = summary.cost_state;
  let costPart = UNKNOWN;
  if (costState === 'priced' && typeof summary.estimated_cost_usd === 'number') {
    costPart = formatUsd(summary.estimated_cost_usd);
  } else if (costState === 'free_tier_policy') {
    costPart = '免费额度';
  } else if (costState === 'total_tokens_unsplit') {
    costPart = '仅总 Token';
  }
  return `${tokenPart} · ${costPart}`;
}
