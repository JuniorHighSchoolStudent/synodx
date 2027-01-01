import { ApiError, apiFetch, readDeviceToken, readSessionToken, resolveFreshSessionToken } from './api';
import { buildAppUrl } from './routes';

export interface TraceBadge {
  code?: string | null;
  label?: string;
  tone?: string;
  role?: string;
}

export interface TraceCost {
  state?: string | null;
  usd?: number | null;
  reason?: string | null;
}

export interface TraceTokenUsage {
  input_tokens?: number | null;
  cached_input_tokens?: number | null;
  output_tokens?: number | null;
  reasoning_tokens?: number | null;
  total_tokens?: number | null;
  usage_source?: string | null;
}

export interface TraceModelAttribution {
  pool_id?: string | null;
  selected_model?: string | null;
  configured_model?: string | null;
  observed_model_id?: string | null;
  origin_family?: string | null;
  tier?: string | null;
}

export interface TraceEvidenceRefs {
  acceptance_receipt?: string | null;
  local_merge_commit?: string | null;
  published_ref?: string | null;
  archive_receipt?: string | null;
}

export interface TraceSchedulingEvidence {
  schema?: string | null;
  decision_id?: string | null;
  role_slot?: string | null;
  reason_code?: string | null;
  selected?: Record<string, unknown> | null;
  capability_basis?: Record<string, unknown> | null;
  policy_basis?: Record<string, unknown> | null;
  family_isolation_basis?: Record<string, unknown> | null;
  ranking_factors?: Record<string, unknown> | null;
  rejected_summary?: unknown[] | null;
  full_diagnostics_ref?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface TraceTaskContext {
  slice_id?: string | null;
  slice_title?: string | null;
  wp_id?: string | null;
  wp_title?: string | null;
  task_title?: string | null;
  task_summary?: string | null;
  verdict?: string | null;
  open_blockers?: number | null;
  error_code?: string | null;
  task_key?: string | null;
  run_version?: string | null;
}

export interface TraceSpan {
  span_id?: string | null;
  stage_id?: string | null;
  lane_id?: string | null;
  semantic_title?: string | null;
  subtitle?: string | null;
  status?: string | null;
  status_badge?: TraceBadge | null;
  role_label?: string | null;
  role_badge?: TraceBadge | null;
  ts_ms?: number | null;
  duration_ms?: number | null;
  cost?: TraceCost | null;
  scheduling_evidence?: TraceSchedulingEvidence | null;
  token_usage?: TraceTokenUsage | null;
  model_attribution?: TraceModelAttribution | null;
  evidence_refs?: TraceEvidenceRefs | null;
  raw_ids?: Record<string, unknown> | null;
  task_context?: TraceTaskContext | null;
  [key: string]: unknown;
}

export interface TraceFlow {
  flow_id?: string | null;
  from_span_id?: string | null;
  to_span_id?: string | null;
  relation?: string | null;
  relation_label?: string | null;
  state?: string | null;
  unresolved_endpoint?: boolean;
  _conflicted?: boolean;
}

export interface TraceLane {
  lane_id?: string | null;
  lane_label?: string | null;
  role_group?: string | null;
}

export interface TraceStageTrack {
  stage_id?: string | null;
  stage_label?: string | null;
  parent_stage_id?: string | null;
  order?: number | null;
  lanes?: TraceLane[];
}

export interface TracePagination {
  limit?: number | null;
  offset?: number | null;
  total?: number | null;
  next_cursor?: string | null;
  has_more?: boolean;
  drifted?: boolean;
  drift_reason?: string | null;
}

export interface TraceTaskItem {
  task_id?: string | null;
  task_key?: string | null;
  run_version?: string | null;
  project_id?: string | null;
  semantic_title?: string | null;
  status?: string | null;
  status_badge?: TraceBadge | null;
  stage_progress?: Record<string, unknown> | null;
  started_at_ms?: number | null;
  duration_ms?: number | null;
  observed_duration_ms?: number | null;
  span_count?: number | null;
  usage_summary?: Record<string, unknown> | null;
  projection_revision?: string | null;
  raw_ids?: Record<string, unknown> | null;
  [key: string]: unknown;
}

export interface TraceTasksResponse {
  schema?: string;
  tasks: TraceTaskItem[];
  total?: number | null;
  projection_revision?: string | null;
  pagination?: TracePagination | null;
  empty_state?: Record<string, unknown> | null;
}

export interface TraceTimeBounds {
  start_ms?: number | null;
  end_ms?: number | null;
  duration_ms?: number | null;
}

export interface TraceTimelineResponse {
  schema?: string;
  task?: TraceTaskItem | null;
  projection_revision?: string | null;
  time_bounds?: TraceTimeBounds | null;
  stage_tracks?: TraceStageTrack[];
  spans: TraceSpan[];
  flows?: TraceFlow[];
  cross_page_flows?: TraceFlow[];
  pagination?: TracePagination | null;
  empty_state?: Record<string, unknown> | null;
}

export function isValidSpanTs(span?: TraceSpan | null): boolean {
  return typeof span?.ts_ms === 'number' && Number.isFinite(span.ts_ms) && span.ts_ms >= 0;
}

export function fetchTraceTasks(
  projectId: string | undefined,
  opts?: { q?: string; status?: string; limit?: number; cursor?: string },
  signal?: AbortSignal,
): Promise<TraceTasksResponse> {
  return apiFetch<TraceTasksResponse>(
    buildAppUrl('/api/v1/trace/tasks', {
      format: 'unified',
      project: projectId,
      q: opts?.q,
      status: opts?.status,
      limit: opts?.limit !== undefined ? String(opts.limit) : undefined,
      cursor: opts?.cursor,
    }),
    { signal },
  );
}

export function fetchTraceTimeline(
  projectId: string | undefined,
  opts?: { taskKey?: string; runVersion?: string; limit?: number; cursor?: string },
  signal?: AbortSignal,
): Promise<TraceTimelineResponse> {
  return apiFetch<TraceTimelineResponse>(
    buildAppUrl('/api/v1/trace/timeline', {
      format: 'unified',
      project: projectId,
      task_key: opts?.taskKey,
      run_version: opts?.runVersion,
      limit: opts?.limit !== undefined ? String(opts.limit) : undefined,
      cursor: opts?.cursor,
    }),
    { signal },
  );
}

function normalizeEndpoint(value?: string | null): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

interface FlowObservation {
  flow_id?: string | null;
  from_span_id?: string | null;
  to_span_id?: string | null;
  relation?: string | null;
  relation_label?: string | null;
  state?: string | null;
  conflicted: boolean;
}

function flowObservationKey(flow: TraceFlow): string {
  if (normalizeEndpoint(flow.flow_id)) return `id:${flow.flow_id}`;
  const from = normalizeEndpoint(flow.from_span_id) ?? '*';
  const to = normalizeEndpoint(flow.to_span_id) ?? '*';
  return `pair:${from}->${to}|${flow.relation ?? ''}`;
}

function collectFlowObservations(
  pages: TraceTimelineResponse[],
): Map<string, FlowObservation> {
  const observations = new Map<string, FlowObservation>();
  for (const page of pages) {
    const flows = [...(page.flows ?? []), ...(page.cross_page_flows ?? [])];
    for (const flow of flows) {
      const key = flowObservationKey(flow);
      const from = normalizeEndpoint(flow.from_span_id);
      const to = normalizeEndpoint(flow.to_span_id);
      const existing = observations.get(key);
      if (!existing) {
        observations.set(key, {
          flow_id: flow.flow_id,
          from_span_id: from,
          to_span_id: to,
          relation: flow.relation,
          relation_label: flow.relation_label,
          state: flow.state,
          conflicted: flow._conflicted === true || from === null || to === null,
        });
        continue;
      }
      applyFlowObservation(existing, flow, from, to);
    }
  }
  return observations;
}

function applyFlowObservation(
  obs: FlowObservation,
  flow: TraceFlow,
  from: string | null,
  to: string | null,
): void {
  if (from === null || to === null) obs.conflicted = true;
  if (flow._conflicted === true) obs.conflicted = true;
  if (obs.from_span_id !== null && from !== null && obs.from_span_id !== from) {
    obs.conflicted = true;
  }
  if (obs.to_span_id !== null && to !== null && obs.to_span_id !== to) {
    obs.conflicted = true;
  }
  if (obs.from_span_id === null && from !== null) obs.from_span_id = from;
  if (obs.to_span_id === null && to !== null) obs.to_span_id = to;
  if (obs.relation_label === null || obs.relation_label === undefined) {
    obs.relation_label = flow.relation_label;
  }
  if (obs.state === null || obs.state === undefined) obs.state = flow.state;
}

function resolveFlowObservations(
  observations: Map<string, FlowObservation>,
  spansById: Map<string, TraceSpan>,
): { flows: TraceFlow[]; crossPageFlows: TraceFlow[] } {
  const flows: TraceFlow[] = [];
  const crossPageFlows: TraceFlow[] = [];
  for (const obs of observations.values()) {
    const from = normalizeEndpoint(obs.from_span_id);
    const to = normalizeEndpoint(obs.to_span_id);
    const promotable = !obs.conflicted
      && from !== null && to !== null
      && spansById.has(from) && spansById.has(to)
      && isValidSpanTs(spansById.get(from)) && isValidSpanTs(spansById.get(to));
    const flow: TraceFlow = {
      flow_id: obs.flow_id,
      from_span_id: from,
      to_span_id: to,
      relation: obs.relation,
      relation_label: obs.relation_label,
      state: obs.state,
      unresolved_endpoint: !promotable,
    };
    if (promotable) flows.push(flow);
    else {
      if (obs.conflicted) flow._conflicted = true;
      crossPageFlows.push(flow);
    }
  }
  return { flows, crossPageFlows };
}

function mergeSpans(
  current: TraceSpan[],
  next: TraceSpan[],
): { spans: TraceSpan[]; byId: Map<string, TraceSpan> } {
  const spans: TraceSpan[] = [];
  const byId = new Map<string, TraceSpan>();
  for (const span of [...current, ...next]) {
    const id = typeof span?.span_id === 'string' ? span.span_id : '';
    if (id) {
      if (!byId.has(id)) {
        byId.set(id, span);
        spans.push(span);
      }
    } else if (span) {
      spans.push(span);
    }
  }
  return { spans, byId };
}

function mergeStageTracks(
  current: TraceStageTrack[],
  next: TraceStageTrack[],
): TraceStageTrack[] {
  const stages = new Map<string, TraceStageTrack>();
  for (const stage of [...current, ...next]) {
    if (!stage) continue;
    const stageKey = stage.stage_id ?? '__default__';
    const existing = stages.get(stageKey);
    const lanes = new Map<string, TraceLane>();
    for (const lane of [...(existing?.lanes ?? []), ...(stage.lanes ?? [])]) {
      if (!lane) continue;
      const laneKey = lane.lane_id ?? '__default__';
      if (!lanes.has(laneKey)) lanes.set(laneKey, lane);
    }
    stages.set(stageKey, {
      ...(existing ?? stage),
      stage_id: existing?.stage_id ?? stage.stage_id,
      stage_label: existing?.stage_label ?? stage.stage_label,
      order: existing?.order ?? stage.order,
      parent_stage_id: existing?.parent_stage_id ?? stage.parent_stage_id,
      lanes: Array.from(lanes.values()),
    });
  }
  return Array.from(stages.values());
}

export function recomputeTimeBounds(spans: TraceSpan[]): TraceTimeBounds {
  let start: number | null = null;
  let end: number | null = null;
  for (const span of spans) {
    if (!isValidSpanTs(span)) continue;
    const ts = span.ts_ms as number;
    const dur = typeof span.duration_ms === 'number'
      && Number.isFinite(span.duration_ms) && span.duration_ms >= 0
      ? span.duration_ms
      : 0;
    if (start === null || ts < start) start = ts;
    if (end === null || ts + dur > end) end = ts + dur;
  }
  return {
    start_ms: start,
    end_ms: end,
    duration_ms: start !== null && end !== null ? end - start : null,
  };
}

export function mergeTimelinePages(
  current: TraceTimelineResponse,
  nextPage: TraceTimelineResponse,
): TraceTimelineResponse {
  const { spans, byId } = mergeSpans(current.spans ?? [], nextPage.spans ?? []);
  const observations = collectFlowObservations([current, nextPage]);
  const { flows, crossPageFlows } = resolveFlowObservations(observations, byId);
  return {
    ...current,
    schema: current.schema ?? nextPage.schema,
    task: current.task ?? nextPage.task,
    projection_revision: nextPage.projection_revision ?? current.projection_revision,
    time_bounds: recomputeTimeBounds(spans),
    stage_tracks: mergeStageTracks(current.stage_tracks ?? [], nextPage.stage_tracks ?? []),
    spans,
    flows,
    cross_page_flows: crossPageFlows,
    pagination: nextPage.pagination ?? current.pagination,
    empty_state: spans.length === 0 ? (nextPage.empty_state ?? current.empty_state) : null,
  };
}

function buildAuthHeaders(overrideSessionToken?: string): Headers {
  const headers = new Headers();
  const sessionToken = overrideSessionToken ?? readSessionToken();
  if (sessionToken) {
    headers.set('X-Synodx-Session-Token', sessionToken);
    return headers;
  }
  const deviceToken = readDeviceToken();
  if (deviceToken) headers.set('Authorization', `Bearer ${deviceToken}`);
  return headers;
}

async function readExportError(response: Response): Promise<{ code: string; message: string }> {
  try {
    const body = (await response.json()) as Record<string, unknown>;
    const code = typeof body.code === 'string'
      ? body.code
      : typeof body.error === 'string'
        ? body.error
        : `http_${response.status}`;
    const message = typeof body.message === 'string' ? body.message : '导出失败';
    return { code, message };
  } catch {
    return { code: `http_${response.status}`, message: '导出失败' };
  }
}

function resolveFilename(response: Response, scope: 'project' | 'task', projectId?: string): string {
  const header = response.headers.get('Content-Disposition') ?? '';
  const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(header);
  if (match && match[1]) return decodeURIComponent(match[1]);
  const suffix = projectId ? `-${projectId.replace(/[^a-zA-Z0-9_-]/g, '_')}` : '';
  return `chrome-trace-${scope}${suffix}.json`;
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function downloadChromeTraceJson(
  projectId: string | undefined,
  opts?: { taskKey?: string; runVersion?: string; timelineProjectionRevision?: string | null },
): Promise<{ filename: string; scope: 'project' | 'task' }> {
  const taskKey = opts?.taskKey;
  const runVersion = opts?.runVersion;
  const isTaskScope = Boolean(taskKey && runVersion);
  let url: string;
  if (isTaskScope) {
    const rev = (opts?.timelineProjectionRevision ?? '').trim();
    if (!rev) {
      throw new ApiError(409, 'trace_projection_revision_missing', '轨迹版本已更新或尚未同步，请刷新后重试导出');
    }
    url = buildAppUrl('/api/v1/trace/export', {
      project: projectId,
      scope: 'task',
      task_key: taskKey,
      run_version: runVersion,
      projection_revision: rev,
    });
  } else {
    url = buildAppUrl('/api/v1/trace/export', { project: projectId });
  }
  const previousToken = readSessionToken();
  let response = await fetch(url, { headers: buildAuthHeaders(previousToken), credentials: 'same-origin' });
  if (!response.ok) {
    let detail = await readExportError(response);
    if (response.status === 403 && detail.code === 'forbidden_csrf_token' && !readDeviceToken()) {
      const fresh = await resolveFreshSessionToken(previousToken);
      if (fresh) {
        response = await fetch(url, { headers: buildAuthHeaders(fresh), credentials: 'same-origin' });
        if (!response.ok) detail = await readExportError(response);
      }
    }
    if (!response.ok) {
      if (response.status === 409 || detail.code === 'trace_projection_drift') {
        throw new ApiError(409, 'trace_projection_drift', '轨迹版本已更新，请刷新后重试导出');
      }
      throw new ApiError(response.status, detail.code, detail.message);
    }
  }
  const scope = isTaskScope ? 'task' : 'project';
  const filename = resolveFilename(response, scope, projectId);
  const blob = new Blob([await response.text()], { type: 'application/json' });
  triggerBlobDownload(blob, filename);
  return { filename, scope };
}
