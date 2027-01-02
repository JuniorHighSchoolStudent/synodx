import * as React from 'react';
import { ApiError } from '../../lib/api';
import {
  applyConfigPatch,
  describeApiError,
  fetchControlCenterSummary,
  fetchPresets,
  fetchSchedulerRouting,
  previewConfigPatch,
  type AllocationPreview,
  type ConfigChangedField,
  type ConfigPreviewResponse,
  type ConfigScope,
  type ControlCenterSummary,
  type EffectiveSettingsConfig,
  type PoolModelControl,
  type PresetsResponse,
  type SchedulerRoutingResponse,
} from '../../lib/settingsApi';
import {
  GLOBAL_ONLY_CONFIG_FIELDS,
  PROJECT_ONLY_CONFIG_FIELDS,
  normalizeTierV2,
  type CanonicalTier,
} from '../../lib/tierTaxonomy';

export interface CasConflict {
  scope: ConfigScope;
  code: string;
  message: string;
  fields?: string[];
}

export interface SaveStatus {
  kind: 'info' | 'success' | 'error';
  message: string;
}

export interface ScopedPreview {
  scope: ConfigScope;
  result: ConfigPreviewResponse;
}

export interface PreviewBundle {
  scopes: ScopedPreview[];
  changed_fields: ConfigChangedField[];
  governance_warnings: string[];
  control_conflicts: unknown[];
  allocation_preview: AllocationPreview | null;
}

export interface UseSettingsConfigResult {
  projectId?: string;
  summary: ControlCenterSummary | null;
  routing: SchedulerRoutingResponse | null;
  presets: PresetsResponse | null;
  effective: EffectiveSettingsConfig;
  effectivePoolModelControls: Record<string, PoolModelControl>;
  scopedPoolModelControls: Record<string, PoolModelControl>;
  isPoolControlGlobalLocked: (pool: string) => boolean;
  projectPatch: Record<string, unknown>;
  globalPatch: Record<string, unknown>;
  targetScope: ConfigScope;
  previewResult: PreviewBundle | null;
  casConflict: CasConflict | null;
  saveStatus: SaveStatus | null;
  error: string | null;
  routingError: string | null;
  presetsError: string | null;
  loading: boolean;
  loadingAux: boolean;
  isPreviewing: boolean;
  isApplying: boolean;
  isDirty: boolean;
  pendingProjectCount: number;
  pendingGlobalCount: number;
  redacted: boolean;
  updateField: (field: string, value: unknown, preferredScope?: ConfigScope) => void;
  updateMapEntry: (
    field: string,
    entryKey: string,
    value: unknown,
    preferredScope?: ConfigScope,
  ) => void;
  updateMapEntries: (
    field: string,
    entries: Record<string, unknown>,
    preferredScope?: ConfigScope,
  ) => void;
  updatePoolControl: (pool: string, partial: Partial<PoolModelControl>) => void;
  togglePoolModelEnabled: (pool: string, modelId: string, enabled: boolean) => void;
  updateModelTierOverride: (modelKey: string, tier: CanonicalTier | '') => void;
  updateTierMultiplier: (tier: CanonicalTier, value: number | null) => void;
  setTargetScope: (scope: ConfigScope) => void;
  runPreview: () => Promise<void>;
  runApply: () => Promise<void>;
  discardPatches: () => void;
  reload: () => void;
}

interface HookState {
  key: string;
  summary: ControlCenterSummary | null;
  routing: SchedulerRoutingResponse | null;
  presets: PresetsResponse | null;
  projectPatch: Record<string, unknown>;
  globalPatch: Record<string, unknown>;
  targetScope: ConfigScope;
  previewResult: PreviewBundle | null;
  casConflict: CasConflict | null;
  saveStatus: SaveStatus | null;
  error: string | null;
  routingError: string | null;
  presetsError: string | null;
  loadingSummary: boolean;
  loadingAux: boolean;
  isPreviewing: boolean;
  isApplying: boolean;
}

interface StateRef {
  current: HookState;
}

interface SaveContext {
  projectId?: string;
  projectKey: string;
  stateRef: StateRef;
  setState: React.Dispatch<React.SetStateAction<HookState>>;
  load: () => Promise<void>;
}

interface ResourceLoadOptions {
  projectId?: string;
  projectKey: string;
  seq: number;
  signal: AbortSignal;
  seqRef: { current: number };
  setState: React.Dispatch<React.SetStateAction<HookState>>;
}

const MAP_MERGE_FIELDS = new Set([
  'pool_gates',
  'pool_usage_weights',
  'pool_concurrency_limits',
  'pool_allowed_roles',
  'pool_exclude_models',
  'pool_include_models',
  'pool_model_controls',
  'model_tier_overrides',
  'model_credit_multipliers',
  'audit_role_min_tiers',
  'scheduler_routing',
]);

