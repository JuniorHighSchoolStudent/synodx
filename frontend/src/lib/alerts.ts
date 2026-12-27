import type { DashboardSnapshot, SafetyAlert } from './api';
import type { SseStatus } from './sse';
import { asArray, asRecord, displayCount, UNKNOWN } from './utils';

export interface DisplayAlert {
  id: string;
  title: string;
  detail: string;
  severity: 'high' | 'medium' | 'low';
}

function normalizeSeverity(value: unknown): 'high' | 'medium' | 'low' {
  return value === 'high' || value === 'medium' || value === 'low' ? value : 'high';
}

function fromSimpleAlerts(snapshot: DashboardSnapshot): DisplayAlert[] {
  const alerts = asArray(snapshot.simple_mode_view?.safety_alerts);
  return alerts.map((item, index) => {
    const alert = asRecord(item) as SafetyAlert;
    return {
      id: String(alert.alert_id ?? alert.alert_type ?? `simple-${index}`),
      title: String(alert.title ?? alert.summary ?? alert.message ?? alert.alert_type ?? '安全提醒'),
      detail: String(alert.detail ?? alert.message ?? ''),
      severity: normalizeSeverity(alert.severity),
    };
  });
}

function fromSafetySummary(snapshot: DashboardSnapshot): DisplayAlert[] {
  const safety = snapshot.scheduler_safety;
  if (!safety) return [];
  const result: DisplayAlert[] = [];
  const awaiting = asArray(safety.awaiting_approval);
  if (awaiting.length > 0) {
    result.push({
      id: 'awaiting-approval',
      title: `待审批任务 ${awaiting.length} 项`,
      detail: '存在等待人工批准的调度回合，批准前不会继续执行。',
      severity: 'high',
    });
  }
  const blocked = asArray(safety.blocked_errors);
  for (const code of blocked) {
    result.push({
      id: `blocked-${String(code)}`,
      title: `调度安全阻断：${String(code)}`,
      detail: '请查看调度安全状态并解除阻断。',
      severity: 'high',
    });
  }
  return result;
}

function fromDriftAndGc(snapshot: DashboardSnapshot): DisplayAlert[] {
  const result: DisplayAlert[] = [];
  const drift = snapshot.roster_drift_alerts;
  if (drift) {
    const driftObj = asRecord(drift);
    const count = driftObj.alert_count;
    const has = driftObj.has_drift_alert === true || (Array.isArray(drift) && drift.length > 0);
    if (has || (typeof count === 'number' && count > 0)) {
      result.push({
        id: 'roster-drift',
        title: `能力名单漂移：${displayCount(count)} 项`,
        detail: '配置与实际能力快照存在差异，请核对后继续。',
        severity: 'medium',
      });
    }
  }
  if (snapshot.gc_health?.bloat_warning) {
    result.push({
      id: 'gc-bloat',
      title: '运行时目录膨胀提醒',
      detail: '存在可回收的运行残留，建议前往旧版界面核对清理。',
      severity: 'low',
    });
  }
  if (snapshot.redacted === true) {
    result.push({
      id: 'viewer-redacted',
      title: '只读脱敏视图',
      detail: '当前身份为只读 viewer，敏感字段已脱敏，未知项显示为「未知」。',
      severity: 'low',
    });
  }
  return result;
}

function fromConnection(sseStatus: SseStatus | undefined): DisplayAlert[] {
  if (sseStatus !== 'stale' && sseStatus !== 'reconnecting') return [];
  return [{
    id: 'sse-stale',
    title: '已断开（数据可能陈旧）',
    detail: '实时事件连接中断，正在按退避策略自动重连；当前数据可能不是最新。',
    severity: 'medium',
  }];
}

export function collectSafetyAlerts(
  snapshot: DashboardSnapshot | undefined,
  sseStatus?: SseStatus,
): DisplayAlert[] {
  if (!snapshot) return fromConnection(sseStatus);
  const all = [
    ...fromSimpleAlerts(snapshot),
    ...fromSafetySummary(snapshot),
    ...fromDriftAndGc(snapshot),
    ...fromConnection(sseStatus),
  ];
  const seen = new Set<string>();
  return all.filter((alert) => {
    const key = `${alert.title}|${alert.detail}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function fullAlertText(alert: DisplayAlert): string {
  return alert.detail ? `${alert.title}：${alert.detail}` : alert.title;
}

export { UNKNOWN };
