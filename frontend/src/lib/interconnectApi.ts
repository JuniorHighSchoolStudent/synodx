import { ApiError, apiFetch, apiPostJson } from './api';
import { buildAppUrl } from './routes';

export interface PluginRow {
  plugin_id: string;
  state?: string;
  active?: boolean;
  spec_count?: number;
  task_count?: number;
  truncated?: boolean;
  skipped_unsafe?: number;
  version?: string | null;
  etag?: string | null;
  indexed_files?: Array<{ path?: string; kind?: string; [key: string]: unknown }>;
  [key: string]: unknown;
}

export interface TrellisSpecRecord {
  path?: string;
  sha256?: string;
  size_bytes?: number;
  [key: string]: unknown;
}

export interface TrellisTaskRecord {
  task_name?: string;
  has_prd?: boolean;
  has_implement_jsonl?: boolean;
  [key: string]: unknown;
}

export interface TrellisDiagnostic {
  code?: string;
  path?: string;
  line?: number;
  [key: string]: unknown;
}

export interface TrellisIndex {
  plugin_id?: string;
  state?: string;
  active?: boolean;
  specs?: TrellisSpecRecord[];
  tasks?: TrellisTaskRecord[];
  truncated?: boolean;
  skipped_unsafe?: number;
  diagnostics?: TrellisDiagnostic[];
  task_files?: Array<{ path?: string; [key: string]: unknown }>;
  [key: string]: unknown;
}

export interface PluginsViewResponse {
  schema?: string;
  project_id?: string;
  role?: string;
  viewer?: boolean;
  redacted?: boolean;
  project_sha256?: string | null;
  enabled_plugins?: string[];
  project_enabled_plugins?: string[];
  plugins?: PluginRow[];
  trellis_index?: TrellisIndex;
  [key: string]: unknown;
}

export interface PluginTogglePayload {
  plugin_id: string;
  enabled: boolean;
  expected_sha256: string | null;
  project_id?: string;
}

export interface PluginToggleResponse {
  ok?: boolean;
  project_id?: string;
  plugin_id?: string;
  enabled?: boolean;
  applied_sha256?: string | null;
  enabled_plugins?: string[];
  [key: string]: unknown;
}

export interface ProjectInspection {
  schema?: string;
  project_id?: string;
  target_root?: string;
  is_git_repo?: boolean;
  git_branch?: string | null;
  git_head?: string | null;
  detected_ecosystems?: string[];
  recommended_gate_commands?: string[][];
  detected_docs?: Array<{ path?: string; sha256?: string }>;
  protected_paths?: string[];
  already_onboarded?: boolean;
  existing_config_path?: string | null;
  ownership_conflict?: boolean;
  ownership_conflict_reasons?: string[];
  allowed_root_scope?: string;
  zero_intrusion_eligible?: boolean;
  non_git_state_boundary?: string | null;
  [key: string]: unknown;
}

export interface ProjectInspectResponse extends ProjectInspection {
  ok?: boolean;
  inspection?: ProjectInspection;
}

export interface ProjectOnboardReceipt {
  project_id?: string;
  mode?: string;
  target_root?: string;
  onboarding_status?: string;
  zero_tracked_tree_pollution?: boolean;
  [key: string]: unknown;
}

export interface ProjectOnboardResponse {
  ok?: boolean;
  onboard?: ProjectOnboardReceipt;
  projects?: unknown[];
  [key: string]: unknown;
}

export interface RemoteImportPayload {
  repo_url: string;
  dest_parent: string;
  dest_name?: string;
}

export interface RemoteImportResponse {
  ok?: boolean;
  import?: Record<string, unknown>;
  projects?: unknown[];
  project_id?: string;
  target_root?: string;
  onboarding_status?: string;
  [key: string]: unknown;
}

export interface PairedDevice {
  device_id: string;
  device_label?: string;
  role?: string;
  paired_at?: number | null;
  revoked?: boolean;
  revoked_at?: number | null;
  has_pubkey?: boolean;
  [key: string]: unknown;
}

export interface DevicesResponse {
  devices?: PairedDevice[];
}