function emptyState(key: string): HookState {
  return {
    key,
    summary: null,
    routing: null,
    presets: null,
    projectPatch: {},
    globalPatch: {},
    targetScope: 'project',
    previewResult: null,
    casConflict: null,
    saveStatus: null,
    error: null,
    routingError: null,
    presetsError: null,
    loadingSummary: false,
    loadingAux: false,
    isPreviewing: false,
    isApplying: false,
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function normalizeStringList(value: unknown): string[] {
  const items = Array.isArray(value) ? value : typeof value === 'string' ? value.split(',') : [];
  const out: string[] = [];
  for (const item of items) {
    if (typeof item !== 'string') continue;
    const text = item.trim();
    if (text && !out.includes(text)) out.push(text);
  }
  return out;
}

function normalizeControlEntry(raw: unknown): PoolModelControl {
  const record = isRecord(raw) ? raw : {};
  return {
    denied_models: normalizeStringList(record.denied_models),
    allowed_models: normalizeStringList(record.allowed_models),
    default_auto_call: record.default_auto_call !== false,
  };
}

function mergeMapField(base: Record<string, unknown>, patch: Record<string, unknown>): Record<string, unknown> {
  const out = { ...base };
  for (const [key, value] of Object.entries(patch)) {
    if (value === null) delete out[key];
    else out[key] = value;
  }
  return out;
}

function applyPatchToEffective(out: Record<string, unknown>, patch: Record<string, unknown>): void {
  for (const [key, value] of Object.entries(patch)) {
    if (MAP_MERGE_FIELDS.has(key) && isRecord(value)) {
      const base = isRecord(out[key]) ? (out[key] as Record<string, unknown>) : {};
      out[key] = mergeMapField(base, value);
    } else {
      out[key] = value;
    }
  }
}

export function mergeEffectiveConfig(
  summary: ControlCenterSummary | null,
  globalPatch: Record<string, unknown>,
  projectPatch: Record<string, unknown>,
): EffectiveSettingsConfig {
  const out: Record<string, unknown> = isRecord(summary?.effective_config)
    ? { ...(summary?.effective_config as Record<string, unknown>) }
    : {};
  applyPatchToEffective(out, globalPatch);
  applyPatchToEffective(out, projectPatch);
  return out as EffectiveSettingsConfig;
}

export function mergeEffectivePoolControls(
  summary: ControlCenterSummary | null,
  globalPatch: Record<string, unknown>,
  projectPatch: Record<string, unknown>,
): Record<string, PoolModelControl> {
  const entries: Record<string, PoolModelControl> = {};
  const base = isRecord(summary?.effective_pool_model_controls)
    ? summary?.effective_pool_model_controls ?? {}
    : {};
  for (const [pool, raw] of Object.entries(base)) entries[pool] = normalizeControlEntry(raw);
  for (const patch of [globalPatch, projectPatch]) {
    const controls = patch.pool_model_controls;
    if (!isRecord(controls)) continue;
    for (const [pool, raw] of Object.entries(controls)) {
      if (raw === null) delete entries[pool];
      else if (isRecord(raw)) entries[pool] = normalizeControlEntry({ ...(entries[pool] ?? {}), ...raw });
    }
  }
  return entries;
}

export function resolveTargetScopePoolControls(
  summary: ControlCenterSummary | null,
  globalPatch: Record<string, unknown>,
  projectPatch: Record<string, unknown>,
  targetScope: ConfigScope,
): Record<string, PoolModelControl> {
  const entries: Record<string, PoolModelControl> = {};
  const effective = isRecord(summary?.effective_pool_model_controls)
    ? summary?.effective_pool_model_controls ?? {}
    : {};
  const provenance = summary?.pool_model_controls_provenance ?? {};
  const patchControls = targetScope === 'global'
    ? globalPatch.pool_model_controls
    : projectPatch.pool_model_controls;
  const patchMap = isRecord(patchControls) ? patchControls : {};
  const poolIds = new Set<string>([...Object.keys(effective), ...Object.keys(patchMap)]);
  for (const pool of poolIds) {
    const prov = provenance[pool];
    const hideEffective = targetScope === 'global' && (prov === 'project' || prov === 'global+project');
    const base = hideEffective
      ? normalizeControlEntry({ denied_models: [], allowed_models: [], default_auto_call: true })
      : normalizeControlEntry(effective[pool]);
    const overlay = patchMap[pool];
    if (overlay === null) {
      delete entries[pool];
      continue;
    }
    entries[pool] = isRecord(overlay)
      ? normalizeControlEntry({ ...base, ...overlay })
      : base;
  }
  return entries;
}

function resolveScope(
  field: string,
  preferredScope: ConfigScope | undefined,
  defaultScope: ConfigScope,
): ConfigScope {
  if (GLOBAL_ONLY_CONFIG_FIELDS.has(field)) return 'global';
  if (PROJECT_ONLY_CONFIG_FIELDS.has(field)) return 'project';
  return preferredScope ?? defaultScope;
}

function pendingPatchFor(state: HookState): Record<string, unknown> {
  return state.targetScope === 'global' ? state.globalPatch : state.projectPatch;
}

function patchKeyFor(scope: ConfigScope): 'globalPatch' | 'projectPatch' {
  return scope === 'global' ? 'globalPatch' : 'projectPatch';
}

function mutateFor(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  updater: (state: HookState) => HookState,
): void {
  setState((prev) => updater(prev.key === projectKey ? prev : emptyState(projectKey)));
}

function applyIfCurrent(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  updater: (state: HookState) => HookState,
): void {
  setState((prev) => (prev.key === projectKey ? updater(prev) : prev));
}

function updateFieldImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  field: string,
  value: unknown,
  preferredScope?: ConfigScope,
): void {
  mutateFor(setState, projectKey, (state) => {
    const scope = resolveScope(field, preferredScope, state.targetScope);
    const nextPatch = { ...(scope === 'global' ? state.globalPatch : state.projectPatch) };
    if (value === undefined) delete nextPatch[field];
    else nextPatch[field] = value;
    if (scope === 'global') return { ...state, globalPatch: nextPatch, previewResult: null };
    return { ...state, projectPatch: nextPatch, previewResult: null };
  });
}

function updateMapEntriesImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  field: string,
  entries: Record<string, unknown>,
  preferredScope?: ConfigScope,
): void {
  mutateFor(setState, projectKey, (state) => {
    const scope = resolveScope(field, preferredScope, state.targetScope);
    const targetPatch = scope === 'global' ? state.globalPatch : state.projectPatch;
    const existing = isRecord(targetPatch[field]) ? targetPatch[field] : {};
    const nextField = { ...existing, ...entries };
    const nextPatch = { ...targetPatch, [field]: nextField };
    if (scope === 'global') return { ...state, globalPatch: nextPatch, previewResult: null };
    return { ...state, projectPatch: nextPatch, previewResult: null };
  });
}

function updateMapEntryImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  field: string,
  entryKey: string,
  value: unknown,
  preferredScope?: ConfigScope,
): void {
  updateMapEntriesImpl(setState, projectKey, field, { [entryKey]: value }, preferredScope);
}

function buildNextTierOverrides(
  state: HookState,
  modelKey: string,
  tier: CanonicalTier | '',
): Record<string, unknown> {
  const targetPatch = pendingPatchFor(state);
  const existing = isRecord(targetPatch.model_tier_overrides) ? targetPatch.model_tier_overrides : {};
  return { ...existing, [modelKey]: tier ? normalizeTierV2(tier) : null };
}

function buildNextTierMultipliers(
  state: HookState,
  tier: CanonicalTier,
  value: number | null,
): Record<string, unknown> {
  const targetPatch = pendingPatchFor(state);
  const existing = isRecord(targetPatch.model_credit_multipliers)
    ? targetPatch.model_credit_multipliers
    : {};
  return { ...existing, [tier]: value === null || !Number.isFinite(value) || value < 0 ? null : value };
}

function buildNextPoolControls(
  state: HookState,
  pool: string,
  partial: Partial<PoolModelControl>,
): Record<string, unknown> {
  const scope = state.targetScope;
  const targetPatch = scope === 'global' ? state.globalPatch : state.projectPatch;
  const existingMap = isRecord(targetPatch.pool_model_controls) ? targetPatch.pool_model_controls : {};
  const existingEntry = isRecord(existingMap[pool]) ? existingMap[pool] : {};
  const provenance = state.summary?.pool_model_controls_provenance?.[pool];
  const hideEffectiveBase = scope === 'global'
    && (provenance === 'project' || provenance === 'global+project');
  const summaryEntry = hideEffectiveBase
    ? normalizeControlEntry({ denied_models: [], allowed_models: [], default_auto_call: true })
    : normalizeControlEntry(state.summary?.effective_pool_model_controls?.[pool]);
  const denied = partial.denied_models ?? existingEntry.denied_models ?? summaryEntry.denied_models;
  const allowed = partial.allowed_models ?? existingEntry.allowed_models ?? summaryEntry.allowed_models;
  const autoRaw = partial.default_auto_call ?? existingEntry.default_auto_call;
  const nextEntry: PoolModelControl = {
    denied_models: normalizeStringList(denied),
    allowed_models: normalizeStringList(allowed),
    default_auto_call: typeof autoRaw === 'boolean' ? autoRaw : summaryEntry.default_auto_call,
  };
  return { ...existingMap, [pool]: nextEntry };
}

function updatePoolControlImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  pool: string,
  partial: Partial<PoolModelControl>,
): void {
  mutateFor(setState, projectKey, (state) => {
    if (
      state.targetScope === 'global'
      && state.summary?.pool_model_controls_provenance?.[pool] === 'global+project'
    ) {
      return state;
    }
    const map = buildNextPoolControls(state, pool, partial);
    const key = patchKeyFor(state.targetScope);
    const nextPatch = { ...state[key], pool_model_controls: map };
    return { ...state, [key]: nextPatch, previewResult: null };
  });
}

function togglePoolModelEnabledImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  pool: string,
  modelId: string,
  enabled: boolean,
): void {
  const target = modelId.trim();
  if (!target) return;
  mutateFor(setState, projectKey, (state) => {
    if (
      state.targetScope === 'global'
      && state.summary?.pool_model_controls_provenance?.[pool] === 'global+project'
    ) {
      return state;
    }
    const effective = mergeEffectiveConfig(state.summary, state.globalPatch, state.projectPatch);
    const scopedControls = resolveTargetScopePoolControls(
      state.summary, state.globalPatch, state.projectPatch, state.targetScope,
    );
    const current = scopedControls[pool] ?? { denied_models: [], allowed_models: [], default_auto_call: true };
    const nextDenied = enabled
      ? current.denied_models.filter((item) => item !== target)
      : (current.denied_models.includes(target) ? current.denied_models : [...current.denied_models, target]);
    const nextAllowed = enabled
      ? (current.allowed_models.length > 0 && !current.allowed_models.includes(target)
        ? [...current.allowed_models, target]
        : current.allowed_models)
      : current.allowed_models.filter((item) => item !== target);
    const map = buildNextPoolControls(state, pool, {
      denied_models: nextDenied,
      allowed_models: nextAllowed,
    });
    const key = patchKeyFor(state.targetScope);
    const nextPatch: Record<string, unknown> = { ...state[key], pool_model_controls: map };
    if (enabled) {
      const exclMap = isRecord(effective.pool_exclude_models)
        ? (effective.pool_exclude_models as Record<string, unknown>)
        : {};
      const poolExcl = normalizeStringList(exclMap[pool]);
      if (poolExcl.includes(target)) {
        const existingPatchExcl = isRecord(nextPatch.pool_exclude_models)
          ? (nextPatch.pool_exclude_models as Record<string, unknown>)
          : {};
        nextPatch.pool_exclude_models = {
          ...existingPatchExcl,
          [pool]: poolExcl.filter((item) => item !== target),
        };
      }
      const globalExcl = normalizeStringList(effective.exclude_models);
      if (globalExcl.includes(target)) {
        nextPatch.exclude_models = globalExcl.filter((item) => item !== target);
      }
    }
    return { ...state, [key]: nextPatch, previewResult: null };
  });
}

function updateModelTierOverrideImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  modelKey: string,
  tier: CanonicalTier | '',
): void {
  mutateFor(setState, projectKey, (state) => {
    const map = buildNextTierOverrides(state, modelKey, tier);
    const key = patchKeyFor(state.targetScope);
    const nextPatch = { ...state[key], model_tier_overrides: map };
    return { ...state, [key]: nextPatch, previewResult: null };
  });
}

function updateTierMultiplierImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  tier: CanonicalTier,
  value: number | null,
): void {
  mutateFor(setState, projectKey, (state) => {
    const map = buildNextTierMultipliers(state, tier, value);
    const key = patchKeyFor(state.targetScope);
    const nextPatch = { ...state[key], model_credit_multipliers: map };
    return { ...state, [key]: nextPatch, previewResult: null };
  });
}

function isCurrent(opts: ResourceLoadOptions): boolean {
  return opts.seq === opts.seqRef.current && !opts.signal.aborted;
}

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError';
}

async function loadSummaryResource(opts: ResourceLoadOptions): Promise<void> {
  try {
    const summary = await fetchControlCenterSummary(opts.projectId, opts.signal);
    if (!isCurrent(opts)) return;
    opts.setState((prev) => (prev.key === opts.projectKey ? { ...prev, summary, error: null } : prev));
  } catch (error) {
    if (!isCurrent(opts) || isAbortError(error)) return;
    opts.setState((prev) => (prev.key === opts.projectKey
      ? { ...prev, summary: null, error: describeApiError(error) }
      : prev));
  }
}

