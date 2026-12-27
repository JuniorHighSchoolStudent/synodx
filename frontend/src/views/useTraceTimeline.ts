import * as React from 'react';
import { ApiError } from '../lib/api';
import type { TraceSelection } from '../lib/routes';
import {
  fetchTraceTimeline, mergeTimelinePages,
  type TraceTimelineResponse,
} from '../lib/traceApi';

interface BoundTimeline {
  key: string;
  data: TraceTimelineResponse;
}

export interface UseTraceTimelineResult {
  timeline: TraceTimelineResponse | null;
  loading: boolean;
  error: string | null;
  driftNotice: string | null;
  loadMore: () => void;
  reload: () => void;
}

function isDriftError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status === 409 || error.code.includes('drift') || error.code.includes('cursor');
  }
  return false;
}

export function useTraceTimeline(
  projectId: string | undefined,
  selection: TraceSelection,
  refreshToken?: number,
): UseTraceTimelineResult {
  const [bound, setBound] = React.useState<BoundTimeline | null>(null);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [driftNotice, setDriftNotice] = React.useState<string | null>(null);
  const abortRef = React.useRef<AbortController | null>(null);
  const seqRef = React.useRef(0);
  const cursorRef = React.useRef<string | undefined>(undefined);
  const revisionRef = React.useRef<string | null>(null);
  const { taskKey, runVersion } = selection;
  const queryKey = `${projectId ?? ''}::${taskKey ?? ''}::${runVersion ?? ''}`;

  const load = React.useCallback(async (append: boolean) => {
    if (append && !cursorRef.current) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++seqRef.current;
    setLoading(true);
    setError(null);
    try {
      const page = await fetchTraceTimeline(projectId, {
        taskKey, runVersion,
        cursor: append ? cursorRef.current : undefined,
      }, controller.signal);
      if (seq !== seqRef.current || controller.signal.aborted) return;
      const expectedRev = revisionRef.current;
      if (append && expectedRev && page.projection_revision && page.projection_revision !== expectedRev) {
        setDriftNotice('轨迹版本已更新，请刷新后重试');
        return;
      }
      setDriftNotice(page.pagination?.drifted === true ? '轨迹游标已漂移，请刷新后重试' : null);
      setBound((prev) => (append && prev && prev.key === queryKey
        ? { key: queryKey, data: mergeTimelinePages(prev.data, page) }
        : { key: queryKey, data: page }));
      cursorRef.current = page.pagination?.next_cursor ?? undefined;
      revisionRef.current = page.projection_revision ?? expectedRev;
    } catch (err) {
      if (seq !== seqRef.current || controller.signal.aborted) return;
      if (isDriftError(err)) setDriftNotice('轨迹版本或游标已失效，请刷新后重试');
      else setError(err instanceof Error ? err.message : '轨迹加载失败');
      if (!append) setBound(null);
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  }, [projectId, taskKey, runVersion, queryKey]);

  React.useEffect(() => {
    setBound(null);
    cursorRef.current = undefined;
    revisionRef.current = null;
    setDriftNotice(null);
    void load(false);
    return () => abortRef.current?.abort();
  }, [queryKey, load, refreshToken]);

  return {
    timeline: bound && bound.key === queryKey ? bound.data : null,
    loading, error, driftNotice,
    loadMore: () => void load(true),
    reload: () => {
      cursorRef.current = undefined;
      revisionRef.current = null;
      void load(false);
    },
  };
}