export type PairRole = 'viewer' | 'operator' | 'owner';

export interface PairChallengePayload {
  role: PairRole;
  ttl_sec?: number;
  endpoint_url?: string;
}

export interface PairChallengeResponse {
  challenge_id?: string;
  one_time_code?: string;
  role?: string;
  endpoint_url?: string;
  expires_at?: number | null;
  ttl_sec?: number | null;
  qr_payload?: string;
  scan_url?: string;
  qr_svg?: string;
  [key: string]: unknown;
}

export interface TunnelProviderInfo {
  id?: string;
  available?: boolean;
  binary?: string | null;
  phone_app_required?: boolean;
  https_ready?: boolean;
  [key: string]: unknown;
}

export interface TunnelPrefs {
  provider?: string;
  public_base_url?: string;
  ssh_target?: string;
  remote_port?: number;
  ssh_port?: number;
  remote_bind_host?: string;
  docker_nginx?: boolean;
  [key: string]: unknown;
}

export interface TunnelStatusResponse {
  active?: boolean;
  provider?: string | null;
  public_url?: string | null;
  pid?: number | null;
  local_port?: number | null;
  providers?: TunnelProviderInfo[];
  saved_prefs?: TunnelPrefs;
  ok?: boolean;
  stopped?: boolean;
  [key: string]: unknown;
}

export interface NginxSnippetResponse {
  public_base_url?: string;
  remote_port?: number;
  docker_nginx?: boolean;
  remote_bind_host?: string;
  nginx_conf?: string;
  ssh_command_preview?: string;
  docker_compose_note?: string;
  [key: string]: unknown;
}

export type AnalyticsScope = 'project' | 'all';

export interface AnalyticsSummary {
  task_total?: number;
  succeeded?: number;
  failed?: number;
  in_progress?: number;
  paused?: number;
  cancelled?: number;
  model_call_count?: number;
  excluded_non_model_count?: number;
  [key: string]: unknown;
}

export interface AnalyticsBlockReason {
  reason_code?: string;
  count?: number;
  [key: string]: unknown;
}

export interface AnalyticsEfficiency {
  first_pass_rate?: number | null;
  avg_rework_rounds?: number | null;
  audit_block_rate?: number | null;
  top_block_reasons?: AnalyticsBlockReason[];
  [key: string]: unknown;
}

export interface LatencyBucket {
  sample_count?: number;
  p50_ms?: number | null;
  p95_ms?: number | null;
  avg_ms?: number | null;
}

export interface StageLatency {
  end_to_end?: LatencyBucket;
  by_stage?: Record<string, LatencyBucket>;
}

export interface CostAndTokens {
  model_call_count?: number;
  priced_count?: number;
  free_tier_count?: number;
  total_tokens_unsplit_count?: number;
  unknown_count?: number;
  cost_source?: string | null;
  known_total_tokens_subtotal?: number | null;
  total_tokens_covered_count?: number;
  total_tokens_coverage_ratio?: number | null;
  token_covered_count?: number;
  token_coverage_ratio?: number | null;
  cost_covered_count?: number;
  cost_coverage_ratio?: number | null;
  partial?: boolean;
  estimated_cost_usd?: number | null;
  usage_source?: string | null;
  [key: string]: unknown;
}

export interface AnalyticsPoolRow {
  pool_id?: string;
  call_count?: number;
  succeeded_count?: number;
  failed_count?: number;
  success_rate?: number | null;
  [key: string]: unknown;
}

export interface AnalyticsProjectRow {
  project_id?: string;
  task_total?: number;
  succeeded?: number;
  failed?: number;
  model_call_count?: number;
  known_total_tokens_subtotal?: number | null;
  total_tokens_covered_count?: number;
  total_tokens_coverage_ratio?: number | null;
  estimated_cost_usd?: number | null;
  cost_source?: string | null;
  partial?: boolean;
  [key: string]: unknown;
}

export interface AnalyticsEmptyState {
  code?: string;
  title?: string;
  hint?: string;
  action?: string;
  [key: string]: unknown;
}

export interface AnalyticsDegradedProject {
  project_id?: string;
  reason_code?: string;
  [key: string]: unknown;
}