async function loadRoutingResource(opts: ResourceLoadOptions): Promise<void> {
  try {
    const routing = await fetchSchedulerRouting(opts.projectId, opts.signal);
    if (!isCurrent(opts)) return;
    opts.setState((prev) => (prev.key === opts.projectKey ? { ...prev, routing, routingError: null } : prev));
  } catch (error) {
    if (!isCurrent(opts) || isAbortError(error)) return;
    opts.setState((prev) => (prev.key === opts.projectKey
      ? { ...prev, routing: null, routingError: describeApiError(error) }
      : prev));
  }
}

async function loadPresetsResource(opts: ResourceLoadOptions): Promise<void> {
  try {
    const presets = await fetchPresets(opts.projectId, opts.signal);
    if (!isCurrent(opts)) return;
    opts.setState((prev) => (prev.key === opts.projectKey ? { ...prev, presets, presetsError: null } : prev));
  } catch (error) {
    if (!isCurrent(opts) || isAbortError(error)) return;
    opts.setState((prev) => (prev.key === opts.projectKey
      ? { ...prev, presets: null, presetsError: describeApiError(error) }
      : prev));
  }
}

function useConfigLoader(
  projectId: string | undefined,
  refreshToken: number | undefined,
  stateRef: StateRef,
  setState: React.Dispatch<React.SetStateAction<HookState>>,
): () => Promise<void> {
  const abortRef = React.useRef<AbortController | null>(null);
  const seqRef = React.useRef(0);
  const inFlightProjectRef = React.useRef<string | null>(null);
  const pendingRefreshRef = React.useRef(false);
  const lastLoadedProjectRef = React.useRef<string | null>(null);
  const load = React.useCallback(async () => {
    const projectKey = projectId ?? '';
    if (inFlightProjectRef.current === projectKey && abortRef.current && !abortRef.current.signal.aborted) {
      pendingRefreshRef.current = true;
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    inFlightProjectRef.current = projectKey;
    pendingRefreshRef.current = false;
    const seq = ++seqRef.current;
    setState((prev) => {
      const base = prev.key === projectKey ? prev : emptyState(projectKey);
      return { ...base, loadingSummary: true, loadingAux: true, error: null, routingError: null, presetsError: null };
    });
    const opts: ResourceLoadOptions = {
      projectId, projectKey, seq, signal: controller.signal, seqRef, setState,
    };
    await Promise.all([loadSummaryResource(opts), loadRoutingResource(opts), loadPresetsResource(opts)]);
    if (seq === seqRef.current) {
      inFlightProjectRef.current = null;
      if (!controller.signal.aborted) {
        setState((prev) => (prev.key === projectKey ? { ...prev, loadingSummary: false, loadingAux: false } : prev));
        if (pendingRefreshRef.current) {
          pendingRefreshRef.current = false;
          void load();
        }
      }
    }
  }, [projectId, setState]);
  React.useEffect(() => {
    const projectKey = projectId ?? '';
    const busy = stateRef.current.isApplying || stateRef.current.isPreviewing;
    if (lastLoadedProjectRef.current === projectKey && busy) return;
    lastLoadedProjectRef.current = projectKey;
    void load();
  }, [load, refreshToken, projectId, stateRef]);
  React.useEffect(() => () => {
    inFlightProjectRef.current = null;
    pendingRefreshRef.current = false;
    abortRef.current?.abort();
  }, [projectId]);
  return load;
}

function currentState(ctx: SaveContext): HookState {
  const raw = ctx.stateRef.current;
  return raw.key === ctx.projectKey ? raw : emptyState(ctx.projectKey);
}

function nonEmptyScopes(state: HookState): ConfigScope[] {
  const scopes: ConfigScope[] = [];
  if (Object.keys(state.projectPatch).length > 0) scopes.push('project');
  if (Object.keys(state.globalPatch).length > 0) scopes.push('global');
  return scopes;
}

function patchForScope(state: HookState, scope: ConfigScope): Record<string, unknown> {
  return scope === 'global' ? state.globalPatch : state.projectPatch;
}

function buildPreviewBundle(scoped: ScopedPreview[]): PreviewBundle {
  const changed_fields: ConfigChangedField[] = [];
  const warnings = new Set<string>();
  const conflicts: unknown[] = [];
  let allocation_preview: AllocationPreview | null = null;
  for (const item of scoped) {
    changed_fields.push(...(item.result.changed_fields ?? []));
    for (const warning of item.result.governance_warnings ?? []) {
      if (typeof warning === 'string') warnings.add(warning);
    }
    if (Array.isArray(item.result.control_conflicts)) conflicts.push(...item.result.control_conflicts);
    if (allocation_preview === null && item.result.allocation_preview) {
      allocation_preview = item.result.allocation_preview;
    }
  }
  return {
    scopes: scoped,
    changed_fields,
    governance_warnings: [...warnings],
    control_conflicts: conflicts,
    allocation_preview,
  };
}

function conflictFromError(error: ApiError, scope: ConfigScope): CasConflict {
  const body = error.body ?? {};
  const rawFields = body.governance_downgrade_fields;
  const fields = Array.isArray(rawFields)
    ? rawFields.filter((item): item is string => typeof item === 'string')
    : undefined;
  return {
    scope,
    code: error.code,
    message: error.message || '配置基线已更新，请重新加载最新配置',
    fields,
  };
}

async function performPreview(ctx: SaveContext): Promise<void> {
  const state = currentState(ctx);
  const scopes = nonEmptyScopes(state);
  if (scopes.length === 0) {
    mutateFor(ctx.setState, ctx.projectKey, (prev) => ({
      ...prev, saveStatus: { kind: 'info', message: '当前没有未保存的配置变更' },
    }));
    return;
  }
  mutateFor(ctx.setState, ctx.projectKey, (prev) => ({
    ...prev, isPreviewing: true, casConflict: null, saveStatus: null,
  }));
  let pendingScope: ConfigScope = scopes[0];
  try {
    const scoped: ScopedPreview[] = [];
    for (const scope of scopes) {
      pendingScope = scope;
      const result = await previewConfigPatch(scope, patchForScope(state, scope), ctx.projectId);
      scoped.push({ scope, result });
    }
    const bundle = buildPreviewBundle(scoped);
    applyIfCurrent(ctx.setState, ctx.projectKey, (prev) => ({
      ...prev, isPreviewing: false, previewResult: bundle, casConflict: null,
    }));
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) {
      const conflict = conflictFromError(error, pendingScope);
      applyIfCurrent(ctx.setState, ctx.projectKey, (prev) => ({
        ...prev, isPreviewing: false, previewResult: null, casConflict: conflict,
      }));
      return;
    }
    const message = `预览失败：${describeApiError(error)}`;
    applyIfCurrent(ctx.setState, ctx.projectKey, (prev) => ({
      ...prev, isPreviewing: false, previewResult: null, saveStatus: { kind: 'error', message },
    }));
  }
}

