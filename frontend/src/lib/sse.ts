import type { DashboardSnapshot } from './api';

export type SseStatus = 'connecting' | 'connected' | 'reconnecting' | 'stale';

export interface SseDebugState {
  status: SseStatus;
  lastCursor: string;
  deltaCount: number;
  telemetryCount: number;
  resyncCount: number;
  reconnectRefreshCount: number;
  lastTelemetryRevision: string | null;
  lastTelemetryRevisionByProject: Record<string, string | null>;
}

export interface TelemetryUpdatedPayload {
  event_type?: string;
  project_id?: string;
  revision?: string;
  [key: string]: unknown;
}

export interface ResyncRequiredPayload {
  reason?: string;
  snapshot?: DashboardSnapshot;
  [key: string]: unknown;
}

export interface CoopEventStreamOptions {
  projectId?: string;
  onStatusChange?: (status: SseStatus) => void;
  onSnapshot?: (snapshot: DashboardSnapshot) => void;
  onDelta?: (payload: Record<string, unknown>) => void;
  onTelemetryUpdated?: (payload: TelemetryUpdatedPayload) => void;
  onResyncRequired?: (payload: ResyncRequiredPayload) => void;
  onReconnectCaughtUp?: () => void;
}

const BACKOFF_MS = [500, 1000, 2000, 5000];
const MAX_SEEN_CURSORS = 500;

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0;
}

function parseEventData(raw: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch {
    // Ignore malformed payloads without breaking the stream.
  }
  return null;
}

function buildEventsUrl(projectId: string | undefined, cursor: string): string {
  const params = new URLSearchParams();
  if (projectId) params.set('project', projectId);
  params.set('cursor', cursor);
  return `/api/v1/events?${params.toString()}`;
}

export class CoopEventStream {
  private source: EventSource | null = null;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private stopped = true;
  private backoffIndex = 0;
  private status: SseStatus = 'connecting';
  private lastCursor = '';
  private deltaCount = 0;
  private telemetryCount = 0;
  private resyncCount = 0;
  private needsReconnectResync = false;
  private reconnectRefreshCount = 0;
  private lastTelemetryRevision: string | null = null;
  private lastTelemetryRevisionByProject: Record<string, string | null> = {};
  private readonly seenCursors = new Set<string>();
  private readonly seenOrder: string[] = [];