export interface UnifiedAnalyticsData {
  schema?: string;
  scope?: string;
  project_ids?: string[];
  window_days?: number;
  viewer_redacted?: boolean;
  summary?: AnalyticsSummary;
  efficiency?: AnalyticsEfficiency;
  stage_latency?: StageLatency;
  cost_and_tokens?: CostAndTokens;
  by_project?: AnalyticsProjectRow[];
  daily_trends?: Array<Record<string, unknown>>;
  by_pool?: AnalyticsPoolRow[];
  degraded_projects?: AnalyticsDegradedProject[];
  empty_state?: AnalyticsEmptyState | null;
  [key: string]: unknown;
}

interface UnifiedAnalyticsEnvelope extends Partial<UnifiedAnalyticsData> {
  data?: UnifiedAnalyticsData;
  empty_state?: AnalyticsEmptyState | null;
}

export interface CostReportSummary {
  total_calls?: number;
  exec_calls?: number;
  audit_calls?: number;
  free_calls?: number;
  paid_calls?: number;
  unknown_cost_calls?: number;
  free_call_ratio?: number | null;
  tokens?: number | null;
  token_covered_count?: number;
  token_coverage_ratio?: number | null;
  total_cost_usd?: number | null;
  cost_coverage_ratio?: number | null;
  cost_source?: string | null;
  usage_source?: string | null;
  known_count?: number;
  total_count?: number;
  [key: string]: unknown;
}

export interface CostReportSeatRow {
  pool?: string;
  model?: string;
  role?: string;
  calls?: number;
  ok_rate?: number | null;
  avg_duration_ms?: number | null;
  tokens?: number | null;
  cost_usd?: number | null;
  [key: string]: unknown;
}