function clearScopePatch(state: HookState, scope: ConfigScope): HookState {
  if (scope === 'global') return { ...state, globalPatch: {} };
  return { ...state, projectPatch: {} };
}

function mergeAppliedSummary(
  state: HookState,
  scope: ConfigScope,
  result: {
    applied_sha256?: string | null;
    effective_config?: {
      effective?: EffectiveSettingsConfig;
      provenance?: Record<string, unknown>;
      project_sha256?: string | null;
      global_sha256?: string | null;
    };
  },
): HookState {
  const prevPatch = scope === 'global' ? state.globalPatch : state.projectPatch;
  const cleared = clearScopePatch(state, scope);
  if (!cleared.summary) return cleared;
  const cfg = result.effective_config;
  const nextPoolControls = isRecord(prevPatch.pool_model_controls)
    ? mergeEffectivePoolControls(
      cleared.summary,
      scope === 'global' ? prevPatch : {},
      scope === 'project' ? prevPatch : {},
    )
    : cleared.summary.effective_pool_model_controls;
  const nextSummary: ControlCenterSummary = {
    ...cleared.summary,
    effective_config: cfg?.effective ?? cleared.summary.effective_config,
    effective_pool_model_controls: nextPoolControls,
    provenance: cfg?.provenance ?? cleared.summary.provenance,
    project_sha256: cfg?.project_sha256 !== undefined
      ? cfg.project_sha256
      : (scope === 'project' && result.applied_sha256 !== undefined
        ? result.applied_sha256
        : cleared.summary.project_sha256),
    global_sha256: cfg?.global_sha256 !== undefined
      ? cfg.global_sha256
      : (scope === 'global' && result.applied_sha256 !== undefined
        ? result.applied_sha256
        : cleared.summary.global_sha256),
  };
  return { ...cleared, summary: nextSummary };
}

function appliedScopeLabels(scopes: ConfigScope[]): string {
  return scopes.map((scope) => (scope === 'global' ? '全局层' : '项目层')).join(' + ');
}

function matrixSyncNote(scope: ConfigScope, result: Record<string, unknown>): string | null {
  if (scope !== 'project') return null;
  const sync = result.matrix_sync;
  if (!isRecord(sync)) return null;
  const status = sync.status;
  if (typeof status !== 'string' || status === 'synced' || status === 'skipped') return null;
  const error = typeof sync.error === 'string' ? `（${sync.error}）` : '';
  return `能力矩阵同步：${status}${error}`;
}

