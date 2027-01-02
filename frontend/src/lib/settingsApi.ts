import { ApiError, apiFetch, apiPostJson, type RegisteredProject } from './api';
import { buildAppUrl } from './routes';
import { withTierTaxonomyVersion } from './tierTaxonomy';

export type ConfigScope = 'project' | 'global';

export interface PoolModelControl {
  denied_models: string[];
  allowed_models: string[];
  default_auto_call: boolean;
}

export interface DiscoveryPool {
  pool?: string;
  runtime?: string;
  available?: boolean;
  enabled?: boolean;
  configured_enabled?: boolean;
  skipped_by_pool_gate?: boolean;
  gate_reason?: string | null;
  [key: string]: unknown;
}

export interface DiscoveryModel {
  pool?: string;
  backend_pool_id?: string;
  runtime?: string;
  model_id?: string;
  label?: string;
  origin_family?: string;
  declared_family?: string | null;
  available?: boolean;
  capability_tier?: string | null;
  tier_taxonomy_version?: number;
  model_source?: string | null;
  generation_status?: string | null;
  skipped_by_pool_gate?: boolean;
  source?: string;
  observed_model_id?: string | null;
  [key: string]: unknown;
}

export interface DiscoveryProbe {
  status?: string | null;
  error?: string | null;
  default_model?: string | null;
  probed_at?: string | null;
  duration_ms?: number | null;
  model_count?: number | null;
}

export interface ControlCenterDiscovery {
  pools?: DiscoveryPool[];
  models?: DiscoveryModel[];
  scanned_at?: string | null;
  probes?: Record<string, DiscoveryProbe>;
  pool_count?: number;
  model_count?: number;
}

export interface ActiveCooldown {
  pool?: string;
  model_id?: string;
  model?: string;
  cooldown_reason?: string | null;
  remaining_sec?: number | null;
  consecutive_failures?: number | null;
  [key: string]: unknown;
}

export interface SchedulerRoutingConfig {
  default_route?: string;
  default_preferred_pool?: string | null;
  allow_auto_failover?: boolean;
  max_concurrent_projects?: number;
}

export interface EffectiveSettingsConfig {
  project_id?: string;
  mode?: string;
  cost_balance_mode?: string;
  ranking_preference?: string;
  quorum_min_reviewers?: number;
  quorum_min_supervisors?: number;
  audit_role_min_tiers?: Record<string, string>;
  audit_quorum_shortage_strategy?: string;
  degraded_audit_fallback_tiers?: string[];
  advisory_seats_enabled?: boolean;
  advisory_seat_count?: number;
  advisory_paid_cost_cap_ratio?: number;
  require_plan_review?: boolean;
  s1_review_mode?: string;
  plan_cross_review_mode?: string;
  cost_tolerance_ratio?: number;
  probe_budget_per_dispatch?: number;
  watchdog_idle_timeout_sec?: number;
  watchdog_wall_timeout_sec?: number;
  scheduler_routing?: SchedulerRoutingConfig;
  pool_gates?: Record<string, boolean | { enabled?: boolean; reason?: string | null }>;
  pool_usage_weights?: Record<string, number>;
  pool_concurrency_limits?: Record<string, number>;
  pool_allowed_roles?: Record<string, string[]>;
  pool_model_controls?: Record<string, Partial<PoolModelControl>>;
  model_tier_overrides?: Record<string, string>;
  model_credit_multipliers?: Record<string, number>;
  allowed_import_roots?: string[];
  allowed_remote_hosts?: string[];
  default_pool_enabled?: boolean;
  enforce_pool_gates?: boolean;
  tier_taxonomy_version?: number;
  [key: string]: unknown;
}

export interface ControlCenterSummary {
  schema?: string;
  project_id?: string;
  viewer?: boolean;
  redacted?: boolean;
  viewer_redacted?: boolean;
  effective_config?: EffectiveSettingsConfig;
  effective_pool_model_controls?: Record<string, PoolModelControl>;
  pool_model_controls_provenance?: Record<string, string>;
  provenance?: Record<string, unknown>;
  project_sha256?: string | null;
  global_sha256?: string | null;
  discovery?: ControlCenterDiscovery;
  active_cooldowns?: ActiveCooldown[];
  active_cooldown_count?: number;
  projects?: RegisteredProject[];
  [key: string]: unknown;
}