export interface CostReportResponse {
  schema?: string;
  generated_at?: number | null;
  project_id?: string;
  window_days?: number;
  record_count?: number;
  source_kind?: string;
  cost_summary?: CostReportSummary;
  by_seat?: CostReportSeatRow[];
  config?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface GcPlanResponse {
  schema?: string;
  ok?: boolean;
  project_id?: string;
  dry_run?: boolean;
  plan_id?: string;
  plan_digest?: string;
  resumable_items?: unknown[];
  gc_candidates?: unknown[];
  gc_candidate_items?: unknown[];
  reclaimable_bytes?: number | null;
  targets?: unknown[];
  policy?: Record<string, unknown>;
  runtime_health?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface GcApplyResponse {
  ok?: boolean;
  plan_id?: string;
  plan_digest?: string;
  receipt?: Record<string, unknown>;
  deleted_count?: number;
  skipped_count?: number;
  failed_count?: number;
  freed_bytes?: number | null;
  [key: string]: unknown;
}

export interface DocsAuditGateResult {
  ok?: boolean;
  aligned?: boolean;
  skipped_by_soft_plugin?: boolean;
  [key: string]: unknown;
}

export interface DocsAuditResponse {
  aligned?: boolean;
  skipped_by_soft_plugin?: boolean;
  plugin_id?: string;
  architecture?: DocsAuditGateResult;
  links_and_assets?: DocsAuditGateResult;
  cli_doc_coverage?: DocsAuditGateResult;
  roadmap_slice_table?: DocsAuditGateResult;
  code_doc_bindings?: DocsAuditGateResult | null;
  doc_hygiene?: DocsAuditGateResult | null;
  code_governance_gate?: DocsAuditGateResult;
  [key: string]: unknown;
}

export interface BootstrapTrialSummary {
  trial_id?: string;
  status?: string;
  samples_used?: number;
  max_samples?: number;
  regressions?: number;
  [key: string]: unknown;
}

export interface BootstrapSummary {
  observation_count?: number;
  observations?: number;
  total_observations?: number;
  lesson_counts?: Record<string, number>;
  lessons_by_state?: Record<string, number>;
  lesson_total?: number;
  holdout_eval_count?: number;
  holdout_promoted_count?: number;
  holdout_pass_rate?: number | null;
  ingested_evidence_digest?: string | null;
  consumed_evidence_digest?: string | null;
  has_pending_evidence?: boolean;
  active_trial_id?: string | null;
  active_trial?: BootstrapTrialSummary | null;
  trials?: BootstrapTrialSummary[];
  trial_count?: number;
  [key: string]: unknown;
}

export interface BootstrapHubJob {
  job_kind?: string;
  should_run?: boolean;
  reason?: string | null;
  [key: string]: unknown;
}

export interface BootstrapEvalPayload {
  schema?: string;
  status?: string;
  ledger_corrupt?: boolean;
  summary?: BootstrapSummary;
  hub_job?: BootstrapHubJob;
  lessons?: Array<Record<string, unknown>>;
  observation_count?: number;
  lesson_counts?: Record<string, number>;
  holdout_eval_count?: number;
  promoted_eval_count?: number;
  has_pending_evidence?: boolean;
  active_trial_status?: string;
  active_trial_samples_used?: number | null;
  active_trial_max_samples?: number | null;
  redacted?: boolean;
  [key: string]: unknown;
}

export interface BootstrapStatusResponse {
  ok?: boolean;
  status?: string;
  project_id?: string;
  bootstrap_eval?: BootstrapEvalPayload;
  trellis_context?: Record<string, unknown>;
  viewer?: boolean;
  redacted?: boolean;
  [key: string]: unknown;
}

export interface BootstrapIngestResponse {
  ok?: boolean;
  project_id?: string;
  schema?: string;
  added?: number;
  skipped_duplicates?: number;
  total_observations?: number;
  observed_candidates?: number;
  bootstrap_lessons_upserted?: number;
  [key: string]: unknown;
}

export interface BootstrapRollbackResponse {
  ok?: boolean;
  project_id?: string;
  trial_id?: string | null;
  status?: string | null;
  [key: string]: unknown;
}

export function isAbortError(error: unknown): boolean {
  if (error instanceof ApiError) return false;
  if (error instanceof DOMException && error.name === 'AbortError') return true;
  return error instanceof Error && error.name === 'AbortError';
}

export function fetchPluginsView(
  projectId?: string,
  signal?: AbortSignal,
): Promise<PluginsViewResponse> {
  return apiFetch<PluginsViewResponse>(
    buildAppUrl('/api/v1/plugins', { project: projectId }),
    { signal },
  );
}

export function togglePlugin(payload: PluginTogglePayload): Promise<PluginToggleResponse> {
  return apiPostJson<PluginToggleResponse>(
    buildAppUrl('/api/v1/plugins/toggle', { project: payload.project_id }),
    payload,
  );
}

export function inspectProjectPath(targetRoot: string): Promise<ProjectInspectResponse> {
  return apiPostJson<ProjectInspectResponse>(
    buildAppUrl('/api/v1/projects/inspect'),
    { target_root: targetRoot },
  );
}

export function onboardProjectPath(targetRoot: string): Promise<ProjectOnboardResponse> {
  return apiPostJson<ProjectOnboardResponse>(
    buildAppUrl('/api/v1/projects/onboard'),
    { target_root: targetRoot, mode: 'observe' },
  );
}

export function importRemoteProject(payload: RemoteImportPayload): Promise<RemoteImportResponse> {
  return apiPostJson<RemoteImportResponse>(
    buildAppUrl('/api/v1/projects/import-remote'),
    payload,
  );
}

export function fetchPairedDevices(signal?: AbortSignal): Promise<DevicesResponse> {
  return apiFetch<DevicesResponse>(buildAppUrl('/api/v1/devices'), { signal });
}

export function createPairChallenge(
  payload: PairChallengePayload,
): Promise<PairChallengeResponse> {
  return apiPostJson<PairChallengeResponse>(
    buildAppUrl('/api/v1/pair/challenge'),
    payload,
  );
}

export function revokePairedDevice(deviceId: string): Promise<PairedDevice> {
  return apiPostJson<PairedDevice>(
    buildAppUrl('/api/v1/devices/revoke'),
    { device_id: deviceId },
  );
}

export function fetchTunnelStatus(signal?: AbortSignal): Promise<TunnelStatusResponse> {
  return apiFetch<TunnelStatusResponse>(buildAppUrl('/api/v1/tunnel/status'), { signal });
}

export function saveTunnelPrefs(
  prefs: Record<string, unknown>,
): Promise<{ ok?: boolean; saved_prefs?: TunnelPrefs }> {
  return apiPostJson<{ ok?: boolean; saved_prefs?: TunnelPrefs }>(
    buildAppUrl('/api/v1/tunnel/prefs'),
    prefs,
  );
}

export function startTunnel(payload: Record<string, unknown>): Promise<TunnelStatusResponse> {
  return apiPostJson<TunnelStatusResponse>(
    buildAppUrl('/api/v1/tunnel/start'),
    payload,
  );
}

export function stopTunnel(): Promise<TunnelStatusResponse> {
  return apiPostJson<TunnelStatusResponse>(
    buildAppUrl('/api/v1/tunnel/stop'),
    {},
  );
}

export function generateNginxSnippet(
  payload: Record<string, unknown>,
): Promise<NginxSnippetResponse> {
  return apiPostJson<NginxSnippetResponse>(
    buildAppUrl('/api/v1/tunnel/nginx-snippet'),
    payload,
  );
}

export async function fetchUnifiedAnalytics(
  params: { projectId?: string; scope: AnalyticsScope; windowDays: number },
  signal?: AbortSignal,
): Promise<UnifiedAnalyticsData> {
  const query: Record<string, string | undefined> = {
    format: 'unified',
    scope: params.scope,
    window_days: String(params.windowDays),
  };
  if (params.scope === 'project' && params.projectId) {
    query.project = params.projectId;
  }
  const envelope = await apiFetch<UnifiedAnalyticsEnvelope>(
    buildAppUrl('/api/v1/analytics', query),
    { signal },
  );
  const data = envelope.data && typeof envelope.data === 'object'
    ? envelope.data
    : (envelope as UnifiedAnalyticsData);
  if (data.empty_state === undefined && envelope.empty_state !== undefined) {
    return { ...data, empty_state: envelope.empty_state };
  }
  return data;
}

export function fetchCostReport(
  projectId?: string,
  days = 30,
  signal?: AbortSignal,
): Promise<CostReportResponse> {
  return apiFetch<CostReportResponse>(
    buildAppUrl('/api/v1/control-center/cost-report', {
      project: projectId,
      window_days: String(days),
    }),
    { signal },
  );
}

export function runGcPlan(projectId?: string): Promise<GcPlanResponse> {
  return apiPostJson<GcPlanResponse>(
    buildAppUrl('/api/v1/gc/plan', { project: projectId }),
    { project_id: projectId },
  );
}

export function runGcApply(planDigest: string, projectId?: string): Promise<GcApplyResponse> {
  return apiPostJson<GcApplyResponse>(
    buildAppUrl('/api/v1/gc/apply', { project: projectId }),
    { plan_digest: planDigest, project_id: projectId },
  );
}

export function fetchBootstrapStatus(
  projectId?: string,
  signal?: AbortSignal,
): Promise<BootstrapStatusResponse> {
  return apiFetch<BootstrapStatusResponse>(
    buildAppUrl('/api/v1/bootstrap/status', { project: projectId }),
    { signal },
  );
}

export function runBootstrapIngest(projectId?: string): Promise<BootstrapIngestResponse> {
  return apiPostJson<BootstrapIngestResponse>(
    buildAppUrl('/api/v1/bootstrap/ingest', { project: projectId }),
    { project_id: projectId },
  );
}

export function runBootstrapRollback(
  trialId: string,
  reason: string,
  projectId?: string,
): Promise<BootstrapRollbackResponse> {
  return apiPostJson<BootstrapRollbackResponse>(
    buildAppUrl('/api/v1/bootstrap/l2-rollback', { project: projectId }),
    { project_id: projectId, trial_id: trialId, reason },
  );
}

export function runDocsAudit(projectId?: string): Promise<DocsAuditResponse> {
  return apiPostJson<DocsAuditResponse>(
    buildAppUrl('/api/v1/docs/audit', { project: projectId }),
    { project_id: projectId },
  );
}
