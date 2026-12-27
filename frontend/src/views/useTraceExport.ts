import * as React from 'react';
import { ApiError } from '../lib/api';
import type { TraceSelection } from '../lib/routes';
import { downloadChromeTraceJson, type TraceTimelineResponse } from '../lib/traceApi';
import type { ExportStatus } from './FlowToolbar';

function describeExportError(error: unknown): ExportStatus {
  if (error instanceof ApiError && error.status === 409) {
    return { kind: 'error', text: '轨迹版本已更新，请刷新后重试导出' };
  }
  return { kind: 'error', text: error instanceof Error ? error.message : '导出失败' };
}

export function useTraceExport(
  projectId: string | undefined,
  selection: TraceSelection,
  timeline: TraceTimelineResponse | null,
) {
  const [exporting, setExporting] = React.useState(false);
  const [exportStatus, setExportStatus] = React.useState<ExportStatus | null>(null);

  const runExport = React.useCallback(async () => {
    setExporting(true);
    setExportStatus(null);
    const taskMatched = !selection.taskKey
      || (
        timeline?.task?.task_key === selection.taskKey
        && timeline?.task?.run_version === selection.runVersion
      );
    try {
      const result = await downloadChromeTraceJson(projectId, {
        taskKey: selection.taskKey,
        runVersion: selection.runVersion,
        timelineProjectionRevision: taskMatched ? timeline?.projection_revision : null,
      });
      setExportStatus({
        kind: 'ok',
        text: `已导出 ${result.filename}（${result.scope === 'task' ? '任务' : '项目'}级）`,
      });
    } catch (err) {
      setExportStatus(describeExportError(err));
    } finally {
      setExporting(false);
    }
  }, [projectId, selection.taskKey, selection.runVersion, timeline]);

  return {
    exporting,
    exportStatus,
    setExportStatus,
    runExport: () => { void runExport(); },
  };
}
