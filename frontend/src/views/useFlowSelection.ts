import * as React from 'react';
import { readTraceSelectionFromUrl, syncTraceSelectionToUrl, type TraceSelection } from '../lib/routes';
import type { TraceSpan, TraceTaskItem } from '../lib/traceApi';

export interface FocusRequest {
  spanId: string;
  seq: number;
}

export function useFlowSelection(activeProjectId?: string) {
  const [selection, setSelection] = React.useState<TraceSelection>(() => readTraceSelectionFromUrl());
  const [collapsedStages, setCollapsedStages] = React.useState<Set<string>>(() => new Set());
  const [selectedSpanId, setSelectedSpanId] = React.useState<string | null>(null);
  const [focusRequest, setFocusRequest] = React.useState<FocusRequest | null>(null);
  const focusSeqRef = React.useRef(0);
  const prevProjectRef = React.useRef(activeProjectId);

  React.useEffect(() => {
    syncTraceSelectionToUrl(selection);
  }, [selection]);

  React.useEffect(() => {
    if (prevProjectRef.current !== activeProjectId) {
      prevProjectRef.current = activeProjectId;
      setSelection({});
      setCollapsedStages(new Set());
      setSelectedSpanId(null);
      setFocusRequest(null);
    }
  }, [activeProjectId]);

  const setSelectedSpan = React.useCallback((span: TraceSpan | null) => {
    setSelectedSpanId(span?.span_id ?? null);
    if (!span) setFocusRequest(null);
  }, []);

  const clearFocusRequest = React.useCallback(() => setFocusRequest(null), []);

  const selectTask = (task: TraceTaskItem) => {
    setSelection(task.task_key && task.run_version
      ? { taskKey: task.task_key, runVersion: task.run_version }
      : {});
    setSelectedSpanId(null);
    setFocusRequest(null);
  };
  const selectProjectScope = () => {
    setSelection({});
    setSelectedSpanId(null);
    setFocusRequest(null);
  };
  const toggleStage = (stageKey: string) => {
    setCollapsedStages((prev) => {
      const next = new Set(prev);
      if (next.has(stageKey)) next.delete(stageKey);
      else next.add(stageKey);
      return next;
    });
  };
  const jumpToSpan = React.useCallback((span: TraceSpan) => {
    setSelectedSpanId(span.span_id ?? null);
    focusSeqRef.current += 1;
    setFocusRequest({ spanId: span.span_id ?? '', seq: focusSeqRef.current });
  }, []);
  return {
    selection, collapsedStages, selectedSpanId, focusRequest,
    setSelectedSpan, clearFocusRequest, selectTask, selectProjectScope, toggleStage, jumpToSpan,
  };
}