async function applyScopes(
  ctx: SaveContext,
  state: HookState,
  scopes: ConfigScope[],
): Promise<{ applied: ConfigScope[]; failedScope: ConfigScope; failure: unknown; notes: string[] }> {
  const applied: ConfigScope[] = [];
  const notes: string[] = [];
  let failedScope: ConfigScope = scopes[0];
  for (const scope of scopes) {
    failedScope = scope;
    const latest = currentState(ctx);
    const expected = scope === 'project'
      ? latest.summary?.project_sha256 ?? null
      : latest.summary?.global_sha256 ?? null;
    try {
      const result = await applyConfigPatch(scope, patchForScope(state, scope), expected, ctx.projectId);
      applied.push(scope);
      const note = matrixSyncNote(scope, result as Record<string, unknown>);
      if (note) notes.push(note);
      if (scope === 'global' && result.applied === true && (result.changed_fields?.length ?? 0) === 0) {
        notes.push('全局默认层已写入（当前项目存在项目层覆盖，本页仍显示项目层生效值）');
      }
      applyIfCurrent(ctx.setState, ctx.projectKey, (prev) => mergeAppliedSummary(prev, scope, result));
    } catch (error) {
      return { applied, failedScope: scope, failure: error, notes };
    }
  }
  return { applied, failedScope, failure: null, notes };
}

async function performApply(ctx: SaveContext): Promise<void> {
  const state = currentState(ctx);
  const scopes = nonEmptyScopes(state);
  if (scopes.length === 0) {
    mutateFor(ctx.setState, ctx.projectKey, (prev) => ({
      ...prev, saveStatus: { kind: 'info', message: '当前没有未保存的配置变更' },
    }));
    return;
  }
  if (!state.summary) {
    mutateFor(ctx.setState, ctx.projectKey, (prev) => ({
      ...prev, saveStatus: { kind: 'error', message: '配置摘要尚未加载，无法保存' },
    }));
    return;
  }
  mutateFor(ctx.setState, ctx.projectKey, (prev) => ({
    ...prev, isApplying: true, casConflict: null, saveStatus: null,
  }));
  const outcome = await applyScopes(ctx, state, scopes);
  if (outcome.failure) {
    const conflict = outcome.failure instanceof ApiError && outcome.failure.status === 409
      ? conflictFromError(outcome.failure, outcome.failedScope)
      : null;
    const message = `保存失败：${describeApiError(outcome.failure)}`;
    applyIfCurrent(ctx.setState, ctx.projectKey, (prev) => ({
      ...prev,
      isApplying: false,
      casConflict: conflict,
      saveStatus: conflict ? null : { kind: 'error', message },
    }));
    if (outcome.applied.length > 0) void ctx.load();
    return;
  }
  const scopeText = appliedScopeLabels(outcome.applied);
  const suffix = outcome.notes.length > 0 ? ` · ${outcome.notes.join('；')}` : '';
  applyIfCurrent(ctx.setState, ctx.projectKey, (prev) => ({
    ...prev,
    isApplying: false,
    previewResult: null,
    casConflict: null,
    saveStatus: { kind: 'success', message: `已保存并生效（${scopeText}）${suffix}` },
  }));
  await ctx.load();
}

function discardImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
): void {
  mutateFor(setState, projectKey, (prev) => ({
    ...prev,
    projectPatch: {},
    globalPatch: {},
    previewResult: null,
    casConflict: null,
    saveStatus: null,
  }));
}

function reloadImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
): void {
  applyIfCurrent(setState, projectKey, (prev) => ({
    ...prev,
    previewResult: null,
    casConflict: null,
    saveStatus: null,
    error: null,
  }));
}

function setTargetScopeImpl(
  setState: React.Dispatch<React.SetStateAction<HookState>>,
  projectKey: string,
  scope: ConfigScope,
): void {
  mutateFor(setState, projectKey, (state) => (
    state.targetScope === scope ? state : { ...state, targetScope: scope }
  ));
}

