export interface RegisteredProject {
  project_id: string;
  target_root?: string;
  label?: string;
  display_name?: string;
  [key: string]: unknown;
}

export interface ProjectsResponse {
  projects: RegisteredProject[];
}

export interface PoolItem {
  backend_pool_id: string;
  allowed?: boolean;
  gate_status?: string;
  reason?: string;
  configured_enabled?: boolean | null;
  usage_weight?: number;
  concurrency_limit?: number;
  quota_exhausted?: boolean;
  partial_quota_exhausted?: boolean;
  exhausted_models?: string[];
  [key: string]: unknown;
}

export interface SafetyAlert {
  alert_id?: string;
  alert_type?: string;
  severity?: string;
  title?: string;
  message?: string;
  summary?: string;
  detail?: string;
  hideable?: boolean;
  [key: string]: unknown;
}

export interface SchedulerSafety {
  awaiting_approval?: string[];
  worktree_isolated?: boolean;
  active_isolation?: unknown;
  blocked_errors?: string[];
  [key: string]: unknown;
}

export interface MobileSyncSummary {
  paired_devices_total?: number;
  active_paired_devices?: number;
  open_help_count?: number;
  open_help_requests?: unknown[];
  [key: string]: unknown;
}

export interface GcHealth {
  metrics_status?: string;
  resumable_count?: number | null;
  gc_candidate_count?: number | null;
  reclaimable_bytes?: number | null;
  bloat_warning?: boolean | string | null;
  fast_mode?: boolean;
  deep_scan_skipped?: boolean;
  resumable_items?: unknown[];
  [key: string]: unknown;
}

export interface SimpleModeView {
  ui_mode?: string;
  alerts_state?: string;
  safety_alerts?: SafetyAlert[];
  safety_alert_counts?: Record<string, number>;
  needs_me?: unknown[];
  in_progress?: unknown[];
  recent_results?: unknown[];
  [key: string]: unknown;
}

export interface EffectiveConfig {
  project_id?: string;
  cost_balance_mode?: string;
  public_prior_path?: string;
  require_plan_review?: boolean;
  plugins?: unknown;
  enabled_plugins?: unknown[];
  [key: string]: unknown;
}

export interface ConfigView {
  effective?: EffectiveConfig;
  [key: string]: unknown;
}

export interface RedactedPoolsSummary {
  pool_count?: number;
  allowed_count?: number;
  blocked_count?: number;
  quota_exhausted_count?: number;
  status?: string;
  [key: string]: unknown;
}

export interface DashboardSnapshot {
  schema?: string;
  project_id?: string;
  redacted?: boolean;
  config_view?: ConfigView;
  pools?: PoolItem[] | RedactedPoolsSummary;
  candidates?: unknown[];
  mobile_sync?: MobileSyncSummary;
  simple_mode_view?: SimpleModeView;
  scheduler_safety?: SchedulerSafety;
  roster_drift_alerts?: unknown;
  gc_health?: GcHealth;
  runtime_lifecycle?: Record<string, unknown>;
  dev_execution_telemetry?: Record<string, unknown>;
  cost_summary?: Record<string, unknown>;
  token_summary?: Record<string, unknown>;
  pool_quotas?: Record<string, unknown>;
  swimlane_topology?: Record<string, unknown>;
  roadmap_projection?: Record<string, unknown>;
  slice_task_summary?: Record<string, unknown>;
  active_cooldowns?: unknown[];
  snapshot_revision_digest?: string;
  [key: string]: unknown;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body?: Record<string, unknown>;

  constructor(status: number, code: string, message: string, body?: Record<string, unknown>) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

const DEFAULT_MESSAGES: Record<number, string> = {
  401: '未授权，请重新验证身份',
  403: '只读视图，无写入权限',
  409: '状态冲突，请刷新后重试',
};

function readSessionToken(): string {
  const meta = document.querySelector('meta[name="coop-session-token"]');
  return meta?.getAttribute('content') ?? '';
}

function readDeviceToken(): string {
  try {
    return window.localStorage.getItem('synodx_device_token') ?? '';
  } catch {
    return '';
  }
}

async function parseErrorBody(
  response: Response,
): Promise<{ code: string; message: string; body?: Record<string, unknown> }> {
  let code = `http_${response.status}`;
  let message = DEFAULT_MESSAGES[response.status] ?? `请求失败（${response.status}）`;
  let body: Record<string, unknown> | undefined;
  try {
    const parsed = (await response.json()) as unknown;
    if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
      body = parsed as Record<string, unknown>;
      const nested = body.error;
      if (nested !== null && typeof nested === 'object' && !Array.isArray(nested)) {
        const envelope = nested as Record<string, unknown>;
        if (typeof envelope.code === 'string' && envelope.code) code = envelope.code;
        if (typeof envelope.message === 'string' && envelope.message) message = envelope.message;
      } else {
        if (typeof body.code === 'string' && body.code) code = body.code;
        else if (typeof body.error === 'string' && body.error) code = body.error;
        if (typeof body.message === 'string' && body.message) message = body.message;
      }
    }
  } catch {
    // Non-JSON error body; keep the structured status message.
  }
  return { code, message, body };
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  const sessionToken = readSessionToken();
  const deviceToken = readDeviceToken();
  if (sessionToken) headers.set('X-Synodx-Session-Token', sessionToken);
  else if (deviceToken) headers.set('Authorization', `Bearer ${deviceToken}`);

  const response = await fetch(path, { ...init, headers });
  if (!response.ok) {
    const { code, message, body } = await parseErrorBody(response);
    throw new ApiError(response.status, code, message, body);
  }
  if (response.status === 204) return {} as T;
  try {
    return (await response.json()) as T;
  } catch {
    throw new ApiError(response.status, 'invalid_json', '响应格式无效');
  }
}

export function apiPostJson<T>(path: string, payload: unknown, signal?: AbortSignal): Promise<T> {
  return apiFetch<T>(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  });
}

export async function fetchProjects(): Promise<ProjectsResponse> {
  const data = await apiFetch<{
    projects?: RegisteredProject[];
    data?: { projects?: RegisteredProject[] };
  } | null>('/api/v1/projects');
  const list = Array.isArray(data?.projects) ? data.projects : (Array.isArray(data?.data?.projects) ? data.data.projects : []);
  return { projects: list };
}

export async function fetchSnapshot(projectId?: string): Promise<DashboardSnapshot> {
  const path = projectId
    ? `/api/v1/snapshot?project=${encodeURIComponent(projectId)}`
    : '/api/v1/snapshot';
  return apiFetch<DashboardSnapshot>(path);
}
