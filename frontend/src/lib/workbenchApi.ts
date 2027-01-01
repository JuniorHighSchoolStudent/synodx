import { apiFetch, apiPostJson } from './api';
import { buildAppUrl } from './routes';

export type TurnMode = 'ask' | 'work';

export interface ActionInboxResponse {
  schema?: string;
  inbox_revision?: number;
  open_help_count?: number;
  resolved_help_count?: number;
  draft_lesson_count?: number;
  communication_count?: number;
  dispatch_state?: string;
  dispatch_reason?: string;
  help_requests?: Array<Record<string, unknown>>;
  draft_lessons?: Array<Record<string, unknown>>;
  communications?: Array<Record<string, unknown>>;
  git_diff?: unknown;
  [key: string]: unknown;
}

export type OwnerIntentType = 'resolve_help_request' | 'set_dispatch_control';

export interface OwnerIntentBody {
  intent_type: OwnerIntentType;
  idempotency_key: string;
  expected_revision: number;
  project_id?: string;
  payload: Record<string, unknown>;
}

export interface OwnerIntentResponse {
  applied?: boolean;
  idempotent_replay?: boolean;
  intent_type?: string;
  previous_revision?: number;
  inbox_revision?: number;
  communication_id?: string;
  draft_lesson_id?: string | null;
  dispatch_state?: string;
  [key: string]: unknown;
}

export interface HelpRequestBody {
  work_ref?: string;
  role_id?: string;
  title?: string;
  question: string;
  options?: unknown[];
  context_refs?: unknown[];
  severity?: string;
  project_id?: string;
  [key: string]: unknown;
}

export interface TaskTurnRow {
  turn_id?: string;
  status?: string;
  prompt?: string;
  mode?: string;
  help_id?: string | null;
  preferred_pool?: string | null;
  approval_digest?: string | null;
  created_at?: number | null;
  [key: string]: unknown;
}