export interface ConfigChangedField {
  field: string;
  old_value?: unknown;
  new_value?: unknown;
  old_source?: string | null;
  new_source?: string | null;
}

export interface AllocationPreview {
  ok?: boolean;
  allocation?: Record<string, unknown> | null;
  hold_reason?: string | null;
  quota_status?: string | null;
}

export interface ConfigPreviewResponse {
  ok?: boolean;
  target_scope?: string;
  target_path?: string;
  base_sha256?: string | null;
  base_effective_digest?: string | null;
  changed_fields?: ConfigChangedField[];
  next_effective?: EffectiveSettingsConfig;
  next_effective_digest?: string | null;
  allocation_preview?: AllocationPreview | null;
  governance_warnings?: string[];
  governance_policy_digest_changed?: boolean;
  control_conflicts?: unknown[];
  config_alignment_preview?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface ConfigApplyResponse {
  applied?: boolean;
  target_scope?: string;
  target_path?: string;
  previous_sha256?: string | null;
  applied_sha256?: string | null;
  changed_fields?: ConfigChangedField[];
  effective_config?: {
    effective?: EffectiveSettingsConfig;
    provenance?: Record<string, unknown>;
    effective_digest?: string | null;
    project_sha256?: string | null;
    global_sha256?: string | null;
    [key: string]: unknown;
  };
  matrix_sync?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface DiscoverScanResponse {
  ok?: boolean;
  scanned_at?: string;
  pool_root?: string;
  pools?: DiscoveryPool[];
  models?: DiscoveryModel[];
  probes?: Record<string, DiscoveryProbe>;
  matrix_sync?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ClearCooldownResponse {
  ok?: boolean;
  cleared?: number;
  pool?: string;
  model?: string;
  active_cooldowns?: ActiveCooldown[];
  [key: string]: unknown;
}

export interface SchedulerIsolation {
  isolation_id?: string | null;
  attempt_id?: string | null;
  isolation_revision?: number | null;
  reason?: string | null;
  unknown_pool_occupancy?: boolean | null;
  [key: string]: unknown;
}

export interface SchedulerProjectRow {
  project_id?: string;
  execution_mode?: string;
  active_isolation?: SchedulerIsolation | null;
  worktree_isolated?: boolean;
  [key: string]: unknown;
}

export interface SchedulerRoutingResponse {
  schema?: string;
  project_id?: string;
  viewer_redacted?: boolean;
  scheduler_routing?: SchedulerRoutingConfig;
  allowed_routes?: string[];
  projects?: SchedulerProjectRow[];
  projects_summary?: SchedulerProjectRow[];
  pending_counts?: Record<string, number>;
  executor_inspection?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface SchedulerIsolationClearPayload {
  project_id: string;
  isolation_id: string;
  attempt_id: string;
  expected_revision: number;
  idempotency_key: string;
  reason: string;
}

export interface SquadPresetItem {
  preset_id?: string;
  label?: string;
  summary?: string;
  patch?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface PresetsResponse {
  ok?: boolean;
  project_id?: string;
  active_preset?: string;
  presets?: SquadPresetItem[];
  current_mode?: string | null;
  quorum?: { reviewers?: number | null; supervisors?: number | null };
  require_plan_review?: boolean;
  read_only?: boolean;
  redacted?: boolean;
  [key: string]: unknown;
}

export interface PresetFieldDiff {
  field?: string;
  before?: unknown;
  after?: unknown;
}

export interface QuorumFeasibility {
  status?: string;
  feasible?: boolean;
  reason?: string | null;
  [key: string]: unknown;
}

export interface PresetPreviewResponse {
  ok?: boolean;
  project_id?: string;
  preset_id?: string;
  active_preset?: string;
  field_diffs?: PresetFieldDiff[];
  requires_owner_elevation?: boolean;
  requires_governance_confirmation?: boolean;
  governance_downgrade_fields?: string[];
  mode_elevated?: boolean;
  quorum_feasibility?: QuorumFeasibility;
  expected_sha256?: string | null;
  expected_effective_digest?: string | null;
  next_effective_digest?: string | null;
  [key: string]: unknown;
}

export interface PresetApplyResponse {
  ok?: boolean;
  applied?: boolean;
  project_id?: string;
  preset_id?: string;
  active_preset?: string;
  applied_sha256?: string | null;
  effective_digest?: string | null;
  quorum_feasibility?: QuorumFeasibility;
  infeasible_quorum_acknowledged?: boolean;
  [key: string]: unknown;
}

export interface PresetApplyPayload {
  preset_id: string;
  expected_sha256: string | null;
  expected_effective_digest: string;
  confirm_governance_change?: boolean;
  acknowledge_infeasible_quorum?: boolean;
  project_id?: string;
}

export function fetchControlCenterSummary(
  projectId?: string,
  signal?: AbortSignal,
): Promise<ControlCenterSummary> {
  return apiFetch<ControlCenterSummary>(
    buildAppUrl('/api/v1/control-center/summary', { project: projectId }),
    { signal },
  );
}

export function previewConfigPatch(
  targetScope: ConfigScope,
  patch: Record<string, unknown>,
  projectId?: string,
): Promise<ConfigPreviewResponse> {
  return apiPostJson<ConfigPreviewResponse>(
    buildAppUrl('/api/v1/config/preview', { project: projectId }),
    {
      target_scope: targetScope,
      patch: withTierTaxonomyVersion(patch),
      project_id: projectId,
    },
  );
}

export function applyConfigPatch(
  targetScope: ConfigScope,
  patch: Record<string, unknown>,
  expectedSha256: string | null,
  projectId?: string,
): Promise<ConfigApplyResponse> {
  return apiPostJson<ConfigApplyResponse>(
    buildAppUrl('/api/v1/config/apply', { project: projectId }),
    {
      target_scope: targetScope,
      patch: withTierTaxonomyVersion(patch),
      expected_sha256: expectedSha256,
      project_id: projectId,
    },
  );
}

export function triggerDiscoveryScan(projectId?: string): Promise<DiscoverScanResponse> {
  return apiPostJson<DiscoverScanResponse>(
    buildAppUrl('/api/v1/discover/scan', { project: projectId }),
    { project_id: projectId },
  );
}

export function clearPoolCooldown(
  pool: string,
  model: string,
  projectId?: string,
): Promise<ClearCooldownResponse> {
  return apiPostJson<ClearCooldownResponse>(
    buildAppUrl('/api/v1/control-center/cooldown/clear', { project: projectId }),
    { pool, model, project_id: projectId },
  );
}

export function fetchSchedulerRouting(
  projectId?: string,
  signal?: AbortSignal,
): Promise<SchedulerRoutingResponse> {
  return apiFetch<SchedulerRoutingResponse>(
    buildAppUrl('/api/v1/scheduler/routing', { project: projectId }),
    { signal },
  );
}

export function clearSchedulerIsolation(
  payload: SchedulerIsolationClearPayload,
): Promise<Record<string, unknown>> {
  return apiPostJson<Record<string, unknown>>(
    buildAppUrl('/api/v1/scheduler/isolation/clear', { project: payload.project_id }),
    payload,
  );
}

export function fetchPresets(projectId?: string, signal?: AbortSignal): Promise<PresetsResponse> {
  return apiFetch<PresetsResponse>(
    buildAppUrl('/api/v1/presets', { project: projectId }),
    { signal },
  );
}

export function previewPreset(
  presetId: string,
  projectId?: string,
): Promise<PresetPreviewResponse> {
  return apiPostJson<PresetPreviewResponse>(
    buildAppUrl('/api/v1/presets/preview', { project: projectId }),
    { preset_id: presetId, project_id: projectId },
  );
}

export function applyPreset(payload: PresetApplyPayload): Promise<PresetApplyResponse> {
  return apiPostJson<PresetApplyResponse>(
    buildAppUrl('/api/v1/presets/apply', { project: payload.project_id }),
    payload,
  );
}

/** Convert an unknown thrown value (including ApiError) to a compact user-facing message. */
export function describeApiError(error: unknown): string {
  if (error instanceof ApiError) {
    const suffix = error.code && !error.message.includes(error.code) ? `（${error.code}）` : '';
    return `${error.message}${suffix}`;
  }
  if (error instanceof Error) return error.message;
  return '未知错误';
}