  constructor(private readonly options: CoopEventStreamOptions) {}

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    this.setStatus('connecting');
    this.open(true);
  }

  stop(): void {
    this.stopped = true;
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.source?.close();
    this.source = null;
  }

  getState(): SseDebugState {
    return {
      status: this.status,
      lastCursor: this.lastCursor,
      deltaCount: this.deltaCount,
      telemetryCount: this.telemetryCount,
      resyncCount: this.resyncCount,
      reconnectRefreshCount: this.reconnectRefreshCount,
      lastTelemetryRevision: this.lastTelemetryRevision,
      lastTelemetryRevisionByProject: { ...this.lastTelemetryRevisionByProject },
    };
  }

  private setStatus(status: SseStatus): void {
    if (this.status === status) return;
    this.status = status;
    this.options.onStatusChange?.(status);
  }

  private markSeen(cursorId: string): void {
    this.seenCursors.add(cursorId);
    this.seenOrder.push(cursorId);
    while (this.seenOrder.length > MAX_SEEN_CURSORS) {
      const oldest = this.seenOrder.shift();
      if (oldest !== undefined) this.seenCursors.delete(oldest);
    }
  }

  private open(isInitial = false): void {
    if (this.stopped) return;
    this.source?.close();
    if (!isInitial) this.setStatus('reconnecting');
    const url = buildEventsUrl(this.options.projectId, this.lastCursor);
    const source = new EventSource(url);
    this.source = source;
    source.onopen = () => this.onStreamOpen();
    source.onerror = () => this.onStreamError();
    source.addEventListener('snapshot', (event) => this.onSnapshotFrame(event as MessageEvent));
    source.addEventListener('caught_up', (event) => this.onCaughtUpFrame(event as MessageEvent));
    source.addEventListener('resync_required', (event) => this.onResyncFrame(event as MessageEvent));
    source.addEventListener('delta', (event) => this.onDeltaFrame(event as MessageEvent));
  }

  private onStreamOpen(): void {
    this.backoffIndex = 0;
    this.setStatus('connected');
  }

  private onStreamError(): void {
    if (this.stopped) return;
    this.source?.close();
    this.source = null;
    this.needsReconnectResync = true;
    this.setStatus('stale');
    const delay = BACKOFF_MS[Math.min(this.backoffIndex, BACKOFF_MS.length - 1)];
    this.backoffIndex = Math.min(this.backoffIndex + 1, BACKOFF_MS.length - 1);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.open();
    }, delay);
  }

  private onSnapshotFrame(event: MessageEvent): void {
    const payload = parseEventData(event.data);
    if (!payload) return;
    this.needsReconnectResync = false;
    this.setStatus('connected');
    const cursor = isNonEmptyString(event.lastEventId) ? event.lastEventId : '';
    if (cursor) {
      this.lastCursor = cursor;
      this.markSeen(cursor);
    }
    this.options.onSnapshot?.(payload as DashboardSnapshot);
  }

  private onCaughtUpFrame(event: MessageEvent): void {
    const payload = parseEventData(event.data);
    this.setStatus('connected');
    const cursor = isNonEmptyString(payload?.cursor_id)
      ? payload.cursor_id
      : isNonEmptyString(event.lastEventId)
        ? event.lastEventId
        : '';
    if (cursor) this.lastCursor = cursor;
    if (this.needsReconnectResync) {
      this.needsReconnectResync = false;
      this.reconnectRefreshCount += 1;
      this.options.onReconnectCaughtUp?.();
    }
  }

  private onResyncFrame(event: MessageEvent): void {
    const payload = parseEventData(event.data);
    if (!payload) return;
    this.needsReconnectResync = false;
    this.lastCursor = '';
    this.seenCursors.clear();
    this.seenOrder.length = 0;
    this.resyncCount += 1;
    this.setStatus('connected');
    this.options.onResyncRequired?.(payload as ResyncRequiredPayload);
  }

  private onDeltaFrame(event: MessageEvent): void {
    const payload = parseEventData(event.data);
    if (!payload) return;
    // A WHATWG EventSource inherits lastEventId on id-less frames; never use it
    // to deduplicate cursorless telemetry_updated events or to advance lastCursor.
    if (payload.event_type === 'telemetry_updated') {
      this.handleTelemetryUpdated(payload as TelemetryUpdatedPayload);
      return;
    }
    const cursorId = payload.cursor_id;
    if (isNonEmptyString(cursorId)) {
      if (this.seenCursors.has(cursorId)) return;
      this.markSeen(cursorId);
      this.lastCursor = cursorId;
      this.deltaCount += 1;
      this.setStatus('connected');
      this.options.onDelta?.(payload);
      return;
    }
    this.handleTelemetryUpdated(payload as TelemetryUpdatedPayload);
  }

  private handleTelemetryUpdated(payload: TelemetryUpdatedPayload): void {
    const key = isNonEmptyString(payload.project_id)
      ? payload.project_id
      : (this.options.projectId ?? '');
    const revision = isNonEmptyString(payload.revision) ? payload.revision : null;
    const previous = this.lastTelemetryRevisionByProject[key] ?? null;
    if (revision !== null && revision === previous) return;
    this.lastTelemetryRevisionByProject[key] = revision;
    this.lastTelemetryRevision = revision;
    this.telemetryCount += 1;
    this.setStatus('connected');
    this.options.onTelemetryUpdated?.(payload);
  }
}

export function connectCoopEventStream(options: CoopEventStreamOptions): CoopEventStream {
  const stream = new CoopEventStream(options);
  const descriptor: PropertyDescriptor = {
    configurable: true,
    enumerable: true,
    get: () => stream.getState(),
    set: () => undefined,
  };
  Object.defineProperty(window, '__synodxSseState', descriptor);
  Object.defineProperty(window, '__coopSseState', descriptor);
  stream.start();
  return stream;
}

declare global {
  interface Window {
    __synodxSseState?: SseDebugState;
    __coopSseState?: SseDebugState;
  }
}
