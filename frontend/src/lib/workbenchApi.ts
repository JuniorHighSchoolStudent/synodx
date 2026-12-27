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
  scheduler_routing?: Record<string, unknown>;
  projects?: SchedulerRoutingProjectRow[];
  projects_summary?: SchedulerRoutingProjectRow[];
  pending_counts?: Record<string, number>;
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