function useConfigActions(ctx: SaveContext) {
  const { projectKey, setState, load } = ctx;
  const updateField = React.useCallback(
    (field: string, value: unknown, preferredScope?: ConfigScope) =>
      updateFieldImpl(setState, projectKey, field, value, preferredScope),
    [projectKey, setState],
  );
  const updateMapEntry = React.useCallback(
    (field: string, entryKey: string, value: unknown, preferredScope?: ConfigScope) =>
      updateMapEntryImpl(setState, projectKey, field, entryKey, value, preferredScope),
    [projectKey, setState],
  );
  const updateMapEntries = React.useCallback(
    (field: string, entries: Record<string, unknown>, preferredScope?: ConfigScope) =>
      updateMapEntriesImpl(setState, projectKey, field, entries, preferredScope),
    [projectKey, setState],
  );
  const updatePoolControl = React.useCallback(
    (pool: string, partial: Partial<PoolModelControl>) =>
      updatePoolControlImpl(setState, projectKey, pool, partial),
    [projectKey, setState],
  );
  const togglePoolModelEnabled = React.useCallback(
    (pool: string, modelId: string, enabled: boolean) =>
      togglePoolModelEnabledImpl(setState, projectKey, pool, modelId, enabled),
    [projectKey, setState],
  );
  const updateModelTierOverride = React.useCallback(
    (modelKey: string, tier: CanonicalTier | '') =>
      updateModelTierOverrideImpl(setState, projectKey, modelKey, tier),
    [projectKey, setState],
  );
  const updateTierMultiplier = React.useCallback(
    (tier: CanonicalTier, value: number | null) =>
      updateTierMultiplierImpl(setState, projectKey, tier, value),
    [projectKey, setState],
  );
  const setTargetScope = React.useCallback(
    (scope: ConfigScope) => setTargetScopeImpl(setState, projectKey, scope),
    [projectKey, setState],
  );
  const runPreview = React.useCallback(() => performPreview(ctx), [ctx]);
  const runApply = React.useCallback(() => performApply(ctx), [ctx]);
  const discardPatches = React.useCallback(
    () => discardImpl(setState, projectKey),
    [projectKey, setState],
  );
  const reload = React.useCallback(() => {
    reloadImpl(setState, projectKey);
    void load();
  }, [load, projectKey, setState]);
  return {
    updateField,
    updateMapEntry,
    updateMapEntries,
    updatePoolControl,
    togglePoolModelEnabled,
    updateModelTierOverride,
    updateTierMultiplier,
    setTargetScope,
    runPreview,
    runApply,
    discardPatches,
    reload,
  };
}

export function useSettingsConfig(
  projectId?: string,
  refreshToken?: number,
): UseSettingsConfigResult {
  const projectKey = projectId ?? '';
  const [state, setState] = React.useState<HookState>(() => emptyState(projectKey));
  const stateRef = React.useRef(state);
  stateRef.current = state;
  const load = useConfigLoader(projectId, refreshToken, stateRef, setState);
  const ctx = React.useMemo<SaveContext>(
    () => ({ projectId, projectKey, stateRef, setState, load }),
    [projectId, projectKey, load, setState],
  );
  const actions = useConfigActions(ctx);
  const active = state.key === projectKey ? state : emptyState(projectKey);
  const effective = React.useMemo(
    () => mergeEffectiveConfig(active.summary, active.globalPatch, active.projectPatch),
    [active.summary, active.globalPatch, active.projectPatch],
  );
  const effectivePoolModelControls = React.useMemo(
    () => mergeEffectivePoolControls(active.summary, active.globalPatch, active.projectPatch),
    [active.summary, active.globalPatch, active.projectPatch],
  );
  const scopedPoolModelControls = React.useMemo(
    () => resolveTargetScopePoolControls(
      active.summary,
      active.globalPatch,
      active.projectPatch,
      active.targetScope,
    ),
    [active.summary, active.globalPatch, active.projectPatch, active.targetScope],
  );
  const isPoolControlGlobalLocked = React.useCallback(
    (pool: string) => active.targetScope === 'global'
      && active.summary?.pool_model_controls_provenance?.[pool] === 'global+project',
    [active.summary, active.targetScope],
  );
  const pendingProjectCount = Object.keys(active.projectPatch).length;
  const pendingGlobalCount = Object.keys(active.globalPatch).length;
  return {
    projectId,
    summary: active.summary,
    routing: active.routing,
    presets: active.presets,
    effective,
    effectivePoolModelControls,
    scopedPoolModelControls,
    isPoolControlGlobalLocked,
    projectPatch: active.projectPatch,
    globalPatch: active.globalPatch,
    targetScope: active.targetScope,
    previewResult: active.previewResult,
    casConflict: active.casConflict,
    saveStatus: active.saveStatus,
    error: active.error,
    routingError: active.routingError,
    presetsError: active.presetsError,
    loading: active.loadingSummary,
    loadingAux: active.loadingAux,
    isPreviewing: active.isPreviewing,
    isApplying: active.isApplying,
    isDirty: pendingProjectCount + pendingGlobalCount > 0,
    pendingProjectCount,
    pendingGlobalCount,
    redacted: active.summary?.redacted === true || active.summary?.viewer === true,
    ...actions,
  };
}
