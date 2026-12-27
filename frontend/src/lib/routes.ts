declare global {
  interface Window {
    __SYNODX_BASE_PATH__?: string;
  }
}

export function getBasePath(): string {
  const raw = typeof window !== 'undefined' && typeof window.__SYNODX_BASE_PATH__ === 'string'
    ? window.__SYNODX_BASE_PATH__
    : '';
  if (raw.includes('..') || raw.includes('//') || raw.includes(':')) return '';
  return raw.replace(/\/+$/, '');
}

export function buildAppUrl(
  path: string,
  query?: Record<string, string | undefined>,
): string {
  const normalized = path.startsWith('/') ? path : `/${path}`;
  const url = `${getBasePath()}${normalized}`;
  if (!query) return url;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== '') params.set(key, value);
  }
  const suffix = params.toString();
  return suffix ? `${url}?${suffix}` : url;
}

export function buildLegacyUrl(projectId?: string, hash?: string): string {
  let url = `${getBasePath()}/legacy`;
  if (projectId) url += `?project=${encodeURIComponent(projectId)}`;
  if (hash) url += `#${hash}`;
  return url;
}

export function readInitialProjectFromUrl(): string | undefined {
  if (typeof window === 'undefined') return undefined;
  return new URLSearchParams(window.location.search).get('project') || undefined;
}

export function syncProjectToUrl(projectId: string): void {
  if (typeof window === 'undefined') return;
  const params = new URLSearchParams(window.location.search);
  if (projectId) params.set('project', projectId);
  else params.delete('project');
  const query = params.toString();
  const target = `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`;
  window.history.replaceState(window.history.state, '', target);
}

export interface TraceSelection {
  taskKey?: string;
  runVersion?: string;
}

export function readTraceSelectionFromUrl(): TraceSelection {
  if (typeof window === 'undefined') return {};
  const params = new URLSearchParams(window.location.search);
  const taskKey = params.get('trace_task') ?? '';
  const runVersion = params.get('trace_run') ?? '';
  if (!taskKey || !runVersion) return {};
  return { taskKey, runVersion };
}

export function syncTraceSelectionToUrl(selection?: TraceSelection): void {
  if (typeof window === 'undefined') return;
  const params = new URLSearchParams(window.location.search);
  const taskKey = selection?.taskKey ?? '';
  const runVersion = selection?.runVersion ?? '';
  if (taskKey && runVersion) {
    params.set('trace_task', taskKey);
    params.set('trace_run', runVersion);
  } else {
    params.delete('trace_task');
    params.delete('trace_run');
  }
  const query = params.toString();
  const target = `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`;
  window.history.replaceState(window.history.state, '', target);
}