export interface TurnsResponse {
  turns?: TaskTurnRow[];
  pending_approvals?: TaskTurnRow[];
  total_turns?: number;
  has_more?: boolean;
  bridge?: Record<string, unknown>;
  actor_id?: string | null;
  actor_verifiable?: boolean;
  redacted?: boolean;
  viewer?: boolean;
  key_lookup?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface CreateTurnBody {
  prompt: string;
  mode: TurnMode;
  help_id?: string;
  preferred_pool?: string;
  project_id?: string;
}

export interface CreateTurnResponse {
  turn?: TaskTurnRow;
  bridge?: Record<string, unknown>;
}

export interface CancelTurnResponse {
  turn?: TaskTurnRow;
}

export type ApprovalAction = 'allow_once' | 'allow_session' | 'deny';

export interface ApproveTurnBody {
  turn_id: string;
  action: ApprovalAction;
  approval_digest?: string;
  grant_ttl_sec?: number;
  grant_max_uses?: number;
  project_id?: string;
}

export interface ApproveTurnResponse {
  ok?: boolean;
  turn?: TaskTurnRow;
  [key: string]: unknown;
}

export interface DispatchSchedulerTurnBody {
  prompt: string;
  idempotency_key: string;
  expected_revision: string;
  route?: string;
  mode?: TurnMode;
  preferred_pool?: string;
  session_id?: string;
  project_id?: string;
}

export interface DispatchSchedulerTurnResponse {
  ok?: boolean;
  turn?: TaskTurnRow;
  deduplicated?: boolean;
  route?: string;
  live_revision?: string;
  [key: string]: unknown;
}

export interface ClearSchedulerIsolationBody {
  project_id: string;
  isolation_id: string;
  attempt_id: string;
  expected_revision: number;
  idempotency_key: string;
  reason: string;
}

export interface SessionGrantsResponse {
  schema?: string;
  project_id?: string;
  active_count?: number;
  grants?: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

export interface RevokeSessionGrantResponse {
  ok?: boolean;
  grant?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface VoiceIntakeBody {
  raw_transcript: string;
  source?: string;
  locale?: string;
  submit_as_help_request?: boolean;
  dispatch_turn?: boolean;
  mode?: TurnMode;
  preferred_pool?: string;
  title?: string;
  project_id?: string;
}

export interface VoiceIntakeRecord {
  intake_id?: string;
  created_at?: string;
  source?: string;
  raw_transcript?: string;
  cleaned_text?: string;
  help_request?: Record<string, unknown>;
  turn?: TaskTurnRow;
  [key: string]: unknown;
}

export interface VoiceIntakesResponse {
  intakes?: VoiceIntakeRecord[];
  [key: string]: unknown;
}

export interface SessionsListResponse {
  sessions?: Array<Record<string, unknown>>;
  total?: number;
  bucket_counts?: Record<string, number>;
  buckets?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface SessionDetailResponse {
  session_id?: string;
  lifecycle_bucket?: string;
  content_redacted?: boolean;
  messages?: unknown[];
  turns?: unknown[];
  grants?: unknown[];
  lease?: Record<string, unknown> | null;
  semantic_checkpoint?: Record<string, unknown> | null;
  rotation_lineage?: Record<string, unknown> | null;
  rotation_decision?: Record<string, unknown> | null;
  caller_role?: string;
  is_owner?: boolean;
  [key: string]: unknown;
}

export interface ContinueSessionBody {
  session_id: string;
  idempotency_key: string;
  expected_head: string;
  prompt_summary?: string;
  project_id?: string;
}

export interface RotateSessionBody {
  session_id: string;
  anchor_id: string;
  checkpoint_id: string;
  expected_head: string;
  rotation_id?: string;
  project_id?: string;
  [key: string]: unknown;
}

export interface RecoverSessionRotationBody {
  rotation_id: string;
  expected_old_session_id?: string;
  project_id?: string;
}

export interface SessionActionResponse {
  ok?: boolean;
  [key: string]: unknown;
}

export interface SchedulerRoutingProjectRow {
  project_id?: string;
  live_revision?: string | null;
  revision_status?: string;
  worktree_isolated?: boolean;
  [key: string]: unknown;
}

export interface SchedulerRoutingResponse {
  schema?: string;
  project_id?: string;
  viewer_redacted?: boolean;
  actor_id?: string | null;
  actor_verifiable?: boolean;
  scheduler_routing?: Record<string, unknown>;
  projects?: SchedulerRoutingProjectRow[];
  projects_summary?: SchedulerRoutingProjectRow[];
  pending_counts?: Record<string, number>;
  [key: string]: unknown;
}

export type SchedulerFeatureAction =
  | 'create'
  | 'bind_plan'
  | 'pause'
  | 'resume'
  | 'request_acceptance';

export interface SchedulerFeaturePlan {
  plan_id?: string;
  plan_sha256?: string;
  [key: string]: unknown;
}

export interface SchedulerFeatureSnapshot {
  task_id?: string;
  revision?: number;
  state?: string;
  feature_id?: string | null;
  plan?: SchedulerFeaturePlan | null;
  paused_from?: string | null;
  acceptance_requested?: boolean;
  [key: string]: unknown;
}

export interface SchedulerFeatureEvent {
  revision?: number;
  command_id?: string;
  action?: string;
  state?: string;
  [key: string]: unknown;
}

export interface SchedulerFeatureResponse {
  ok?: boolean;
  code?: string;
  revision?: number;
  gap?: boolean;
  events?: SchedulerFeatureEvent[];
  snapshot?: SchedulerFeatureSnapshot | null;
  state?: string;
  [key: string]: unknown;
}

export interface SchedulerFeatureCommandBody {
  project_id: string;
  task_id: string;
  command_id: string;
  expected_revision: number;
  action: SchedulerFeatureAction;
  payload: Record<string, unknown>;
  expected_actor_id: string;
}

export interface SchedulerFeatureCommandResponse {
  ok?: boolean;
  code?: string;
  revision?: number;
  state?: string;
  [key: string]: unknown;
}

export function fetchActionInbox(projectId?: string, signal?: AbortSignal): Promise<ActionInboxResponse> {
  return apiFetch<ActionInboxResponse>(
    buildAppUrl('/api/v1/inbox', { project: projectId }),
    { signal },
  );
}

export function submitOwnerIntent(
  body: OwnerIntentBody,
  projectId?: string,
): Promise<OwnerIntentResponse> {
  return apiPostJson<OwnerIntentResponse>(
    buildAppUrl('/api/v1/intents', { project: projectId ?? body.project_id }),
    body,
  );
}

export function createHelpRequest(
  body: HelpRequestBody,
  projectId?: string,
): Promise<Record<string, unknown>> {
  return apiPostJson<Record<string, unknown>>(
    buildAppUrl('/api/v1/help-requests', { project: projectId ?? body.project_id }),
    body,
  );
}

export function fetchTurns(
  projectId?: string,
  limit = 20,
  signal?: AbortSignal,
): Promise<TurnsResponse> {
  return apiFetch<TurnsResponse>(
    buildAppUrl('/api/v1/turns', { project: projectId, limit: String(limit) }),
    { signal },
  );
}

export function createTurn(body: CreateTurnBody, projectId?: string): Promise<CreateTurnResponse> {
  return apiPostJson<CreateTurnResponse>(
    buildAppUrl('/api/v1/turns', { project: projectId ?? body.project_id }),
    body,
  );
}

export function cancelTurn(
  turnId: string,
  reason?: string,
  projectId?: string,
): Promise<CancelTurnResponse> {
  const payload: Record<string, unknown> = { turn_id: turnId };
  if (typeof reason === 'string' && reason.trim()) payload.reason = reason.trim();
  return apiPostJson<CancelTurnResponse>(
    buildAppUrl('/api/v1/turns/cancel', { project: projectId }),
    payload,
  );
}

export function approveTurn(
  body: ApproveTurnBody,
  projectId?: string,
): Promise<ApproveTurnResponse> {
  return apiPostJson<ApproveTurnResponse>(
    buildAppUrl('/api/v1/scheduler/approve', { project: projectId ?? body.project_id }),
    body,
  );
}

export function dispatchSchedulerTurn(
  body: DispatchSchedulerTurnBody,
  projectId?: string,
): Promise<DispatchSchedulerTurnResponse> {
  return apiPostJson<DispatchSchedulerTurnResponse>(
    buildAppUrl('/api/v1/scheduler/dispatch', { project: projectId ?? body.project_id }),
    body,
  );
}

export function clearSchedulerIsolation(
  body: ClearSchedulerIsolationBody,
  projectId?: string,
): Promise<SessionActionResponse> {
  return apiPostJson<SessionActionResponse>(
    buildAppUrl('/api/v1/scheduler/isolation/clear', { project: projectId ?? body.project_id }),
    body,
  );
}

export function fetchSessionGrants(
  projectId?: string,
  signal?: AbortSignal,
): Promise<SessionGrantsResponse> {
  return apiFetch<SessionGrantsResponse>(
    buildAppUrl('/api/v1/scheduler/grants', { project: projectId }),
    { signal },
  );
}

export function revokeSessionGrant(
  grantId: string,
  reason?: string,
  projectId?: string,
): Promise<RevokeSessionGrantResponse> {
  const payload: Record<string, unknown> = { grant_id: grantId };
  if (typeof reason === 'string' && reason.trim()) payload.reason = reason.trim();
  return apiPostJson<RevokeSessionGrantResponse>(
    buildAppUrl('/api/v1/scheduler/grants/revoke', { project: projectId }),
    payload,
  );
}

export function fetchVoiceIntakes(
  projectId?: string,
  limit = 20,
  signal?: AbortSignal,
): Promise<VoiceIntakesResponse> {
  return apiFetch<VoiceIntakesResponse>(
    buildAppUrl('/api/v1/voice/intakes', { project: projectId, limit: String(limit) }),
    { signal },
  );
}

export function buildVoiceIntakePayload(body: VoiceIntakeBody): Record<string, unknown> {
  const payload: Record<string, unknown> = { raw_transcript: body.raw_transcript };
  if (body.source !== undefined) payload.source = body.source;
  if (body.locale !== undefined) payload.locale = body.locale;
  if (body.submit_as_help_request !== undefined) {
    payload.submit_as_help_request = body.submit_as_help_request;
  }
  if (body.dispatch_turn !== undefined) payload.dispatch_turn = body.dispatch_turn;
  if (body.mode !== undefined) payload.mode = body.mode;
  if (body.preferred_pool !== undefined) payload.preferred_pool = body.preferred_pool;
  if (body.project_id !== undefined) payload.project_id = body.project_id;
  const title = typeof body.title === 'string' ? body.title.trim() : '';
  if (body.submit_as_help_request === true && title) payload.title = title;
  return payload;
}

export function submitVoiceIntake(
  body: VoiceIntakeBody,
  projectId?: string,
): Promise<VoiceIntakeRecord> {
  return apiPostJson<VoiceIntakeRecord>(
    buildAppUrl('/api/v1/voice/intake', { project: projectId ?? body.project_id }),
    buildVoiceIntakePayload(body),
  );
}

export function fetchSessions(
  projectId?: string,
  limit = 50,
  offset = 0,
  signal?: AbortSignal,
): Promise<SessionsListResponse> {
  return apiFetch<SessionsListResponse>(
    buildAppUrl('/api/v1/sessions', {
      project: projectId,
      limit: String(limit),
      offset: String(offset),
    }),
    { signal },
  );
}

export function fetchSessionDetail(
  sessionId: string,
  projectId?: string,
  signal?: AbortSignal,
): Promise<SessionDetailResponse> {
  return apiFetch<SessionDetailResponse>(
    buildAppUrl(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, { project: projectId }),
    { signal },
  );
}

export function continueSession(
  body: ContinueSessionBody,
  projectId?: string,
): Promise<SessionActionResponse> {
  return apiPostJson<SessionActionResponse>(
    buildAppUrl('/api/v1/sessions/continue', { project: projectId ?? body.project_id }),
    body,
  );
}

export function rotateSession(
  body: RotateSessionBody,
  projectId?: string,
): Promise<SessionActionResponse> {
  return apiPostJson<SessionActionResponse>(
    buildAppUrl('/api/v1/sessions/rotate', { project: projectId ?? body.project_id }),
    body,
  );
}

export function recoverSessionRotation(
  body: RecoverSessionRotationBody,
  projectId?: string,
): Promise<SessionActionResponse> {
  return apiPostJson<SessionActionResponse>(
    buildAppUrl('/api/v1/sessions/recover-rotation', { project: projectId ?? body.project_id }),
    body,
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

export function fetchSchedulerFeature(
  projectId: string | undefined,
  taskId: string,
  after = 0,
  signal?: AbortSignal,
): Promise<SchedulerFeatureResponse> {
  return apiFetch<SchedulerFeatureResponse>(
    buildAppUrl('/api/v1/scheduler/feature', {
      project: projectId,
      task_id: taskId,
      after: String(after),
    }),
    { signal },
  );
}

export function sendSchedulerFeatureCommand(
  body: SchedulerFeatureCommandBody,
  projectId?: string,
  signal?: AbortSignal,
): Promise<SchedulerFeatureCommandResponse> {
  return apiPostJson<SchedulerFeatureCommandResponse>(
    buildAppUrl('/api/v1/scheduler/feature-command', { project: projectId ?? body.project_id }),
    body,
    signal,
  );
}

export interface StageFeatureState {
  taskId: string;
  phase: 'absent' | 'ready';
  snapshot: SchedulerFeatureSnapshot | null;
  revision: number;
  events: SchedulerFeatureEvent[];
  gap: boolean;
}

const FEATURE_CODE_MESSAGES: Record<string, string> = {
  feature_not_found: '未找到阶段任务记录',
  feature_invalid_task_id: '任务 ID 格式无效',
  feature_invalid_cursor: '游标格式无效',
  feature_revision_conflict: '阶段任务版本冲突，已准备回读最新状态',
  feature_command_conflict: '幂等命令与已有命令内容冲突',
  feature_invalid_transition: '当前状态不允许该操作',
  feature_invalid_payload: '命令载荷不符合白名单',
  feature_invalid_action: '不支持的命令动作',
  feature_cursor_ahead: '游标超前于服务端修订',
  feature_corrupt: '阶段任务记录损坏',
  feature_path_rejected: '阶段任务路径被拒绝',
  feature_lock_failed: '阶段任务记录锁不可用',
  feature_persist_failed: '阶段任务记录持久化失败',
  feature_invalid_fields: '请求包含非法字段',
  actor_conflict: '操作者身份与后端不一致',
};

function stageRevisionOf(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null;
}

function isStageSnapshot(value: unknown): value is SchedulerFeatureSnapshot {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return false;
  return typeof (value as Record<string, unknown>).state === 'string';
}

function normalizeFeatureEvents(value: unknown): SchedulerFeatureEvent[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is SchedulerFeatureEvent => (
    item !== null && typeof item === 'object' && !Array.isArray(item)
  ));
}

function mergeFeatureEvents(
  existing: SchedulerFeatureEvent[],
  incoming: SchedulerFeatureEvent[],
): SchedulerFeatureEvent[] {
  const merged = new Map<string, SchedulerFeatureEvent>();
  for (const event of [...existing, ...incoming]) {
    const revision = stageRevisionOf(event.revision);
    const commandId = typeof event.command_id === 'string' ? event.command_id : '';
    if (revision === null || !commandId) continue;
    merged.set(`${revision}:${commandId}`, event);
  }
  return Array.from(merged.values())
    .sort((left, right) => (stageRevisionOf(left.revision) ?? 0) - (stageRevisionOf(right.revision) ?? 0))
    .slice(-64);
}

function describeFeatureCode(code: unknown, revision?: unknown): string {
  const raw = typeof code === 'string' ? code.trim() : '';
  const message = FEATURE_CODE_MESSAGES[raw] ?? '阶段任务操作失败';
  if (!raw) return message;
  const revisionNumber = stageRevisionOf(revision);
  const revisionText = revisionNumber !== null && raw !== 'feature_not_found'
    ? `，服务端版本 ${revisionNumber}`
    : '';
  return `${message}（${raw}${revisionText}）`;
}

interface StageReadOutcome {
  state?: StageFeatureState;
  error?: string;
}

export function featureReadOutcome(
  response: SchedulerFeatureResponse,
  taskId: string,
  previousEvents: SchedulerFeatureEvent[],
  incremental: boolean,
): StageReadOutcome {
  const revision = stageRevisionOf(response.revision);
  if (response.ok === true) {
    if (!isStageSnapshot(response.snapshot) || revision === null) {
      return { error: '阶段任务响应缺少有效快照或修订号' };
    }
    const snapshotTaskId = typeof response.snapshot.task_id === 'string'
      ? response.snapshot.task_id.trim()
      : '';
    if (snapshotTaskId !== taskId) {
      return { error: '阶段任务响应与当前任务不匹配' };
    }
    if (stageRevisionOf(response.snapshot.revision) !== revision) {
      return { error: '阶段任务快照版本与响应修订号不一致' };
    }
    const gap = response.gap === true;
    const incoming = normalizeFeatureEvents(response.events);
    const events = gap ? [] : (incremental ? mergeFeatureEvents(previousEvents, incoming) : incoming);
    return {
      state: { taskId, phase: 'ready', snapshot: response.snapshot, revision, events, gap },
    };
  }
  if (response.ok === false && response.code === 'feature_not_found') {
    return {
      state: {
        taskId,
        phase: 'absent',
        snapshot: null,
        revision: revision ?? 0,
        events: [],
        gap: false,
      },
    };
  }
  return { error: describeFeatureCode(response.code, response.revision) };
}

export function featureActionAllowed(feature: StageFeatureState | null, action: SchedulerFeatureAction): boolean {
  if (!feature) return false;
  if (feature.phase === 'absent') return action === 'create';
  if (action === 'create') return false;
  const state = feature.snapshot?.state;
  if (action === 'bind_plan') return state === 'active';
  if (action === 'pause') return state === 'active' || state === 'plan_bound';
  if (action === 'resume') return state === 'paused';
  if (action === 'request_acceptance') return state === 'active' || state === 'plan_bound';
  return false;
}

function stableStageHash(input: string): string {
  let first = 0x811c9dc5;
  let second = 0x9e3779b9;
  for (let index = 0; index < input.length; index += 1) {
    const code = input.charCodeAt(index);
    first = Math.imul(first ^ code, 0x01000193) >>> 0;
    second = Math.imul(second ^ (code + index), 0x85ebca6b) >>> 0;
  }
  return `${first.toString(16).padStart(8, '0')}${second.toString(16).padStart(8, '0')}`;
}

export function buildFeatureCommandId(
  projectId: string,
  taskId: string,
  expectedRevision: number,
  action: SchedulerFeatureAction,
  payload: Record<string, unknown>,
): string {
  const payloadText = Object.keys(payload)
    .sort()
    .map((key) => `${key}=${String(payload[key])}`)
    .join('&');
  const digest = stableStageHash(
    [projectId, taskId, String(expectedRevision), action, payloadText].join('|'),
  );
  const actionToken = action.replace(/[^A-Za-z0-9_-]/g, '_');
  return `ui-${actionToken}-${expectedRevision}-${digest}`;
}
