export const TIER_TAXONOMY_VERSION = 2 as const;

export const CANONICAL_AUDIT_TIERS = ['tier_s1', 'tier_s2', 'tier_s3'] as const;
export const CANONICAL_EXEC_TIERS = ['tier_e1', 'tier_e2', 'tier_e3'] as const;
export const CANONICAL_ALL_TIERS = [
  ...CANONICAL_AUDIT_TIERS,
  ...CANONICAL_EXEC_TIERS,
] as const;

/** Formal audit roles only accept S1/S2; S3 would trigger auditor_capability_floor_violation. */
export const AUDIT_MIN_FLOOR_TIERS = ['tier_s1', 'tier_s2'] as const;

export type CanonicalAuditTier = (typeof CANONICAL_AUDIT_TIERS)[number];
export type CanonicalExecTier = (typeof CANONICAL_EXEC_TIERS)[number];
export type CanonicalTier = (typeof CANONICAL_ALL_TIERS)[number];
export type AuditMinFloorTier = (typeof AUDIT_MIN_FLOOR_TIERS)[number];

export interface TierMeta {
  code: string;
  series: 'audit' | 'exec';
  label: string;
  title: string;
  description: string;
}

export const TIER_META: Record<CanonicalTier, TierMeta> = {
  tier_s1: {
    code: 'S1',
    series: 'audit',
    label: 'S1 · 顶级旗舰审监',
    title: '顶级旗舰审监',
    description: '默认正式审监与方案交叉评审档',
  },
  tier_s2: {
    code: 'S2',
    series: 'audit',
    label: 'S2 · 次级旗舰审监',
    title: '次级旗舰审监',
    description: '旧 tier_s 的规范别名，仅用于短缺降级或顾问席',
  },
  tier_s3: {
    code: 'S3',
    series: 'audit',
    label: 'S3 · 轻量化审监',
    title: '轻量化审监',
    description: '辅助参考档，不担任正式审监',
  },
  tier_e1: {
    code: 'E1',
    series: 'exec',
    label: 'E1 · 强力执行',
    title: '强力执行',
    description: '复杂架构重构与关键代码实现',
  },
  tier_e2: {
    code: 'E2',
    series: 'exec',
    label: 'E2 · 标准执行',
    title: '标准执行',
    description: '常规业务开发与回归测试',
  },
  tier_e3: {
    code: 'E3',
    series: 'exec',
    label: 'E3 · 轻量/免费执行',
    title: '轻量/免费执行',
    description: '最低能力档，免费优先试跑与简单任务',
  },
};

const CANONICAL_TIER_SET = new Set<string>(CANONICAL_ALL_TIERS);

/** Normalize a tier under SSOT v2; legacy 'tier_s' is the canonical alias of tier_s2. */
export function normalizeTierV2(raw: unknown): CanonicalTier | null {
  if (typeof raw !== 'string') return null;
  const text = raw.trim();
  if (!text) return null;
  const candidate = text === 'tier_s' ? 'tier_s2' : text;
  return CANONICAL_TIER_SET.has(candidate) ? (candidate as CanonicalTier) : null;
}

export function isAuditMinFloorTier(raw: unknown): raw is AuditMinFloorTier {
  const normalized = normalizeTierV2(raw);
  return normalized !== null && (AUDIT_MIN_FLOOR_TIERS as readonly string[]).includes(normalized);
}

export const TIER_BEARING_CONFIG_KEYS = new Set([
  'model_tier_overrides',
  'model_credit_multipliers',
  'audit_role_min_tiers',
  'degraded_audit_fallback_tiers',
  'routine_package_review_policy',
]);

/** Attach explicit integer tier_taxonomy_version: 2 whenever a tier-bearing field is patched. */
export function withTierTaxonomyVersion(patch: Record<string, unknown>): Record<string, unknown> {
  const hasTierField = Object.keys(patch).some((key) => TIER_BEARING_CONFIG_KEYS.has(key));
  if (!hasTierField) return { ...patch };
  return { ...patch, tier_taxonomy_version: TIER_TAXONOMY_VERSION };
}

export const GLOBAL_ONLY_CONFIG_FIELDS = new Set([
  'allowed_import_roots',
  'allowed_remote_hosts',
  'dashboard_port',
  'pool_concurrency_limits',
  'runtime_gc_policy',
]);

export const PROJECT_ONLY_CONFIG_FIELDS = new Set([
  'ranking_preference',
  'cost_balance_mode',
  'require_plan_review',
  's1_review_mode',
  'plan_cross_review_mode',
  'quorum_min_reviewers',
  'quorum_min_supervisors',
  'audit_role_min_tiers',
  'audit_quorum_shortage_strategy',
  'quorum_shortage_min_reviewers',
  'quorum_shortage_min_supervisors',
  'degraded_audit_fallback_tiers',
  'advisory_seats_enabled',
  'advisory_seat_count',
  'enabled_plugins',
  'plugin_configs',
  'role_model_bindings',
  'pool_allowed_roles',
  'pool_include_models',
  'pool_preferred_models',
  'allowed_audit_granularities',
  'allow_manual_audit_receipts',
  'gate_commands',
  'approved_verifiers',
  'protected_paths',
  'swimlanes',
  'workflow_stages',
  'scheduler_routing',
  'session_rotation_policy',
  'long_horizon_policy',
  'mode_authorization',
  'cascade_routing_policy',
  'audit_capability_policy',
  'routine_package_review_policy',
  'project_id',
  'mode',
]);

/** Normalize model_tier_overrides values under v2 while preserving model override keys. */
export function normalizeTierOverrideMapV2(raw: unknown): Record<string, CanonicalTier> {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) return {};
  const out: Record<string, CanonicalTier> = {};
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    const tier = normalizeTierV2(value);
    if (key && tier) out[key] = tier;
  }
  return out;
}

/** Normalize model_credit_multipliers keys under v2; non-finite values are dropped. */
export function normalizeTierMultiplierMapV2(raw: unknown): Record<string, number> {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) return {};
  const out: Record<string, number> = {};
  for (const [rawKey, value] of Object.entries(raw as Record<string, unknown>)) {
    if (typeof value !== 'number' || !Number.isFinite(value)) continue;
    const key = normalizeTierV2(rawKey) ?? rawKey;
    if (key) out[key] = value;
  }
  return out;
}

/** Normalize audit_role_min_tiers values under v2 while preserving role keys. */
export function normalizeRoleTierMapV2(raw: unknown): Record<string, CanonicalTier> {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) return {};
  const out: Record<string, CanonicalTier> = {};
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    const tier = normalizeTierV2(value);
    if (key && tier) out[key] = tier;
  }
  return out;
}
