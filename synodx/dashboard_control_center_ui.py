"""Pool-card model policy client for the control center."""

from .dashboard_control_center_layout import (
    get_control_center_css,
    render_control_center_panel_html as _render_layout_panel_html,
)

def render_control_center_panel_html() -> str:
    return _render_layout_panel_html()


_JS = r"""(function () {
  "use strict";
  const CANONICAL_TIERS = ["tier_s1", "tier_s2", "tier_s3", "tier_e1", "tier_e2", "tier_e3"];
  const TIER_LABELS = {
    tier_s1: "S1 · 顶级旗舰 (tier_s1)",
    tier_s2: "S2 · 次级审监 (tier_s2)",
    tier_s3: "S3 · 基础审监 (tier_s3)",
    tier_e1: "E1 · 复杂架构 (tier_e1)",
    tier_e2: "E2 · 标准实现 (tier_e2)",
    tier_e3: "E3 · 轻量高频 (tier_e3)"
  };
  const TIER_BEARING_FIELDS = ["model_tier_overrides", "model_credit_multipliers", "audit_role_min_tiers", "degraded_audit_fallback_tiers"];
  function normalizeTierValue(raw, taxonomyVersion = 2) {
    const text = String(raw == null ? "" : raw).trim();
    if (!text) return "";
    if (Number(taxonomyVersion) === 1) {
      if (text === "tier_s") return "tier_s2";
      if (text === "tier_s2") return "tier_s3";
    } else if (text === "tier_s") {
      return "tier_s2";
    }
    return CANONICAL_TIERS.indexOf(text) >= 0 ? text : "";
  }
  function tierDisplayLabel(raw, taxonomyVersion = 2) {
    const norm = normalizeTierValue(raw, taxonomyVersion);
    return norm && TIER_LABELS[norm] ? TIER_LABELS[norm] : "分级未知";
  }
  function normalizeTierOverrideMap(raw, taxonomyVersion = 2) {
    const source = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {}, out = {};
    Object.keys(source).forEach((model) => {
      const norm = normalizeTierValue(source[model], taxonomyVersion);
      if (model && norm) out[String(model)] = norm;
    });
    return out;
  }
  function canonicalizeCreditMultiplierKeys(raw, taxonomyVersion = 2) {
    const source = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {}, out = {}, aliases = [];
    Object.keys(source).forEach((key) => {
      const isTierKey = key === "tier_s" || CANONICAL_TIERS.indexOf(key) >= 0;
      const normKey = isTierKey ? normalizeTierValue(key, taxonomyVersion) : String(key);
      if (!normKey) return;
      if (isTierKey && normKey !== key) aliases.push([normKey, source[key]]);
      else out[normKey] = source[key];
    });
    aliases.forEach(([key, value]) => { if (!Object.prototype.hasOwnProperty.call(out, key)) out[key] = value; });
    return out;
  }
  function normalizeCreditMultiplierMap(raw, taxonomyVersion = 2) {
    const source = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {}, numeric = {};
    Object.keys(source).forEach((key) => {
      const value = source[key];
      if (typeof value === "number" && Number.isFinite(value)) numeric[key] = value;
    });
    return canonicalizeCreditMultiplierKeys(numeric, taxonomyVersion);
  }
  function withTierTaxonomyVersion(patch) {
    if (!patch || typeof patch !== "object" || Array.isArray(patch)) return patch;
    const hasTierField = TIER_BEARING_FIELDS.some((field) => Object.prototype.hasOwnProperty.call(patch, field));
    if (!hasTierField) return patch;
    return {...patch, tier_taxonomy_version: 2};
  }
  function matrixSyncSuffix(ms) {
    if (!ms || typeof ms !== "object") return "";
    if (ms.status === "synced") return " · 能力矩阵已同步";
    if (ms.status === "skipped") return " · 能力矩阵未启用同步";
    return " · ⚠️ 配置已保存（请勿重复提交），但能力矩阵同步失败（" + String(ms.error || ms.status || "unknown") + "），请点击配置中心「扫描模型」重试同步";
  }
  const digests = {project: null, global: null}, applyNotices = new Map();
  let previewSha = undefined, currentEffectiveDigest = "", lastPatch = null, lastPatchProject = "", baseSnap = null, hasProjectSha = false;
  let lastPreviewOp = null, lastPreviewRev = -1, lastPreviewGen = -1;
  let dirty = false, revision = 0, generation = 0, loaded = false, syncingPolicy = false, scanSeq = 0;
  const acl = {include: {}, exclude: {}, prefer: {}}, byId = (id) => document.getElementById(id);
  const applyingOps = new Map(), isApplying = (p = activeProject()) => applyingOps.has(p);
  const okSha = v => typeof v === "string" && /^[0-9a-f]{64}$/.test(v);
  const savingOps = new Map(), isSaving = (p = activeProject()) => savingOps.has(p);
  let poolGates = {}, poolWeights = {}, scanModels = [], scanPools = [], scanProbes = {}, probeTimer = 0, tierOverrides = {}, creditMultipliers = {}, creditRaw = {}, addRaw = {}, lastProvenance = {}, draftTiers = {}, draftCreds = {}, draftGates = {}, draftWeights = {};
  let poolModelControls = {}, effectivePoolModelControls = {}, poolModelControlsProvenance = {}, scalarInputs = {cost_tolerance_ratio: "", advisory_paid_cost_cap_ratio: ""};
  let activePoolTab = "";
  let poolAllowedRoles = {}, poolRolesBad = false;
  const poolRolesHints = {};
  const COARSE_ROLES = ["EXEC", "REVIEW", "SUP", "ADVISORY"];
  let analyticsSeq = 0, analyticsPendingLoad = false, analyticsWindowLoaded = false, activeAnalyticsTab = "pool", lastAnalyticsData = null, lastCostReport = null, lastAnalyticsFailed = false, policyLocked = true;
  const poolSearch = {}, poolLatestOnly = {};
  const resetDraftMaps = () => { draftTiers = {}; draftCreds = {}; draftGates = {}; draftWeights = {}; addRaw = {}; };
  const baseGate = p => baseSnap?.cfg?.pool_gates && Object.hasOwn(baseSnap.cfg.pool_gates, p) ? !!baseSnap.cfg.pool_gates[p] : Boolean(baseSnap?.raw?.default_pool_enabled ?? true);
  const baseWeight = p => baseSnap?.cfg?.pool_usage_weights?.[p] ?? 1, baseTier = m => baseSnap?.cfg?.model_tier_overrides?.[m] ?? null, baseCred = m => baseSnap?.cfg?.model_credit_multipliers?.[m] ?? null;
  function esc(value) { return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[ch])); }
  function token() { const node = document.querySelector('meta[name="coop-session-token"]'); return node && node.content ? node.content : ""; }
  function deviceToken() { try { return localStorage.getItem("synodx_device_token") || sessionStorage.getItem("synodx_device_token") || ""; } catch (error) { try { return sessionStorage.getItem("synodx_device_token") || ""; } catch (ignored) { return ""; } } }
  function headers(json) {
    const out = {Accept: "application/json"};
    const session = token(), device = session ? "" : deviceToken();
    if (json) out["Content-Type"] = "application/json";
    if (session) out["X-Synodx-Session-Token"] = session; else if (device) out.Authorization = "Bearer " + device;
    return out;
  }
  async function request(path, body) {
    const response = await fetch(path, {
      method: body == null ? "GET" : "POST", credentials: "same-origin",
      headers: headers(body != null), body: body == null ? undefined : JSON.stringify(body), cache: "no-store"
    });
    const payload = await response.json();
    if (!response.ok || !payload || typeof payload !== "object" || Array.isArray(payload) || payload.ok === false || payload.error != null) {
      throw new Error(payload?.error || String(response.status || "invalid_response"));
    }
    return payload;
  }
  function corePayload(res) {
    if (!res || typeof res !== "object") return null;
    if (res.aborted || res.stale || res.ok === false) return null;
    const wrapped = Object.prototype.hasOwnProperty.call(res, "data") &&
      (Object.prototype.hasOwnProperty.call(res, "ok") ||
       Object.prototype.hasOwnProperty.call(res, "status") ||
       Object.prototype.hasOwnProperty.call(res, "aborted") ||
       Object.prototype.hasOwnProperty.call(res, "stale"));
    const payload = wrapped ? res.data : res;
    return payload && typeof payload === "object" && !Array.isArray(payload) ? payload : null;
  }
  async function coreRequest(path, scopeKey) {
    const core = window.__coopCore;
    if (core && typeof core.requestJson === "function") {
      return corePayload(await core.requestJson("GET", path, { scopeKey: scopeKey }));
    }
    return await request(path);
  }
  function writeText(id, value) { const node = byId(id); if (node) node.textContent = value == null ? "" : String(value); }
  function gateLabel(model, pools) { const pool = (pools || []).find((item) => String(item.pool || "") === String(model.pool || "")); const open = pool ? pool.enabled !== false : effectivePoolOpen(String(model.pool || "")); return !open ? "closed" : model.available === false ? "unavailable" : "open"; }
  function listsOf(value) { const out = {}, source = value && typeof value === "object" && !Array.isArray(value) ? value : {}; Object.keys(source).forEach((key) => { const row = source[key], arr = Array.isArray(row) ? row.map((item) => String(item).trim()).filter(Boolean) : splitList(row); if (arr.length) out[String(key)] = arr; }); return out; }
  function writePrefer() { const node = byId("cfg-pool-preferred-models"); if (node) node.value = JSON.stringify(acl.prefer || {}, null, 2); }
  const unique = values => [...new Set(values.map(v => String(v || "").trim()).filter(Boolean))], poolName = item => item.pool || item.runtime || item.name;
  const SCALARS = ["ranking_preference", "allowed_model_sources", "include_models", "exclude_models", "quorum_min_reviewers", "quorum_min_supervisors", "cost_balance_mode", "public_prior_path", "probe_budget_per_dispatch", "allowed_audit_granularities", "advisory_seats_enabled", "advisory_seat_count", "audit_quorum_shortage_strategy", "plan_cross_review_mode", "cost_tolerance_ratio", "advisory_paid_cost_cap_ratio"];
  const MAPS = ["pool_include_models", "pool_exclude_models", "pool_preferred_models", "pool_gates", "pool_usage_weights", "model_tier_overrides", "model_credit_multipliers", "pool_allowed_roles", "pool_model_controls"];
  function poolNames() { return unique([...scanPools.map(poolName), ...scanModels.map(poolName), ...Object.keys(poolAllowedRoles || {}), ...[...Object.values(acl), poolGates, poolWeights, poolModelControls, effectivePoolModelControls].flatMap(Object.keys)]); }
  const isPoolEnabled = pool => Object.hasOwn(poolGates, pool) ? !!poolGates[pool] : (scanPools.find(item => poolName(item) === pool)?.configured_enabled ?? (baseSnap?.raw?.default_pool_enabled !== false)), clock = value => new Date(value).toTimeString().slice(0, 8);
  function effectivePoolOpen(pool) { return baseSnap?.raw?.enforce_pool_gates === false || isPoolEnabled(pool); }
  function gateHint(pool) { return (effectivePoolOpen(pool) !== isPoolEnabled(pool) ? '<span class="tier-pill">总开关未启用·实际放行</span>' : "") + (!Object.hasOwn(baseSnap?.raw?.pool_gates || {}, pool) && baseSnap?.raw?.default_pool_enabled === false && !isPoolEnabled(pool) ? '<span class="tier-pill">默认停用策略</span>' : ""); }
  function probeBadge(pool) { const probe = scanProbes[pool]; if (!probe) return '<span class="probe-badge none">未配置探测（使用本地清单）</span>'; return probe.status === "ok" ? '<span class="probe-badge ok">实时探测 · ' + clock(probe.probed_at) + " · " + (probe.model_count == null ? 0 : probe.model_count) + " 个模型</span>" : '<span class="probe-badge err">探测失败：' + esc(probe.error || probe.status) + "</span>"; }
  function modelNames(pool) { return unique(scanModels.filter(item => poolName(item) === pool).map(item => item.model_id).concat(Object.values(acl).flatMap(map => map[pool] || []))); }
  function hasMember(pool, kind, model) { return (acl[kind][pool] || []).map(String).indexOf(String(model)) >= 0; }
  function putMember(pool, kind, model) { const list = (acl[kind][pool] || []).slice(); if (!hasMember(pool, kind, model)) list.push(String(model)); acl[kind][pool] = list; }
  function dropMember(pool, kind, model) { const list = (acl[kind][pool] || []).filter((item) => String(item) !== String(model)); if (list.length) acl[kind][pool] = list; else delete acl[kind][pool]; }
  function splitControlModels(value) { return Array.isArray(value) ? unique(value) : splitList(value); }
  function poolControlEntry(pool) {
    const raw = poolModelControls && typeof poolModelControls === "object" ? poolModelControls[pool] : null;
    const src = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
    return {
      denied_models: splitControlModels(src.denied_models || []),
      allowed_models: splitControlModels(src.allowed_models || []),
      default_auto_call: src.default_auto_call !== false
    };
  }
  function setPoolControlField(pool, key, value) {
    const next = poolControlEntry(pool);
    next[key] = value;
    if (!next.denied_models.length && !next.allowed_models.length && next.default_auto_call !== false) delete poolModelControls[pool];
    else poolModelControls[pool] = next;
  }
  function readPoolModelControls() {
    const out = {};
    Object.keys(poolModelControls || {}).forEach((pool) => {
      const entry = poolControlEntry(pool);
      if (entry.denied_models.length || entry.allowed_models.length || entry.default_auto_call === false) out[pool] = entry;
    });
    const nodes = (document.querySelectorAll ? document.querySelectorAll('#cc-pool-model-matrix input[data-pmc-denied]') : null) || [];
    nodes.forEach((node) => {
      const pool = node.getAttribute ? node.getAttribute("data-pool") : null;
      if (!pool) return;
      const panel = node.closest ? node.closest('[data-pool-controls-panel="1"]') : null;
      const allowedNode = panel && panel.querySelector ? panel.querySelector('input[data-pmc-allowed]') : null;
      const autoNode = panel && panel.querySelector ? panel.querySelector('input[data-pmc-auto]') : null;
      const denied = unique(splitList(node.value));
      const allowed = allowedNode ? unique(splitList(allowedNode.value)) : [];
      const auto = autoNode ? !!autoNode.checked : true;
      if (denied.length || allowed.length || !auto) out[pool] = {denied_models: denied, allowed_models: allowed, default_auto_call: auto};
      else delete out[pool];
    });
    return out;
  }
  function tokenMatchesGroup(tok, group) {
    if (group === "EXEC") return tok === "EXEC" || tok.startsWith("EXEC-");
    if (group === "REVIEW") return tok === "REVIEW" || tok.startsWith("REVIEW-") || tok === "AUDIT";
    if (group === "SUP") return tok === "SUP" || tok.startsWith("SUP-") || tok === "AUDIT";
    if (group === "ADVISORY") return tok === "ADVISORY" || tok.startsWith("ADVISORY-");
    return false;
  }
  function poolRoleRules(pool) {
    const rules = poolAllowedRoles && typeof poolAllowedRoles === "object" ? poolAllowedRoles[pool] : null;
    return Array.isArray(rules) ? rules : [];
  }
  function rolesGroupChecked(pool, group) {
    const rules = poolRoleRules(pool);
    return rules.length ? rules.some((tok) => tokenMatchesGroup(tok, group)) : true;
  }
  function rolesDetailHtml(pool) {
    const rules = poolRoleRules(pool);
    if (!rules.length || rules.every((tok) => COARSE_ROLES.indexOf(tok) >= 0)) return "";
    return '<p class="muted" data-pool-roles-detail="1">生效细粒度规则：' + rules.map(esc).join(", ") + "</p>";
  }
  function poolAllowedRolesGroupHtml(pool) {
    const p = esc(pool), hint = esc(poolRolesHints[pool] || "");
    const boxes = COARSE_ROLES.map((g) => '<label class="pick"><input type="checkbox" data-pool="' + p + '" data-pool-role="' + g + '"' + (rolesGroupChecked(pool, g) ? " checked" : "") + "> " + g + "</label>").join("");
    return '<div class="pool-allowed-roles-group" data-pool-roles-group="1" data-pool="' + p + '">'
      + '<p class="model-label">允许角色（项目级 pool_allowed_roles）</p>'
      + boxes + rolesDetailHtml(pool)
      + '<div class="muted" data-pool-roles-hint="1">' + hint + "</div></div>";
  }
  function poolControlHtml(pool) {
    const p = esc(pool), entry = poolControlEntry(pool);
    const eff = effectivePoolModelControls && typeof effectivePoolModelControls === "object" ? effectivePoolModelControls[pool] : null;
    const layer = String((poolModelControlsProvenance || {})[pool] || (lastProvenance || {}).pool_model_controls || "default");
    const effDenied = eff && Array.isArray(eff.denied_models) && eff.denied_models.length ? eff.denied_models.map(esc).join(", ") : "无";
    const effAllowed = eff && Array.isArray(eff.allowed_models) && eff.allowed_models.length ? eff.allowed_models.map(esc).join(", ") : "不限";
    const effHint = eff && typeof eff === "object" ? '<p class="muted" data-pmc-effective="1">生效视图（effective_pool_model_controls）：禁用 ' + effDenied + " · 仅允许 " + effAllowed + " · 默认自动调用 " + (eff.default_auto_call === false ? "关闭" : "开启") + "</p>" : "";
    return '<div class="pool-model-controls" data-pool-controls-panel="1" data-pool="' + p + '">'
      + '<p class="model-label">池模型控制（pool_model_controls）· 来源层 provenance：' + esc(layer) + "</p>" + effHint
      + '<div class="pmc-inputs-grid">'
      + '<label class="adv"><span>显式禁用模型（denied_models）</span><input type="text" data-pool="' + p + '" data-pmc-denied="1" value="' + esc(entry.denied_models.join(", ")) + '"></label>'
      + '<label class="adv"><span>仅允许白名单（allowed_models）</span><input type="text" data-pool="' + p + '" data-pmc-allowed="1" value="' + esc(entry.allowed_models.join(", ")) + '"></label>'
      + "</div>"
      + '<label class="pick"><input type="checkbox" data-pool="' + p + '" data-pmc-auto="1"' + (entry.default_auto_call === false ? "" : " checked") + "> 允许默认自动调用（default_auto_call）</label>"
      + poolAllowedRolesGroupHtml(pool) + "</div>";
  }
  function clearPreviewOnly() { revision++; lastPatch = null; lastPatchProject = ""; lastPreviewOp = null; lastPreviewRev = -1; lastPreviewGen = -1; previewSha = undefined; setApplyEnabled(false); const align = byId("cfg-alignment-preview"); if (align) align.innerHTML = ""; }
  function invalidatePreview() {
    if (loaded && baseSnap) {
      try {
        const full = buildFullPolicy(), diff = diffPolicy(full, baseSnap.cfg);
        dirty = Object.keys(diff).length > 0;
        if (!dirty) resetDraftMaps();
      } catch (error) { dirty = true; }
    } else { dirty = true; }
    clearPreviewOnly();
    const note = applyNotices.get(activeProject()); if (!note?.failed) applyNotices.delete(activeProject());
    showPolicy(note?.failed ? note.msg : "");
  }
  function touchAcl() { writePrefer(); renderMatrix(); renderRoleSelectors(); invalidatePreview(); }
  function pickDefault(pool, model) { acl.prefer[pool] = [String(model)].concat((acl.prefer[pool] || []).filter((item) => String(item) !== String(model))); dropMember(pool, "exclude", model); grantInclude(pool, model); touchAcl(); }
  function grantInclude(pool, model) { if ((acl.include[pool] || []).length && !hasMember(pool, "include", model)) putMember(pool, "include", model); }
  function setEnabled(pool, model, on) { if (on) { dropMember(pool, "exclude", model); grantInclude(pool, model); } else { putMember(pool, "exclude", model); dropMember(pool, "prefer", model); } touchAcl(); }
  function addModel(pool, raw) { const model = String(raw || "").trim(); if ((loaded || syncingPolicy) && model && modelNames(pool).indexOf(model) < 0) { delete addRaw[pool]; acl.prefer[pool] = (acl.prefer[pool] || []).concat([model]); touchAcl(); } }
  function modelInfo(pool, model) { return scanModels.find(item => item.model_id === model && (item.pool || item.runtime) === pool) || {}; }
  function modelGenStatus(pool, model) { return String(modelInfo(pool, model).generation_status || ""); }
  function modelFamilyLabel(pool, model) {
    const row = modelInfo(pool, model), fam = String(row.origin_family || row.declared_family || "").trim();
    if (!fam || ["unknown", "configured-pool", "local-runtime"].indexOf(fam.toLowerCase()) >= 0) return "其他 / 未分组";
    return fam;
  }
  function genBadgeHtml(status) {
    if (status === "latest_flagship") return '<span class="gen-pill latest">最新代</span>';
    if (status === "latest_fast") return '<span class="gen-pill fast">新版高速</span>';
    if (status === "legacy") return '<span class="gen-pill legacy">旧版</span>';
    return "";
  }
  function genShortLabel(status) { return status === "latest_flagship" ? "最新代" : status === "latest_fast" ? "新版高速" : status === "legacy" ? "旧版" : "未分代"; }
  function genOrder(status) { return status === "latest_flagship" ? 0 : status === "latest_fast" ? 1 : status === "legacy" ? 3 : 2; }
  function tierInfo(pool, model) {
    const p = esc(pool), m = esc(model), row = modelInfo(pool, model), override = normalizeTierValue(tierOverrides[model] || ""), derived = normalizeTierValue(override || row.capability_tier);
    const isExec = derived && derived.indexOf("tier_e") === 0, isAudit = derived && derived.indexOf("tier_s") === 0;
    const badge = isExec ? '<span class="tier-pill exec">执行档 ' + esc(tierDisplayLabel(derived)) + '</span>' : isAudit ? '<span class="tier-pill audit">审监档 ' + esc(tierDisplayLabel(derived)) + '</span>' : '<span class="tier-pill">分级未知</span>';
    const options = [""].concat(CANONICAL_TIERS).map((value) => '<option value="' + value + '"' + (override === value ? " selected" : "") + ">" + (value === "" ? "自动（探针）" : esc(tierDisplayLabel(value))) + "</option>").join("");
    return badge + '<select data-tier-override="1" data-pool="' + p + '" data-model="' + m + '" aria-label="模型分级覆盖">' + options + "</select>";
  }
  function creditInput(model) { const value = Object.hasOwn(creditRaw, model) ? creditRaw[model] : (creditMultipliers[model] == null ? "" : creditMultipliers[model]); return '<label class="pick credit-in">credit<input type="number" min="0" step="any" data-credit-model="1" data-model="' + esc(model) + '" value="' + esc(value) + '" placeholder="未设置"></label>'; }
  function modelLine(pool, model) {
    const p = esc(pool), m = esc(model), on = !hasMember(pool, "exclude", model), picked = String((acl.prefer[pool] || [])[0] || "") === String(model), probe = scanProbes[pool];
    const status = modelGenStatus(pool, model), fam = modelFamilyLabel(pool, model);
    const q = String(poolSearch[pool] || "").trim().toLowerCase(), latestOnly = !!poolLatestOnly[pool];
    const filteredOut = (latestOnly && status === "legacy") || (!!q && model.toLowerCase().indexOf(q) < 0 && fam.toLowerCase().indexOf(q) < 0);
    const radio = '<input type="radio" name="default-model-' + p + '" data-pool-default="1" data-pool="' + p + '" data-model="' + m + '"' + (picked ? " checked" : "") + ">";
    const box = '<input type="checkbox" data-model-enabled="1" data-pool="' + p + '" data-model="' + m + '"' + (on ? " checked" : "") + ">", row = modelInfo(pool, model);
    const marks = (row.label && row.label !== row.model_id ? '<span class="model-lbl">' + esc(row.label) + "</span>" : "") + (picked ? '<span class="default-pill">默认</span>' : "") + (probe && probe.default_model === model ? '<span class="tool-def">工具默认</span>' : "");
    const main = '<div class="model-main">' + genBadgeHtml(status) + '<span class="model-id">' + esc(model) + marks + "</span></div>";
    const controls = '<div class="model-controls">' + tierInfo(pool, model) + creditInput(model) + '<label class="pick">' + radio + '默认模型</label><label class="ena">可用<span class="switch sm">' + box + "<span></span></span></label></div>";
    return '<div class="model-row' + (on ? "" : " is-disabled") + (status === "legacy" ? " is-legacy" : "") + (filteredOut ? " is-filtered-out" : "") + '">' + main + controls + "</div>";
  }
  function familySectionsHtml(pool, names) {
    const groups = {};
    names.forEach((model) => { const fam = modelFamilyLabel(pool, model); (groups[fam] || (groups[fam] = [])).push(model); });
    const keys = Object.keys(groups).sort((a, b) => {
      const ao = a === "其他 / 未分组", bo = b === "其他 / 未分组";
      return ao === bo ? (a < b ? -1 : a > b ? 1 : 0) : (ao ? 1 : -1);
    });
    return keys.map((fam) => {
      const members = groups[fam].slice().sort((x, y) => {
        const d = genOrder(modelGenStatus(pool, x)) - genOrder(modelGenStatus(pool, y));
        return d || (x < y ? -1 : x > y ? 1 : 0);
      });
      const enabled = members.filter((m) => !hasMember(pool, "exclude", m)).length;
      const latest = members.map((m) => modelInfo(pool, m).family_latest_version).find((v) => !!v);
      const meta = (latest ? "最新 v" + esc(latest) + " · " : "") + enabled + "/" + members.length;
      return '<section class="family-group"><header class="family-head"><span>' + esc(fam) + '</span><span class="family-meta">' + meta + "</span></header>" + members.map((m) => modelLine(pool, m)).join("") + "</section>";
    }).join("");
  }
  function disableLegacyModels(pool) {
    let changed = false;
    modelNames(pool).forEach((m) => {
      if (modelGenStatus(pool, m) === "legacy" && !hasMember(pool, "exclude", m)) {
        putMember(pool, "exclude", m); dropMember(pool, "prefer", m); changed = true;
      }
    });
    if (changed) touchAcl();
  }
  function resolveActiveTab(pools) {
    const names = pools || [];
    if (activePoolTab === "__all__") return "__all__";
    if (activePoolTab && names.indexOf(activePoolTab) >= 0) return activePoolTab;
    activePoolTab = names.find(isPoolEnabled) || names[0] || "";
    return activePoolTab;
  }
  function renderPoolTabs(pools) {
    const root = byId("cc-pool-tabs"); if (!root) return;
    const names = pools || [], active = resolveActiveTab(names);
    const html = names.map((pool) => {
      const all = modelNames(pool), enabledCount = all.filter((m) => !hasMember(pool, "exclude", m)).length;
      const on = isPoolEnabled(pool), sel = active === pool;
      return '<button type="button" role="tab" class="pool-tab-btn' + (sel ? " active" : "") + (on ? "" : " is-off") + '" data-pool-tab="' + esc(pool) + '" aria-selected="' + (sel ? "true" : "false") + '"><span class="pool-dot' + (on ? " on" : "") + '"></span><span>' + esc(pool) + '</span><span class="pool-tab-meta">' + enabledCount + "/" + all.length + " · " + esc(poolWeights[pool] ?? 1) + "x</span></button>";
    }).join("");
    const allActive = active === "__all__";
    const extra = names.length > 1 ? '<button type="button" role="tab" class="pool-tab-btn' + (allActive ? " active" : "") + '" data-pool-tab="__all__" aria-selected="' + (allActive ? "true" : "false") + '"><span class="pool-dot"></span><span>全部</span></button>' : "";
    root.innerHTML = html + extra;
  }
  function hintFor(pool) { if ((acl.prefer[pool] || []).length) return ""; return scanProbes[pool]?.default_model ? '<p class="muted">未指定默认模型（将使用工具默认：' + esc(scanProbes[pool].default_model) + "）</p>" : '<p class="muted">未指定默认模型（按全局排序自动选择）</p>'; }
  function matrixRow(pool) {
    const p = esc(pool), names = modelNames(pool), enabled = isPoolEnabled(pool), weight = poolWeights[pool] ?? 1;
    const activeTab = resolveActiveTab(poolNames()), hidden = !!activeTab && activeTab !== "__all__" && activeTab !== pool;
    const models = names.length ? familySectionsHtml(pool, names) : '<p class="muted">暂无已发现模型，可在下方手动添加</p>';
    const legacyCount = names.filter((m) => modelGenStatus(pool, m) === "legacy" && !hasMember(pool, "exclude", m)).length;
    const toolbar = '<div class="pool-toolbar"><input type="search" class="pool-search" data-pool-search="1" data-pool="' + p + '" value="' + esc(poolSearch[pool] || "") + '" placeholder="筛选模型或家族…"><label class="auto-probe"><input type="checkbox" data-pool-latest-only="1" data-pool="' + p + '"' + (poolLatestOnly[pool] ? " checked" : "") + '> 仅看最新代</label><button type="button" class="btn-disable-legacy" data-pool-disable-legacy="1" data-pool="' + p + '"' + (legacyCount ? "" : " disabled") + '>一键停用旧版 (' + legacyCount + ")</button></div>";
    const gate = '<label class="switch"><input type="checkbox" data-pool="' + p + '" aria-label="启用源池 ' + p + '" data-pool-gate="1"' + (enabled ? " checked" : "") + "><span></span></label>";
    const head = '<header class="pool-card-head"><strong class="dim">' + p + '</strong><span class="status-pill dim' + (enabled ? " on" : "") + '">' + (enabled ? "已启用" : "已停用") + "</span>" + '<span class="gate-hint">' + gateHint(pool) + "</span>" + gate + "</header>";
    const meter = '<span class="weight-meter"><span class="weight-fill" style="width:' + meterPct(weight) + '%"></span></span>';
    const weightRow = '<div class="weight-row"><label>权重</label><input type="number" min="0" step="any" data-pool="' + p + '" aria-label="源池权重 ' + p + '" data-pool-weight="1" value="' + esc(weight) + '">' + meter + "</div>";
    const manual = '<details class="pool-manual"><summary>添加模型 / 高级名单</summary><div class="add-row"><input type="text" aria-label="添加模型至 ' + p + '" data-pool-add="1" data-pool="' + p + '" value="' + esc(addRaw[pool] || "") + '"><button type="button" data-pool-add-btn="1" data-pool="' + p + '">添加</button></div>'
      + '<label class="adv"><span>高级·白名单</span><input type="text" data-pool="' + p + '" data-acl="include" value="' + esc((acl.include[pool] || []).join(", ")) + '"></label>'
      + '<label class="adv"><span>高级·黑名单</span><input type="text" data-pool="' + p + '" data-acl="exclude" value="' + esc((acl.exclude[pool] || []).join(", ")) + '"></label>'
      + '<label class="adv"><span>高级·优先顺序</span><input type="text" data-pool="' + p + '" data-acl="prefer" value="' + esc((acl.prefer[pool] || []).join(", ")) + '"></label></details>';
    return '<article class="pool-card' + (enabled ? "" : " is-off") + (hidden ? " is-tab-hidden" : "") + '" data-pool="' + p + '">' + head + probeBadge(pool) + poolControlHtml(pool) + '<div class="dim">' + weightRow + toolbar + '<p class="model-label">模型 · 选择默认模型，关闭开关即停用该模型</p>' + hintFor(pool) + models + manual + "</div></article>";
  }
  function syncMatrixDom() {
    const bt = baseSnap?.cfg?.model_tier_overrides || {}, bc = baseSnap?.cfg?.model_credit_multipliers || {};
    document.querySelectorAll('select[data-tier-override="1"]').forEach(n => { const m = n.getAttribute("data-model"), v = n.value || ""; if (m && (v || null) !== (bt[m] ?? null)) { if (v) tierOverrides[m] = v; else delete tierOverrides[m]; } });
    document.querySelectorAll('#cc-pool-model-matrix input[data-credit-model="1"]').forEach(n => { const m = n.getAttribute("data-model"), r = String(n.value ?? "").trim(), pv = bc[m] == null ? "" : String(bc[m]); if (m && r !== pv) creditRaw[m] = n.value; });
    document.querySelectorAll('#cc-pool-model-matrix input[data-pool-gate]').forEach(n => { const p = n.getAttribute("data-pool"); if (p) poolGates[p] = !!n.checked; });
    document.querySelectorAll('#cc-pool-model-matrix input[data-pool-weight]').forEach(n => { const p = n.getAttribute("data-pool"); if (p) poolWeights[p] = Number(n.value); });
    document.querySelectorAll('#cc-pool-model-matrix input[data-pmc-denied]').forEach(n => {
      const pool = n.getAttribute("data-pool"); if (!pool) return;
      const panel = n.closest ? n.closest('[data-pool-controls-panel="1"]') : null;
      const allowedNode = panel && panel.querySelector ? panel.querySelector('input[data-pmc-allowed]') : null;
      const autoNode = panel && panel.querySelector ? panel.querySelector('input[data-pmc-auto]') : null;
      const denied = unique(splitList(n.value)), allowed = allowedNode ? unique(splitList(allowedNode.value)) : [], auto = autoNode ? !!autoNode.checked : true;
      if (denied.length || allowed.length || !auto) poolModelControls[pool] = {denied_models: denied, allowed_models: allowed, default_auto_call: auto};
      else delete poolModelControls[pool];
    });
  }
  function renderMatrix() { syncMatrixDom(); const root = byId("cc-pool-model-matrix"); if (root) root.innerHTML = poolNames().map(matrixRow).join("") || '<p class="muted">暂无源池</p>'; renderPoolTabs(poolNames()); }
  function readRoleBindingsMap() {
    const node = byId("cfg-role-model-bindings"); if (!node) return {};
    try { const parsed = JSON.parse(node.value || "{}"); return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {}; } catch (error) { return {}; }
  }
  function updateDispatchHint(map) {
    const currentMap = map || {}, sched = String(currentMap.SCHEDULER || "").trim();
    const overrides = Object.keys(currentMap).filter((key) => key !== "SCHEDULER" && String(currentMap[key] || "").trim()).length;
    const text = "当前调度者：" + (sched || "自动") + " · 其余执行与审监席位：" + (overrides ? "已手动锁定 " + overrides + " 席，其余自动分配" : "全部由调度者按客观能力与最新代优先自动动态分配");
    writeText("cc-auto-dispatch-hint", text);
  }
  function renderRoleSelectors() {
    const selects = document.querySelectorAll("select[data-role-binding]"); if (!selects || !selects.length) return;
    const currentMap = readRoleBindingsMap();
    const globalExcluded = new Set(splitList(fieldValue("cfg-exclude-models", "")));
    const eligible = scanModels.filter((m) => {
      const pool = poolName(m), id = String(m.model_id || "");
      return isPoolEnabled(pool) && String(m.generation_status || "") !== "legacy" && !hasMember(pool, "exclude", id) && !globalExcluded.has(id);
    });
    const pools = unique(eligible.map(poolName)).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    const options = [], groupHtml = [];
    pools.forEach((pool) => {
      const fams = unique(eligible.filter((m) => poolName(m) === pool).map((m) => String(m.origin_family || m.declared_family || "").trim() || "其他 / 未分组")).sort((a, b) => a === "其他 / 未分组" ? 1 : b === "其他 / 未分组" ? -1 : (a < b ? -1 : a > b ? 1 : 0));
      fams.forEach((fam) => {
        const members = eligible.filter((m) => poolName(m) === pool && (String(m.origin_family || m.declared_family || "").trim() || "其他 / 未分组") === fam).slice().sort((a, b) => genOrder(String(a.generation_status || "")) - genOrder(String(b.generation_status || "")) || (String(a.model_id) < String(b.model_id) ? -1 : 1));
        const html = members.map((m) => {
          const value = "profile:" + pool + ":" + m.model_id, tier = normalizeTierValue(m.capability_tier), tierLabel = tier ? tierDisplayLabel(tier) : "分级未知", gen = genShortLabel(String(m.generation_status || ""));
          options.push({value: value, model: String(m.model_id)});
          return '<option value="' + esc(value) + '">' + esc(m.model_id) + " [" + esc(tierLabel) + (gen ? " · " + esc(gen) : "") + "]" + "</option>";
        }).join("");
        groupHtml.push('<optgroup label="' + esc(pool + " · " + fam) + '">' + html + "</optgroup>");
      });
    });
    const groups = groupHtml.join("");
    const values = options.map((option) => option.value);
    selects.forEach((node) => {
      const role = node.getAttribute("data-role-binding") || "";
      const first = role === "SCHEDULER" ? "自动（由策略与权重动态选定）" : "自动（由调度者按能力分配）";
      const cur = String(currentMap[role] || "").trim();
      const bare = cur ? options.filter((option) => option.model === cur) : [];
      const matched = !cur || values.indexOf(cur) >= 0 || bare.length === 1;
      const selectedValue = values.indexOf(cur) >= 0 ? cur : bare.length === 1 ? bare[0].value : "";
      const marked = groups.replace(/<option value="([^"]*)"/g, (all, value) => value === selectedValue ? '<option value="' + value + '" selected' : all);
      const preserved = cur && !matched ? '<option value="' + esc(cur) + '" selected>当前绑定：' + esc(cur) + "</option>" : "";
      node.innerHTML = '<option value="">' + first + "</option>" + marked + preserved;
    });
    updateDispatchHint(currentMap);
  }
  function renderModels(models, pools) {
    scanModels = models || []; scanPools = pools || [];
    const body = byId("discovered-models-body");
    const rows = scanModels.map((model) => {
      const tier = normalizeTierValue(model.capability_tier), tierLabel = tier ? tierDisplayLabel(tier) : "分级未知";
      return "<tr>" + [model.pool, model.model_id, model.origin_family, tierLabel, model.model_source, gateLabel(model, pools)].map((cell) => "<td>" + esc(cell) + "</td>").join("") + "<td></td></tr>";
    });
    if (body) body.innerHTML = rows.join("") || "<tr><td colspan=\"7\">" + esc("No models discovered") + "</td></tr>";
    renderRoleSelectors();
  }
  function meterPct(value) { return Math.min(100, Math.max(0, (Number(value) || 0) * 25)); }
  function paintCard(node) {
    const card = node.closest ? node.closest(".pool-card") : null; if (!card) return;
    const gate = card.querySelector("input[data-pool-gate]"), on = !!(gate && gate.checked), pill = card.querySelector(".status-pill"), weight = card.querySelector("input[data-pool-weight]"), fill = card.querySelector(".weight-fill");
    card.classList.toggle("is-off", !on);
    if (pill) { pill.textContent = on ? "已启用" : "已停用"; pill.classList.toggle("on", on); }
    const hint = card.querySelector(".gate-hint"); if (hint && gate) hint.innerHTML = gateHint(gate.getAttribute("data-pool"));
    if (weight && fill) fill.style.width = meterPct(weight.value) + "%";
  }
  function applyRowFilter(node) {
    const pool = node.getAttribute("data-pool"); if (!pool) return;
    const card = node.closest ? node.closest(".pool-card") : null; if (!card || !card.querySelectorAll) return;
    const q = String(poolSearch[pool] || "").trim().toLowerCase(), latestOnly = !!poolLatestOnly[pool];
    card.querySelectorAll(".model-row").forEach((row) => {
      const input = row.querySelector ? row.querySelector("input[data-model]") : null;
      const model = input ? String(input.getAttribute("data-model") || "") : "";
      const fam = model ? modelFamilyLabel(pool, model) : "", status = model ? modelGenStatus(pool, model) : "";
      const out = (latestOnly && status === "legacy") || (!!q && model.toLowerCase().indexOf(q) < 0 && fam.toLowerCase().indexOf(q) < 0);
      if (row.classList && row.classList.toggle) row.classList.toggle("is-filtered-out", out);
    });
  }
  function writePoolAllowedRolesText() {
    const node = byId("cfg-pool-allowed-roles");
    if (node) node.value = JSON.stringify(poolAllowedRoles || {}, null, 2);
  }
  function showPoolRolesHint(pool, text) {
    poolRolesHints[pool] = text;
    const groups = document.querySelectorAll ? document.querySelectorAll('[data-pool-roles-group="1"]') : [];
    for (const group of groups) {
      if (group.getAttribute("data-pool") !== pool) continue;
      const hint = group.querySelector ? group.querySelector('[data-pool-roles-hint="1"]') : null;
      if (hint) hint.textContent = text;
    }
  }
  function checkPoolRoleGroup(pool, group) {
    const rules = poolRoleRules(pool).slice();
    if (rules.indexOf(group) < 0) rules.push(group);
    const allCoarse = rules.length === COARSE_ROLES.length
      && rules.every((tok) => COARSE_ROLES.indexOf(tok) >= 0)
      && COARSE_ROLES.every((g) => rules.indexOf(g) >= 0);
    if (allCoarse) delete poolAllowedRoles[pool];
    else poolAllowedRoles[pool] = rules;
  }
  function uncheckPoolRoleGroup(pool, group) {
    let rules = poolRoleRules(pool).slice();
    if (!rules.length) rules = COARSE_ROLES.slice();
    if (group === "REVIEW" && rules.indexOf("AUDIT") >= 0) {
      rules = rules.filter((tok) => tok !== "AUDIT");
      if (rules.indexOf("SUP") < 0) rules.push("SUP");
    } else if (group === "SUP" && rules.indexOf("AUDIT") >= 0) {
      rules = rules.filter((tok) => tok !== "AUDIT");
      if (rules.indexOf("REVIEW") < 0) rules.push("REVIEW");
    }
    rules = rules.filter((tok) => tok !== group && !tok.startsWith(group + "-"));
    if (!rules.length) return false;
    poolAllowedRoles[pool] = rules;
    return true;
  }
  function applyPoolRoleCheckbox(node, pool, group) {
    if (!pool || COARSE_ROLES.indexOf(group) < 0) return;
    if (!node.checked && !uncheckPoolRoleGroup(pool, group)) {
      node.checked = true;
      showPoolRolesHint(pool, "至少保留 1 个允许角色；如需整池停用，请关闭上方源池开关（pool_gates）");
      renderMatrix();
      return;
    }
    if (node.checked) checkPoolRoleGroup(pool, group);
    poolRolesBad = false;
    showPoolRolesHint(pool, "");
    writePoolAllowedRolesText();
    renderMatrix();
    invalidatePreview();
  }
  function onPoolAllowedRolesTextChange(node) {
    let parsed;
    try { parsed = parsePoolAllowedRolesText(String(node ? node.value : "")); }
    catch (error) { poolRolesBad = true; invalidatePreview(); return; }
    poolAllowedRoles = parsed;
    poolRolesBad = false;
    renderMatrix();
    invalidatePreview();
  }
  function onMatrixInput(event) {
    const node = event.target; if (isApplying() || (!loaded && !syncingPolicy) || !node || !node.getAttribute) return;
    const pool = node.getAttribute("data-pool"), model = node.getAttribute("data-model");
    if (node.id === "cfg-pool-preferred-models") { invalidatePreview(); try { acl.prefer = listsOf(parseObject(node.id, "按池优先")); } catch { return; } renderMatrix(); setApplyEnabled(false); return; }
    if (node.hasAttribute("data-role-binding")) {
      const role = node.getAttribute("data-role-binding") || "", map = readRoleBindingsMap(), val = String(node.value || "").trim();
      if (val) map[role] = val; else delete map[role];
      const target = byId("cfg-role-model-bindings"); if (target) target.value = JSON.stringify(map, null, 2);
      updateDispatchHint(map); invalidatePreview(); return;
    }
    if (node.id === "cfg-role-model-bindings") { renderRoleSelectors(); invalidatePreview(); return; }
    if (node.hasAttribute("data-pool-search")) { const key = node.getAttribute("data-pool"); if (key) poolSearch[key] = node.value; applyRowFilter(node); return; }
    if (node.hasAttribute("data-pool-latest-only")) { const key = node.getAttribute("data-pool"); if (key) poolLatestOnly[key] = !!node.checked; applyRowFilter(node); return; }
    if (node.hasAttribute("data-tier-override")) {
      const val = node.value || null; if (baseSnap && val === baseTier(model)) delete draftTiers[model]; else draftTiers[model] = val;
      if (node.value) tierOverrides[model] = node.value; else delete tierOverrides[model];
      document.querySelectorAll('select[data-tier-override="1"]').forEach(n => { if (n.getAttribute("data-model") === model) n.value = node.value; }); return invalidatePreview();
    }
    if (node.hasAttribute("data-credit-model")) {
      const raw = String(node.value || "").trim(), num = Number(raw), val = raw === "" ? null : Number.isFinite(num) ? num : node.value;
      if (baseSnap && val === baseCred(model)) delete draftCreds[model]; else draftCreds[model] = node.value;
      creditRaw[model] = node.value; if (raw === "") delete creditMultipliers[model]; else if (Number.isFinite(num)) creditMultipliers[model] = num;
      document.querySelectorAll('#cc-pool-model-matrix input[data-credit-model="1"]').forEach(n => { if (n.getAttribute("data-model") === model && n !== node) n.value = node.value; }); return invalidatePreview();
    }
    if (node.hasAttribute("data-pool-add")) { if (pool) addRaw[pool] = node.value; return; }
    if (node.hasAttribute("data-pmc-denied") || node.hasAttribute("data-pmc-allowed")) {
      const key = node.hasAttribute("data-pmc-denied") ? "denied_models" : "allowed_models";
      if (pool) setPoolControlField(pool, key, unique(splitList(node.value)));
      return invalidatePreview();
    }
    if (node.hasAttribute("data-pmc-auto")) { if (pool) setPoolControlField(pool, "default_auto_call", !!node.checked); return invalidatePreview(); }
    if (node.hasAttribute("data-pool-role")) { applyPoolRoleCheckbox(node, pool, node.getAttribute("data-pool-role")); return; }
    if (node.id === "cfg-pool-allowed-roles") { onPoolAllowedRolesTextChange(node); return; }
    if (node.id === "cfg-cost-tolerance-ratio") { scalarInputs.cost_tolerance_ratio = String(node.value ?? ""); return invalidatePreview(); }
    if (node.id === "cfg-advisory-paid-cost-cap-ratio") { scalarInputs.advisory_paid_cost_cap_ratio = String(node.value ?? ""); return invalidatePreview(); }
    if (node.id === "cfg-exclude-models") { renderRoleSelectors(); return invalidatePreview(); }
    if (node.id?.startsWith("cfg-") || node.hasAttribute("data-quorum") || node.hasAttribute("data-credit-tier")) return invalidatePreview();
    if (node.hasAttribute("data-pool-gate") || node.hasAttribute("data-pool-weight")) {
      if (node.hasAttribute("data-pool-gate")) { poolGates[pool] = node.checked; if (baseSnap && node.checked === baseGate(pool)) delete draftGates[pool]; else draftGates[pool] = node.checked; }
      else { const w = Number(node.value); poolWeights[pool] = w; if (baseSnap && w === Number(baseWeight(pool))) delete draftWeights[pool]; else draftWeights[pool] = w; }
      paintCard(node); if (node.hasAttribute("data-pool-gate")) renderRoleSelectors(); return invalidatePreview();
    }
    if (node.hasAttribute("data-pool-default")) { if (node.checked) pickDefault(pool, model); return; }
    if (node.hasAttribute("data-model-enabled")) { setEnabled(pool, model, !!node.checked); return; }
    if (!node.getAttribute("data-acl")) return;
    const kind = node.getAttribute("data-acl"), list = splitList(node.value);
    if (list.length) acl[kind][pool] = list; else delete acl[kind][pool]; if (kind === "prefer") writePrefer(); renderRoleSelectors(); invalidatePreview();
  }
  function readAcl(kind) {
    const nodes = document.querySelectorAll('#cc-pool-model-matrix input[data-acl="' + kind + '"]'), map = {};
    if (!nodes.length) return listsOf(acl[kind]);
    nodes.forEach((node) => { const list = splitList(node.value); map[node.getAttribute("data-pool")] = list.length ? list : null; });
    return map;
  }
  function sourceValue(sources) { return sources?.length === 1 ? sources[0] : "all"; }
  function fillPolicy(cfg, keepDrafts = false) {
    const put = (id, value) => { const node = byId("cfg-" + id); if (node) node.value = value; };
    put("ranking-preference", cfg.ranking_preference || "capability_first"); put("allowed-sources", sourceValue(cfg.allowed_model_sources));
    for (const kind of ["include", "exclude"]) put(kind + "-models", (cfg[kind + "_models"] || []).join(", "));
    acl.include = listsOf(cfg.pool_include_models); acl.exclude = listsOf(cfg.pool_exclude_models); acl.prefer = listsOf(cfg.pool_preferred_models);
    const tierVersion = cfg.tier_taxonomy_version == null ? 2 : (Number(cfg.tier_taxonomy_version) === 1 ? 1 : 2);
    tierOverrides = normalizeTierOverrideMap(cfg.model_tier_overrides, tierVersion);
    creditMultipliers = normalizeCreditMultiplierMap(cfg.model_credit_multipliers, tierVersion);
    creditRaw = Object.fromEntries(Object.entries(creditMultipliers).map(([k, v]) => [k, v == null ? "" : String(v)]));
    poolGates = Object.fromEntries(Object.entries(cfg.pool_gates || {}).map(([pool, gate]) => [pool, gate?.enabled ?? !!gate])); poolWeights = {...cfg.pool_usage_weights};
    if (keepDrafts) {
      for (const [m, v] of Object.entries(draftTiers)) if (v) tierOverrides[m] = v; else delete tierOverrides[m];
      for (const [m, r] of Object.entries(draftCreds)) { creditRaw[m] = r; const t = String(r ?? "").trim(); if (!t) delete creditMultipliers[m]; else if (Number.isFinite(Number(t))) creditMultipliers[m] = Number(t); }
      Object.assign(poolGates, draftGates); Object.assign(poolWeights, draftWeights);
    }
    document.querySelectorAll("input[data-credit-tier]").forEach((node) => { const key = node.getAttribute("data-credit-tier"), value = creditMultipliers[key]; node.value = value == null ? "" : String(value); });
    put("quorum-reviewers", cfg.quorum_min_reviewers ?? ""); put("quorum-supervisors", cfg.quorum_min_supervisors ?? "");
    put("cost-balance-mode", cfg.cost_balance_mode || "weighted_then_cost");
    put("public-prior-path", cfg.public_prior_path || "");
    put("probe-budget-per-dispatch", cfg.probe_budget_per_dispatch == null ? "" : cfg.probe_budget_per_dispatch);
    put("allowed-audit-granularities", (Array.isArray(cfg.allowed_audit_granularities) ? cfg.allowed_audit_granularities.map(String).sort() : ["slice"]).join(", "));
    const advEn = byId("cfg-advisory-seats-enabled");
    if (advEn) advEn.checked = Boolean(cfg.advisory_seats_enabled);
    put("advisory-seat-count", cfg.advisory_seat_count == null ? 0 : cfg.advisory_seat_count);
    put("audit-quorum-shortage-strategy", cfg.audit_quorum_shortage_strategy || "strict_hold");
    put("plan-cross-review-mode", cfg.plan_cross_review_mode || "on_disagreement");
    scalarInputs.cost_tolerance_ratio = cfg.cost_tolerance_ratio == null ? "" : String(cfg.cost_tolerance_ratio);
    scalarInputs.advisory_paid_cost_cap_ratio = cfg.advisory_paid_cost_cap_ratio == null ? "" : String(cfg.advisory_paid_cost_cap_ratio);
    poolModelControls = {};
    const cfgControls = cfg.pool_model_controls && typeof cfg.pool_model_controls === "object" && !Array.isArray(cfg.pool_model_controls) ? cfg.pool_model_controls : {};
    Object.keys(cfgControls).forEach((pool) => {
      const raw = cfgControls[pool] && typeof cfgControls[pool] === "object" && !Array.isArray(cfgControls[pool]) ? cfgControls[pool] : {};
      poolModelControls[pool] = {
        denied_models: splitControlModels(raw.denied_models || []),
        allowed_models: splitControlModels(raw.allowed_models || []),
        default_auto_call: raw.default_auto_call !== false
      };
    });
    const rawPoolRoles = cfg.pool_allowed_roles == null ? {} : cfg.pool_allowed_roles;
    const poolRolesNode = byId("cfg-pool-allowed-roles");
    try {
      poolAllowedRoles = normalizePoolAllowedRolesMap(rawPoolRoles);
      poolRolesBad = false;
      if (poolRolesNode) poolRolesNode.value = JSON.stringify(poolAllowedRoles, null, 2);
    } catch (error) {
      poolRolesBad = true;
      if (poolRolesNode) {
        let rawText;
        try { rawText = typeof rawPoolRoles === "string" ? rawPoolRoles : JSON.stringify(rawPoolRoles, null, 2); }
        catch (stringifyError) { rawText = String(rawPoolRoles); }
        poolRolesNode.value = rawText;
      }
    }
    const layer = (key) => String((lastProvenance || {})[key] || "default");
    writeText("cc-quorum-source", "来源层：评审席=" + layer("quorum_min_reviewers") + " · 监督席=" + layer("quorum_min_supervisors"));
    writeText("cc-advisory-source", "来源层：顾问席=" + layer("advisory_seats_enabled") + " · 顾问席数=" + layer("advisory_seat_count") + " · 短缺策略=" + layer("audit_quorum_shortage_strategy") + " · 方案跨审=" + layer("plan_cross_review_mode"));
    writePrefer(); put("role-model-bindings", JSON.stringify(cfg.role_model_bindings || {}, null, 2));
    put("cost-tolerance-ratio", scalarInputs.cost_tolerance_ratio); put("advisory-paid-cost-cap-ratio", scalarInputs.advisory_paid_cost_cap_ratio);
    const root = byId("cc-pool-model-matrix"); if (root) root.innerHTML = poolNames().map(matrixRow).join("") || '<p class="muted">暂无源池</p>';
    renderPoolTabs(poolNames()); renderRoleSelectors();
  }
  function storeSha(summary) { digests.project = summary.project_sha256 === undefined ? null : summary.project_sha256; digests.global = summary.global_sha256 === undefined ? null : summary.global_sha256; currentEffectiveDigest = summary.effective_digest || ""; }
  function activeProject() { const switcher = byId("project-switcher"); if (switcher && switcher.value) return switcher.value; const search = window.location && window.location.search ? window.location.search : ""; return new URLSearchParams(search).get("project") || ""; }
  function withProject(path) { const project = activeProject(); return project ? path + (path.indexOf("?") === -1 ? "?" : "&") + "project=" + encodeURIComponent(project) : path; }
  function splitList(text) { return String(text || "").split(",").map((item) => item.trim()).filter(Boolean); }
  function parseObject(id, label) {
    const node = byId(id), text = node ? String(node.value || "").trim() : ""; if (!text) return {};
    let parsed; try { parsed = JSON.parse(text); } catch (error) { throw new Error(label + " JSON parse error: " + error.message); }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error(label + " must be a JSON object");
    return parsed;
  }
  function isValidRoleRule(tok) {
    if (typeof tok !== "string") return false;
    if (["EXEC", "EXEC-E1", "EXEC-E2", "EXEC-E3", "REVIEW", "SUP", "AUDIT", "ADVISORY"].indexOf(tok) >= 0) return true;
    if (tok.startsWith("REVIEW-") && tok.length > "REVIEW-".length) return true;
    if (tok.startsWith("SUP-") && tok.length > "SUP-".length) return true;
    return /^(?:ADVISORY-[1-9]\d*)$/.test(tok);
  }
  function normalizePoolAllowedRolesMap(obj) {
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) throw new Error("pool_allowed_roles_must_be_plain_object");
    const out = {};
    for (const [rawPool, rawRoles] of Object.entries(obj)) {
      const pool = String(rawPool).trim();
      if (!pool || pool === "unknown" || Object.prototype.hasOwnProperty.call(out, pool)) throw new Error("pool_allowed_roles_invalid_pool");
      if (!Array.isArray(rawRoles)) throw new Error("pool_allowed_roles_invalid_roles");
      const roles = [], seen = new Set();
      for (const item of rawRoles) {
        if (typeof item !== "string") throw new Error("pool_allowed_roles_invalid_role");
        const tok = item.trim();
        if (!tok || !isValidRoleRule(tok)) throw new Error("pool_allowed_roles_invalid_role");
        if (!seen.has(tok)) { seen.add(tok); roles.push(tok); }
      }
      out[pool] = roles;
    }
    return out;
  }
  function scanJsonStringEnd(text, start) {
    if (text[start] !== '"') return -1;
    let i = start + 1;
    while (i < text.length) {
      const ch = text[i];
      if (ch === "\\") { i += 2; continue; }
      if (ch === '"') return i + 1;
      i += 1;
    }
    return -1;
  }
  function assertNoDuplicateTopLevelJsonKeys(text) {
    const seen = new Set();
    let depth = 0, expectingKey = true;
    for (let i = 0; i < text.length;) {
      const ch = text[i];
      if (ch === '"') {
        const end = scanJsonStringEnd(text, i);
        if (end < 0) throw new Error("pool_allowed_roles_json_parse_error");
        if (depth === 1 && expectingKey) {
          let key;
          try { key = JSON.parse(text.slice(i, end)); }
          catch (error) { throw new Error("pool_allowed_roles_invalid_pool"); }
          const norm = String(key).trim();
          if (!norm || norm === "unknown" || seen.has(norm)) throw new Error("pool_allowed_roles_invalid_pool");
          seen.add(norm);
          expectingKey = false;
        }
        i = end;
        continue;
      }
      if (ch === "{" || ch === "[") { depth += 1; expectingKey = ch === "{"; i += 1; continue; }
      if (ch === "}" || ch === "]") { depth -= 1; expectingKey = false; i += 1; continue; }
      if (depth === 1 && ch === ":") { expectingKey = false; i += 1; continue; }
      if (depth === 1 && ch === ",") { expectingKey = true; i += 1; continue; }
      i += 1;
    }
  }
  function parsePoolAllowedRolesText(rawText) {
    const text = String(rawText == null ? "" : rawText).trim();
    if (!text) throw new Error("pool_allowed_roles_empty");
    let parsed;
    try { parsed = JSON.parse(text); } catch (error) { throw new Error("pool_allowed_roles_json_parse_error: " + error.message); }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("pool_allowed_roles_must_be_plain_object");
    assertNoDuplicateTopLevelJsonKeys(text);
    return normalizePoolAllowedRolesMap(parsed);
  }
  function sourcePatch(value) { return value === "official" || value === "custom" ? [value] : ["official", "custom"]; }
  function fieldValue(id, fallback) { const node = byId(id); return node && node.value ? node.value : fallback; }
  function scalarNumberValue(id, fallback) {
    const node = byId(id);
    const raw = String(node ? node.value : (fallback == null ? "" : fallback)).trim();
    if (raw === "") return undefined;
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error("成本容忍比例/顾问上限必须是有限数字：" + raw);
    return value;
  }
  function readMapped(selector, attr, read, fallback = {}, baseMap = null) {
    const out = {...fallback}, seen = new Set();
    for (const node of document.querySelectorAll(selector)) {
      const k = node.getAttribute(attr), v = read(node), base = baseMap && Object.hasOwn(baseMap, k) ? baseMap[k] : null;
      if (!seen.has(k) || !baseMap || v !== base) { out[k] = v; seen.add(k); }
    }
    return out;
  }
  const readGates = () => readMapped('#cc-pool-model-matrix input[data-pool-gate]', "data-pool", node => node.checked, {...poolGates, ...draftGates});
  const readWeights = () => readMapped('#cc-pool-model-matrix input[data-pool-weight]', "data-pool", node => Number(node.value), {...poolWeights, ...draftWeights});
  const readTierOverrides = () => readMapped('select[data-tier-override="1"]', "data-model", node => node.value || null, {...tierOverrides, ...draftTiers}, baseSnap?.cfg?.model_tier_overrides);
  function creditMultiplier(node) {
    const raw = String(node.value || "").trim(); if (raw === "") return null;
    const parsed = Number(raw); if (!Number.isFinite(parsed)) throw new Error("Credit 倍率必须是有限数字：" + raw); return parsed;
  }
  const draftCreditMap = () => { const m = {...creditMultipliers}; for (const [k, r] of Object.entries(draftCreds)) m[k] = creditMultiplier({value: r}); return m; };
  function readCreditMultipliers() {
    const raw = {...readMapped('#cc-pool-model-matrix input[data-credit-model="1"]', "data-model", creditMultiplier, draftCreditMap(), baseSnap?.cfg?.model_credit_multipliers), ...readMapped("input[data-credit-tier]", "data-credit-tier", creditMultiplier)};
    return canonicalizeCreditMultiplierKeys(raw, 2);
  }
  function readQuorumPatch() {
    const patch = {};
    for (const [id, key] of [["cfg-quorum-reviewers", "quorum_min_reviewers"], ["cfg-quorum-supervisors", "quorum_min_supervisors"]]) { const v = parseInt(byId(id)?.value || "", 10); if (Number.isFinite(v)) patch[key] = v; }
    return patch;
  }
  function collectExtendedPolicy(policy, poolRoles) {
    const mode = byId("cfg-cost-balance-mode");
    if (mode) policy.cost_balance_mode = String(mode.value || "weighted_then_cost");
    if (byId("cfg-pool-allowed-roles")) policy.pool_allowed_roles = poolRoles === undefined ? parsePoolAllowedRolesText(byId("cfg-pool-allowed-roles").value) : normalizePoolAllowedRolesMap(poolRoles);
    const prior = byId("cfg-public-prior-path");
    if (prior) { const raw = String(prior.value || "").trim(); policy.public_prior_path = raw ? raw : null; }
    const budget = byId("cfg-probe-budget-per-dispatch");
    if (budget) { const raw = String(budget.value ?? "").trim(); if (raw !== "") { const num = Number(raw); if (Number.isInteger(num) && num >= 0) policy.probe_budget_per_dispatch = num; } }
    const gran = byId("cfg-allowed-audit-granularities");
    if (gran) policy.allowed_audit_granularities = splitList(gran.value);
    const advEn = byId("cfg-advisory-seats-enabled");
    if (advEn) policy.advisory_seats_enabled = Boolean(advEn.checked);
    const advCount = byId("cfg-advisory-seat-count");
    if (advCount) {
      const raw = String(advCount.value ?? "").trim();
      if (raw !== "") policy.advisory_seat_count = Number(raw);
    }
    const shortage = byId("cfg-audit-quorum-shortage-strategy");
    if (shortage) policy.audit_quorum_shortage_strategy = String(shortage.value || "strict_hold");
    const crossMode = byId("cfg-plan-cross-review-mode");
    if (crossMode) policy.plan_cross_review_mode = String(crossMode.value || "on_disagreement");
    const tolerance = scalarNumberValue("cfg-cost-tolerance-ratio", scalarInputs.cost_tolerance_ratio);
    if (tolerance !== undefined) policy.cost_tolerance_ratio = tolerance;
    const advisoryCap = scalarNumberValue("cfg-advisory-paid-cost-cap-ratio", scalarInputs.advisory_paid_cost_cap_ratio);
    if (advisoryCap !== undefined) policy.advisory_paid_cost_cap_ratio = advisoryCap;
    return policy;
  }
  function collectPolicy(roles, creds, poolRoles) {
    return collectExtendedPolicy(Object.assign({
      ranking_preference: fieldValue("cfg-ranking-preference", "capability_first"), allowed_model_sources: sourcePatch(fieldValue("cfg-allowed-sources", "all")),
      include_models: splitList(fieldValue("cfg-include-models", "")), exclude_models: splitList(fieldValue("cfg-exclude-models", "")),
      pool_include_models: readAcl("include"), pool_exclude_models: readAcl("exclude"), pool_preferred_models: readAcl("prefer"),
      pool_gates: readGates(), pool_usage_weights: readWeights(), role_model_bindings: roles,
      model_tier_overrides: readTierOverrides(), model_credit_multipliers: creds,
      pool_model_controls: readPoolModelControls()
    }, readQuorumPatch()), poolRoles);
  }
  function diffPolicy(full, base) {
    const out = {}, eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    for (const k of SCALARS) if (!eq(full[k], base[k]) && full[k] !== undefined) out[k] = full[k];
    for (const k of MAPS.concat(["role_model_bindings"])) {
      const sub = {}; for (const sk of new Set([...Object.keys(full[k] || {}), ...Object.keys(base[k] || {})])) if (!eq(full[k]?.[sk] ?? null, base[k]?.[sk] ?? null)) sub[sk] = full[k]?.[sk] ?? null;
      if (Object.keys(sub).length) out[k] = sub;
    }
    return out;
  }
  function buildFullPolicy() {
    parseObject("cfg-pool-preferred-models", "Per-pool preferred models");
    return Object.assign(collectPolicy(parseObject("cfg-role-model-bindings", "Per-role model bindings"), {}), {model_credit_multipliers: readCreditMultipliers()});
  }
  function alignmentHtml(preview) {
    const pools = preview.pools && typeof preview.pools === "object" && !Array.isArray(preview.pools) ? preview.pools : {};
    const roles = Array.isArray(preview.roles) ? preview.roles : [];
    const prior = preview.public_prior && typeof preview.public_prior === "object" ? preview.public_prior : {};
    const head = '<p class="muted">cost_balance_mode: ' + esc(preview.cost_balance_mode || "unknown") + " · public_prior: " + esc(prior.loaded ? "loaded" : "not_loaded") + "</p>";
    const cards = Object.keys(pools).sort().map((poolName) => {
      const row = pools[poolName] && typeof pools[poolName] === "object" ? pools[poolName] : {};
      const eligibility = row.role_eligibility && typeof row.role_eligibility === "object" ? row.role_eligibility : {};
      const roleNames = roles.length ? roles : Object.keys(eligibility);
      const allowed = (Array.isArray(row.allowed_roles) ? row.allowed_roles : []).map(esc).join(", ") || "all";
      const roleHtml = roleNames.map((role) => "<span class='badge" + (eligibility[role] ? " badge-ok" : " badge-warn") + "'>" + esc(role) + ": " + (eligibility[role] ? "allowed" : "blocked") + "</span>").join(" ");
      const modelHtml = (Array.isArray(row.models) ? row.models : []).map((model) => {
        const credit = model && model.effective_credit != null ? String(model.effective_credit) : "unknown";
        const label = model && model.cost_source_label != null ? model.cost_source_label : "unknown";
        return esc(model && model.model_id != null ? model.model_id : "") + " (" + esc(credit) + " · " + esc(label) + ")";
      }).join("; ");
      return "<div class='alignment-pool'><strong>" + esc(poolName) + "</strong> · weight " + esc(row.usage_weight == null ? 1 : row.usage_weight) + " · allowed_roles: " + esc(allowed) + "<div>" + roleHtml + "</div>" + (modelHtml ? "<div class='muted'>" + modelHtml + "</div>" : "") + "</div>";
    }).join("");
    return head + cards;
  }
  function renderAlignmentPreview(preview) {
    const node = byId("cfg-alignment-preview"); if (!node) return;
    node.innerHTML = preview && typeof preview === "object" ? alignmentHtml(preview) : "";
  }
  function policyHtml(result) {
    const fields = (result.changed_fields || []).map((row) => esc(row && row.field ? row.field : row)).join(", ");
    const alloc = result.allocation_preview, digest = result.next_effective_digest ? "digest " + esc(result.next_effective_digest) : "";
    const impact = alloc && alloc.ok === false ? "routing impact: " + esc(alloc.hold_reason || "hold") : alloc && alloc.allocation ? "routing impact: " + esc(JSON.stringify(alloc.allocation)) : "routing impact: " + esc("none");
    return [fields ? "changed: " + fields : "changed: " + esc("none"), impact, digest].filter(Boolean).join(" · ");
  }
  function lockPolicy(locked) {
    const off = Boolean(locked || isApplying()); policyLocked = off;
    for (const id of ["cfg-ranking-preference", "cfg-allowed-sources", "cfg-include-models", "cfg-exclude-models", "cfg-pool-preferred-models", "cfg-role-model-bindings", "cfg-quorum-reviewers", "cfg-quorum-supervisors", "cfg-cost-balance-mode", "cfg-pool-allowed-roles", "cfg-public-prior-path", "cfg-probe-budget-per-dispatch", "cfg-allowed-audit-granularities", "cfg-advisory-seats-enabled", "cfg-advisory-seat-count", "cfg-audit-quorum-shortage-strategy", "cfg-plan-cross-review-mode", "cfg-cost-tolerance-ratio", "cfg-advisory-paid-cost-cap-ratio", "btn-model-policy-preview", "btn-model-policy-save", "btn-run-discovery-scan"]) if (byId(id)) byId(id).disabled = off;
    for (const s of ["#cc-pool-model-matrix input", "#cc-pool-model-matrix select", "#cc-pool-model-matrix button", "input[data-credit-tier]", "select[data-role-binding]", "button[data-pool-disable-legacy]", ".btn-clear-cooldown"]) document.querySelectorAll(s).forEach(n => { n.disabled = off; });
    syncSaveBtn();
  }
  function syncSaveBtn() {
    const button = byId("btn-model-policy-save"), busy = isApplying() || isSaving();
    if (button) { button.disabled = !loaded || busy; button.textContent = busy ? "保存中…" : "保存并应用"; }
  }
  function snapPolicy(rawCfg = null) {
    let roles = {}, roleBad = false, prefBad = false, creds = {}, poolRoles = undefined, poolRolesBad = false;
    try { roles = parseObject("cfg-role-model-bindings", "roles"); } catch { roleBad = true; }
    try { parseObject("cfg-pool-preferred-models", "prefer"); } catch { prefBad = true; }
    if (byId("cfg-pool-allowed-roles")) {
      try { poolRoles = parsePoolAllowedRolesText(byId("cfg-pool-allowed-roles").value); }
      catch { poolRoles = normalizePoolAllowedRolesMap(poolAllowedRoles || {}); poolRolesBad = true; }
    }
    try { creds = readCreditMultipliers(); } catch {}
    return {cfg: collectPolicy(roles, creds, poolRoles), raw: rawCfg ? JSON.parse(JSON.stringify(rawCfg)) : {}, roleRaw: byId("cfg-role-model-bindings")?.value ?? "", prefRaw: byId("cfg-pool-preferred-models")?.value ?? "", poolRolesRaw: byId("cfg-pool-allowed-roles")?.value ?? "", roleBad, prefBad, poolRolesBad};
  }
  let summaryPending = false;
  async function loadSummary(keepDirty = false) {
    if (keepDirty !== true) resetProjectScopedAnalyticsState();
    if (isApplying()) return "superseded";
    const seq = ++generation, project = activeProject(), prev = baseSnap, syncing = keepDirty === true && !!prev;
    summaryPending = true; loaded = false; syncingPolicy = syncing; if (!syncing) { dirty = false; resetDraftMaps(); } lockPolicy(true);
    try {
      const summary = await request(withProject("/api/v1/control-center/summary")), eff = summary?.effective_config;
      if (isApplying(project) || seq !== generation || project !== activeProject()) return "superseded";
      const isViewerSummary = Boolean(summary?.viewer === true || summary?.redacted === true || summary?.effective_config?.redacted === true);
      if (isViewerSummary) {
        invalidateControlCenterAuthState();
        writeText("cc-scan-status", "只读访客视图（策略配置已锁定）");
        if (isAnalyticsPaneVisible() || analyticsWindowLoaded) loadAnalytics(); else analyticsPendingLoad = true;
        return "ok";
      }
      if (!eff || typeof eff !== "object" || Array.isArray(eff) || !Object.keys(eff).length || (project && summary.project_id && summary.project_id !== project) || (summary.project_sha256 != null && !okSha(summary.project_sha256))) throw Error("配置摘要无效或项目不匹配");
      const keep = syncing && dirty, draft = keep ? snapPolicy() : null, savedDrafts = keep ? {t: {...draftTiers}, c: {...draftCreds}, g: {...draftGates}, w: {...draftWeights}, a: {...addRaw}} : null;
      hasProjectSha = Object.hasOwn(summary, "project_sha256"); storeSha(summary); loaded = true; syncingPolicy = false;
      if (dirty && !keep) return "superseded";
      const discovery = summary.discovery || {}; scanProbes = discovery.probes || {}; lastProvenance = summary.provenance || {};
      effectivePoolModelControls = summary.effective_pool_model_controls && typeof summary.effective_pool_model_controls === "object" && !Array.isArray(summary.effective_pool_model_controls) ? summary.effective_pool_model_controls : {};
      poolModelControlsProvenance = summary.pool_model_controls_provenance && typeof summary.pool_model_controls_provenance === "object" && !Array.isArray(summary.pool_model_controls_provenance) ? summary.pool_model_controls_provenance : {};
      if (keep) { draftTiers = {}; draftCreds = {}; draftGates = {}; draftWeights = {}; }
      baseSnap = {...baseSnap, raw: eff}; renderModels(discovery.models, discovery.pools); fillPolicy(eff, false);
      const next = baseSnap = snapPolicy(eff);
      renderModels(discovery.models, discovery.pools); renderMatrix();
      if (keep && draft && prev && savedDrafts) {
        const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b), keepD = (m, k) => Object.fromEntries(Object.entries(m).filter(([sk]) => !eq(draft.cfg[k]?.[sk] ?? null, prev.cfg[k]?.[sk] ?? null)));
        draftTiers = keepD(savedDrafts.t, "model_tier_overrides"); draftCreds = keepD(savedDrafts.c, "model_credit_multipliers"); draftGates = keepD(savedDrafts.g, "pool_gates"); draftWeights = keepD(savedDrafts.w, "pool_usage_weights"); addRaw = savedDrafts.a;
        const merged = JSON.parse(JSON.stringify(next.cfg)), cfl = [];
        for (const k of SCALARS) if (!eq(draft.cfg[k], prev.cfg[k])) { if (draft.cfg[k] === undefined) delete merged[k]; else merged[k] = draft.cfg[k]; if (!eq(next.cfg[k], prev.cfg[k])) cfl.push(k); }
        const draftMapKeys = MAPS.filter((k) => !(k === "pool_allowed_roles" && draft.poolRolesBad)).concat(draft.roleBad ? [] : ["role_model_bindings"]);
        for (const k of draftMapKeys) {
          merged[k] = {...(next.cfg[k] || {})};
          for (const sk of new Set([...Object.keys(draft.cfg[k] || {}), ...Object.keys(prev.cfg[k] || {})])) {
            const dv = draft.cfg[k]?.[sk] ?? null, pv = prev.cfg[k]?.[sk] ?? null, nv = next.cfg[k]?.[sk] ?? null;
            if (!eq(dv, pv)) { if (dv == null) delete merged[k][sk]; else merged[k][sk] = dv; if (!eq(nv, pv)) cfl.push(k + "." + sk); }
          }
        }
        fillPolicy(merged, true);
        if (draft.roleBad && byId("cfg-role-model-bindings")) { byId("cfg-role-model-bindings").value = draft.roleRaw; if (next.roleRaw !== prev.roleRaw) cfl.push("role_model_bindings"); }
        if (draft.prefBad && byId("cfg-pool-preferred-models")) byId("cfg-pool-preferred-models").value = draft.prefRaw;
        if (draft.poolRolesBad && byId("cfg-pool-allowed-roles")) {
          poolAllowedRoles = normalizePoolAllowedRolesMap(draft.cfg.pool_allowed_roles || {});
          poolRolesBad = true;
          byId("cfg-pool-allowed-roles").value = draft.poolRolesRaw;
          renderMatrix();
          if (next.poolRolesRaw !== prev.poolRolesRaw) cfl.push("pool_allowed_roles");
        }
        dirty = draft.roleBad || draft.prefBad || draft.poolRolesBad || Object.keys(diffPolicy(merged, next.cfg)).length > 0;
        showPolicy(cfl.length ? "远端已更新同字段（" + cfl.join(", ") + "），已保留草稿，请核对后重新预览" : "配置基线已更新，已合并远端未编辑字段并保留草稿，请重新预览");
      }
      if (!keep) { const note = applyNotices.get(project); if (note && (note.failed || note.sha === digests.project)) showPolicy(note.msg); else if (note) applyNotices.delete(project); }
      writeText("cc-scan-status", "已加载");
      if (isAnalyticsPaneVisible() || analyticsWindowLoaded) { analyticsPendingLoad = false; loadAnalytics(); } else { analyticsPendingLoad = true; }
      return "ok";
    } catch (error) {
      if (seq === generation) { writeText("cc-scan-status", error.message); return "failed"; } return "superseded";
    }
    finally { if (seq === generation) { summaryPending = false; syncingPolicy = false; lockPolicy(!loaded); } }
  }
  function mkEl(tag, text, className) { const node = document.createElement(tag); if (className) node.className = className; if (text != null) node.textContent = String(text); return node; }
  function clearNode(node) { if (node.replaceChildren) node.replaceChildren(); else node.textContent = ""; }
  function isFiniteNum(v) { return v !== null && v !== undefined && v !== "" && typeof v !== "boolean" && Number.isFinite(Number(v)); }
  function formatPct(value) { return isFiniteNum(value) ? (Number(value) * 100).toFixed(1) + "%" : "-"; }
  function formatMs(value) { return value == null ? "-" : String(value) + " ms"; }
  function cooldownRow(item, projectId, seq) {
    const pool = String(item?.pool == null ? "" : item.pool), model = String(item?.model_id == null ? "" : item.model_id);
    const remaining = item?.remaining_sec == null ? "?" : Math.max(0, Math.round(Number(item.remaining_sec) || 0));
    const row = mkEl("div", null, "cooldown-row");
    row.appendChild(mkEl("span", pool + " / " + model, "cooldown-id"));
    row.appendChild(mkEl("span", "原因：" + String(item?.cooldown_reason == null ? "-" : item.cooldown_reason), "cooldown-reason"));
    row.appendChild(mkEl("span", "剩余 " + remaining + " 秒", "cooldown-remaining"));
    row.appendChild(mkEl("span", "连续失败 " + String(item?.consecutive_failures == null ? 0 : item.consecutive_failures), "cooldown-failures"));
    const button = mkEl("button", "解除冷却", "btn-clear-cooldown");
    button.type = "button"; button.setAttribute("data-pool", pool); button.setAttribute("data-model", model);
    button.setAttribute("data-project-id", String(projectId || "")); button.setAttribute("data-analytics-seq", String(seq));
    button.disabled = policyLocked || !loaded || isApplying();
    row.appendChild(button);
    return row;
  }
  function renderCooldowns(list, projectId = "", seq = analyticsSeq) {
    const root = byId("cc-cooldown-list"); if (!root) return;
    clearNode(root); root.appendChild(mkEl("h3", "活跃冷却模型", "cfg-sub"));
    const rows = Array.isArray(list) ? list : [];
    if (!rows.length) { root.appendChild(mkEl("p", "当前无活跃冷却模型", "muted")); return; }
    rows.forEach((item) => root.appendChild(cooldownRow(item, projectId, seq)));
  }
  function kpiRow(label, value) {
    const row = mkEl("div", null, "analytics-kpi");
    row.appendChild(mkEl("span", label, "analytics-kpi-label"));
    row.appendChild(mkEl("strong", value, "analytics-kpi-value"));
    return row;
  }
  function poolTable(byPool) {
    const rows = Array.isArray(byPool) ? byPool : [];
    const table = mkEl("table", null, "analytics-table"), head = mkEl("thead"), tr = mkEl("tr");
    ["源池", "尝试", "成功率", "超时率", "P50 耗时", "P95 耗时"].forEach((label) => tr.appendChild(mkEl("th", label)));
    head.appendChild(tr); table.appendChild(head);
    const body = mkEl("tbody");
    rows.forEach((row) => {
      const line = mkEl("tr");
      [String(row?.pool == null ? "-" : row.pool), String(row?.attempts == null ? 0 : row.attempts),
       formatPct(row?.success_rate), formatPct(row?.timeout_rate),
       formatMs(row?.p50_duration_ms), formatMs(row?.p95_duration_ms)].forEach((cell) => line.appendChild(mkEl("td", cell)));
      body.appendChild(line);
    });
    if (!rows.length) { const empty = mkEl("tr"); const cell = mkEl("td", "窗口内暂无派发记录"); cell.colSpan = 6; empty.appendChild(cell); body.appendChild(empty); }
    table.appendChild(body);
    return table;
  }
  function renderHints(recs) {
    const wrap = mkEl("div", null, "analytics-hints");
    wrap.appendChild(mkEl("h3", "调度建议（只读，不会自动改配置）", "cfg-sub"));
    const list = mkEl("ul", null, "analytics-hint-list");
    (Array.isArray(recs?.cooldown_candidates) ? recs.cooldown_candidates : []).forEach((item) => {
      list.appendChild(mkEl("li", "冷却候选 " + String(item?.profile_id == null ? "-" : item.profile_id) + "：" + String(item?.reason == null ? "" : item.reason)));
    });
    (Array.isArray(recs?.weight_hints) ? recs.weight_hints : []).forEach((item) => {
      list.appendChild(mkEl("li", "源池 " + String(item?.pool == null ? "-" : item.pool) + "：" + String(item?.hint == null ? "" : item.hint) + "（成功率 " + formatPct(item?.success_rate) + "，超时率 " + formatPct(item?.timeout_rate) + "）"));
    });
    if (!list.childNodes?.length && !list.children?.length) list.appendChild(mkEl("li", "暂无额外调度建议", "muted"));
    wrap.appendChild(list);
    return wrap;
  }
  function analyticsQuery() {
    const days = byId("cc-analytics-days")?.value || "30";
    const kind = byId("cc-analytics-source-kind")?.value || "all";
    const slice = String(byId("cc-analytics-slice-id")?.value || "").trim();
    let q = "days=" + encodeURIComponent(days) + "&source_kind=" + encodeURIComponent(kind);
    if (slice) q += "&slice_id=" + encodeURIComponent(slice);
    return q;
  }
  function isRedacted(info, costReport) {
    return (info && info.redacted === true) || (costReport && costReport.redacted === true);
  }
  function formatTokenTotal(ts) {
    if (ts && ts.redacted === true) return "[redacted]";
    const total = ts && ts.tokens ? ts.tokens.total_tokens : null;
    return isFiniteNum(total) ? String(total) : "unknown";
  }
  function isFiniteNonNeg(value) {
    return isFiniteNum(value) && Number(value) >= 0;
  }
  function isValidAuditCount(value) {
    return typeof value === "number" && Number.isFinite(value) &&
      Number.isInteger(value) && value >= 0;
  }
  function formatUsd(value) {
    return isFiniteNonNeg(value) ? "$" + Number(value).toFixed(4) : "unknown";
  }
  function formatPartialUsd(value) {
    if (!isFiniteNonNeg(value)) return "零价条目";
    const num = Number(value);
    if (num >= 0.0001) return num.toFixed(4) + " USD";
    if (num > 0) return "< 0.0001 USD";
    return "零价条目";
  }
  function formatPricedCost(info, costReport, breakdown, priced, free, unsplit, unknown) {
    if (unsplit > 0 || unknown > 0) {
      if (priced > 0) {
        return "部分覆盖 · 已定价部分 " + formatPartialUsd(breakdown.known_cost_usd) +
          "（已定价 " + priced + " · 免费 " + free + " · 未拆分 " + unsplit + " · 未知 " + unknown + "）";
      }
      if (free > 0) return "部分覆盖（免费 " + free + " · 未拆分 " + unsplit + " · 未知 " + unknown + "）";
      if (unsplit > 0) return "总 Token 未拆分（未拆分 " + unsplit + " · 未知 " + unknown + "）";
      return "unknown";
    }
    if (priced === 0 && free > 0) return "$0.00 (免费策略)";
    if (priced > 0) {
      const known = breakdown.known_cost_usd;
      if (!isFiniteNonNeg(known)) return "unknown";
      const num = Number(known);
      let amount;
      if (num >= 0.0001) amount = "$" + num.toFixed(4);
      else if (num > 0) amount = "< $0.0001";
      else amount = "$0.0000（已定价零价）";
      return amount + "（已定价 " + priced + " · 免费 " + free + "）";
    }
    return "unknown";
  }
  function formatFallbackCostUsd(info, costReport) {
    const report = costReport && costReport.cost_summary ? costReport.cost_summary : {};
    const summary = info && info.cost_summary ? info.cost_summary : {};
    const ratio = report.cost_coverage_ratio != null ? report.cost_coverage_ratio : summary.cost_coverage_ratio;
    const countsKnown = isFiniteNum(summary.known_count) && isFiniteNum(summary.total_count) && Number(summary.total_count) > 0;
    const hasExactFullCount = countsKnown && Number(summary.known_count) === Number(summary.total_count);
    const hasUncovered = (isFiniteNum(ratio) && Number(ratio) < 1) ||
      (countsKnown && Number(summary.known_count) < Number(summary.total_count));
    const hasTotalCalls = Object.prototype.hasOwnProperty.call(report, "total_calls") && report.total_calls !== null && report.total_calls !== undefined;
    const totalCallsNum = hasTotalCalls && typeof report.total_calls === "number" && Number.isInteger(report.total_calls) ? report.total_calls : null;
    const ratioProvesFull = isFiniteNum(ratio) && Number(ratio) === 1 &&
      (!hasTotalCalls || (totalCallsNum !== null && totalCallsNum > 0 && totalCallsNum < 20000));
    const isFullCoverage = !hasUncovered && (hasExactFullCount || ratioProvesFull);
    const rawAmt = report.total_cost_usd != null ? report.total_cost_usd : (summary.known_cost_usd != null ? summary.known_cost_usd : null);
    if (isFullCoverage && isFiniteNonNeg(rawAmt)) return "$" + Number(rawAmt).toFixed(4);
    if (hasUncovered) {
      if (!isFiniteNonNeg(rawAmt)) return "部分覆盖（无可用金额）";
      return "部分覆盖 · 已定价部分 " + formatPartialUsd(rawAmt);
    }
    return "unknown";
  }
  function formatCostUsd(info, costReport) {
    if (isRedacted(info, costReport)) return "[redacted]";
    const breakdown = info && info.cost_breakdown && typeof info.cost_breakdown === "object" && !Array.isArray(info.cost_breakdown)
      ? info.cost_breakdown : null;
    if (breakdown) {
      const validCount = (key) => Object.prototype.hasOwnProperty.call(breakdown, key) &&
        typeof breakdown[key] !== "boolean" && Number.isInteger(breakdown[key]) && breakdown[key] >= 0;
      if (!validCount("priced_count") || !validCount("free_tier_count") ||
          !validCount("total_tokens_unsplit_count") || !validCount("unknown_count")) return "unknown";
      return formatPricedCost(info, costReport, breakdown,
        breakdown.priced_count, breakdown.free_tier_count,
        breakdown.total_tokens_unsplit_count, breakdown.unknown_count);
    }
    return formatFallbackCostUsd(info, costReport);
  }
  function formatCostCoverage(info, costReport) {
    if (isRedacted(info, costReport)) return "[redacted]";
    const report = costReport && costReport.cost_summary ? costReport.cost_summary : {};
    const summary = info && info.cost_summary ? info.cost_summary : {};
    const breakdown = info && info.cost_breakdown && typeof info.cost_breakdown === "object" && !Array.isArray(info.cost_breakdown)
      ? info.cost_breakdown : null;
    const ratio = breakdown && isFiniteNum(breakdown.cost_coverage_ratio) ? breakdown.cost_coverage_ratio
      : (isFiniteNum(report.cost_coverage_ratio) ? report.cost_coverage_ratio : summary.cost_coverage_ratio);
    if (!isFiniteNum(ratio)) return "unknown";
    const ratioNum = Number(ratio);
    if (ratioNum >= 0 && ratioNum < 1 && Math.round(ratioNum * 100) >= 100) {
      return (Math.floor(ratioNum * 10000) / 100).toFixed(2) + "%";
    }
    return Math.round(ratioNum * 100) + "%";
  }
  function formatCreditCoverage(info, costReport) {
    if (isRedacted(info, costReport)) return "[redacted]";
    const breakdown = info && info.cost_breakdown && typeof info.cost_breakdown === "object" && !Array.isArray(info.cost_breakdown)
      ? info.cost_breakdown : null;
    if (!breakdown) return "unknown";
    const hasKey = (key) => Object.prototype.hasOwnProperty.call(breakdown, key);
    if (!hasKey("credit_known_count") || !hasKey("total_count") || !hasKey("known_credit_units")) return "unknown";
    const known = breakdown.credit_known_count, total = breakdown.total_count, units = breakdown.known_credit_units;
    if (!isFiniteNonNeg(known) || !Number.isInteger(Number(known)) ||
        !isFiniteNonNeg(total) || !Number.isInteger(Number(total)) || !isFiniteNonNeg(units)) return "unknown";
    const unitsNum = Number(units);
    if (unitsNum === 0) return "0x（零积分）（" + String(known) + "/" + String(total) + "）";
    return String(Number(unitsNum.toFixed(4))) + "x（" + String(known) + "/" + String(total) + "）";
  }
  function renderKpis(root, info, costReport, costOnly) {
    const ov = info.overall && typeof info.overall === "object" ? info.overall : {};
    const e3 = info.recommendations?.e3_routing_summary || {};
    const kpis = mkEl("div", null, "analytics-kpis");
    if (!costOnly) {
      kpis.appendChild(kpiRow("总派发", isFiniteNum(ov.attempts) ? String(ov.attempts) + " 次" : "unknown"));
      kpis.appendChild(kpiRow("成功率", formatPct(ov.success_rate)));
      kpis.appendChild(kpiRow("超时率", formatPct(ov.timeout_rate)));
      kpis.appendChild(kpiRow("P50 耗时", formatMs(ov.p50_duration_ms)));
      kpis.appendChild(kpiRow("P95 耗时", formatMs(ov.p95_duration_ms)));
      kpis.appendChild(kpiRow("EXEC-E3 零积分占比", formatPct(e3.zero_credit_share)));
    }
    const ts = (info && info.token_summary) || (costReport && costReport.token_summary);
    const redacted = isRedacted(info, costReport);
    kpis.appendChild(kpiRow("Token 汇总", formatTokenTotal(redacted ? {redacted: true} : ts)));
    kpis.appendChild(kpiRow("估算成本 USD", formatCostUsd(info, costReport)));
    kpis.appendChild(kpiRow("成本覆盖度", formatCostCoverage(info, costReport)));
    kpis.appendChild(kpiRow("相对倍率覆盖", formatCreditCoverage(info, costReport)));
    root.appendChild(kpis);
  }
  function renderStrata(root, costReport, info) {
    root.appendChild(mkEl("h3", "三层策略对齐与漂移", "cfg-sub"));
    if (costReport && costReport._load_error) {
      root.appendChild(mkEl("p", "成本报告暂不可用：" + String(costReport._load_error), "muted"));
      return;
    }
    const strata = (costReport && costReport.strata) || {};
    if (!Object.keys(strata).length) { root.appendChild(mkEl("p", "暂无分层统计数据", "muted")); return; }
    const grid = mkEl("div", null, "analytics-strata-grid");
    const viewer = isRedacted(info, costReport);
    ["free_exec", "paid_exec", "audit"].forEach((name) => {
      const s = strata[name]; if (!s) return;
      const card = mkEl("div", null, "analytics-stratum");
      card.appendChild(mkEl("h4", name));
      const body = mkEl("div", null, "analytics-stratum-body");
      const shares = s.actual_share && typeof s.actual_share === "object" ? s.actual_share : {};
      const targets = s.target_share && typeof s.target_share === "object" ? s.target_share : {};
      const shareText = (map) => Object.keys(map).map((p) => p + " " + formatPct(map[p])).join(" · ") || "unknown";
      body.appendChild(mkEl("div", "尝试数：" + String(s.calls == null ? 0 : s.calls)));
      body.appendChild(mkEl("div", "目标占比：" + (viewer ? "[redacted]" : shareText(targets))));
      body.appendChild(mkEl("div", "实际占比：" + (viewer ? "[redacted]" : shareText(shares))));
      body.appendChild(mkEl("div", "漂移 delta：" + (isFiniteNum(s.drift_delta) ? String(s.drift_delta) : "unknown")));
      card.appendChild(body);
      const drift = s.weight_drift_alert === true;
      card.appendChild(mkEl("span", drift ? "weight_drift" : "aligned",
        "analytics-badge-" + (drift ? "warn" : "ok")));
      if (s.attribution) card.appendChild(mkEl("div", "归因：" + String(s.attribution), "analytics-stratum-body"));
      grid.appendChild(card);
    });
    root.appendChild(grid);
  }
  function analyticsDimTable(rows, keyField) {
    const list = Array.isArray(rows) ? rows : [];
    const table = mkEl("table", null, "analytics-table"), head = mkEl("thead"), tr = mkEl("tr");
    ["维度", "尝试", "成功率", "超时率", "P50 耗时", "P95 耗时"].forEach((label) => tr.appendChild(mkEl("th", label)));
    head.appendChild(tr); table.appendChild(head);
    const body = mkEl("tbody");
    list.forEach((row) => {
      const line = mkEl("tr");
      const label = keyField === "model"
        ? (row?.profile_id || (row?.pool ? row.pool + ":" + row.model : row?.model) || "-")
        : (row?.[keyField] == null ? "-" : row[keyField]);
      [String(label),
       String(row?.attempts == null ? 0 : row.attempts),
       formatPct(row?.success_rate), formatPct(row?.timeout_rate),
       formatMs(row?.p50_duration_ms), formatMs(row?.p95_duration_ms)].forEach((cell) => line.appendChild(mkEl("td", cell)));
      body.appendChild(line);
    });
    if (!list.length) { const cell = mkEl("td", "窗口内暂无记录"); cell.colSpan = 6; const empty = mkEl("tr"); empty.appendChild(cell); body.appendChild(empty); }
    table.appendChild(body);
    return table;
  }
  function seatTable(rows) {
    const list = Array.isArray(rows) ? rows : [];
    const table = mkEl("table", null, "analytics-table"), head = mkEl("thead"), tr = mkEl("tr");
    ["席位", "调用", "成功率", "超时率", "平均耗时", "成本 USD"].forEach((label) => tr.appendChild(mkEl("th", label)));
    head.appendChild(tr); table.appendChild(head);
    const body = mkEl("tbody");
    list.forEach((row) => {
      const line = mkEl("tr");
      const seat = [row?.pool, row?.model, row?.role].filter((v) => v != null).join(" / ") || "-";
      const usd = formatUsd(row?.cost_usd);
      [seat, String(row?.calls == null ? 0 : row.calls), formatPct(row?.ok_rate),
       formatPct(row?.timeout_rate), formatMs(row?.avg_duration_ms), usd].forEach((cell) => line.appendChild(mkEl("td", cell)));
      body.appendChild(line);
    });
    if (!list.length) { const cell = mkEl("td", "窗口内暂无席位记录"); cell.colSpan = 6; const empty = mkEl("tr"); empty.appendChild(cell); body.appendChild(empty); }
    table.appendChild(body);
    return table;
  }
  function renderAnalyticsTabs(root, info, costReport) {
    root.appendChild(mkEl("h3", "多维明细", "cfg-sub"));
    const tabs = mkEl("div", null, "analytics-tabs");
    [["pool", "按源池"], ["model", "按模型"], ["role", "按角色"], ["seat", "按席位/先验"]].forEach((entry) => {
      const btn = mkEl("button", entry[1], "analytics-tab" + (entry[0] === activeAnalyticsTab ? " is-active" : ""));
      btn.type = "button"; btn.setAttribute("data-analytics-tab", entry[0]);
      tabs.appendChild(btn);
    });
    root.appendChild(tabs);
    const wrap = mkEl("div", null, "table-wrap");
    wrap.setAttribute("data-analytics-detail", activeAnalyticsTab);
    if (isRedacted(info, costReport)) {
      const countText = (value) => isFiniteNum(value) ? String(value) : "[redacted]";
      const seatText = isFiniteNum(costReport?.seat_count) ? String(costReport.seat_count) : "[redacted]";
      wrap.appendChild(mkEl("p", "脱敏摘要：池 " + countText(info.pool_count) + " / 模型 " + countText(info.model_count) + " / 角色 " + countText(info.role_count) + " / 席位 " + seatText + "（[redacted]）", "muted"));
    } else if (activeAnalyticsTab === "seat") {
      const prior = (costReport && costReport.public_prior) || {};
      wrap.appendChild(mkEl("p", "公开先验：" + String(prior.status || "unknown"), "muted"));
      wrap.appendChild(seatTable(costReport && costReport.by_seat));
    } else {
      const source = activeAnalyticsTab === "model" ? info.by_model : (activeAnalyticsTab === "role" ? info.by_role : info.by_pool);
      const field = activeAnalyticsTab === "model" ? "model" : (activeAnalyticsTab === "role" ? "role" : "pool");
      wrap.appendChild(analyticsDimTable(source, field));
    }
    root.appendChild(wrap);
  }
  function renderAuditSection(root, costReport, info) {
    root.appendChild(mkEl("h3", "审计结论与运行时失败码", "cfg-sub"));
    if (costReport && costReport._load_error) { root.appendChild(mkEl("p", "成本报告暂不可用", "muted")); return; }
    const redacted = !!(costReport && costReport.redacted === true) || isRedacted(info, costReport);
    const missingText = redacted ? "[redacted]" : "unknown";
    const verdicts = costReport && costReport.audit_verdicts && typeof costReport.audit_verdicts === "object" &&
      !Array.isArray(costReport.audit_verdicts) ? costReport.audit_verdicts : {};
    const failures = costReport && costReport.runtime_failures && typeof costReport.runtime_failures === "object" &&
      !Array.isArray(costReport.runtime_failures) ? costReport.runtime_failures : {};
    const wrap = mkEl("div", null, "analytics-audit");
    const verdictText = ["PASS", "SUPPORT", "CHANGES_REQUESTED", "BLOCK"].map((k) =>
      k + "=" + (isValidAuditCount(verdicts[k]) ? String(verdicts[k]) : missingText)).join(" · ");
    wrap.appendChild(mkEl("p", "审计结论：" + verdictText, "muted"));
    const rejectionsText = isValidAuditCount(costReport?.audit_rejections)
      ? String(costReport.audit_rejections) : missingText;
    wrap.appendChild(mkEl("p", "拒绝数：" + rejectionsText, "muted"));
    let codeText = missingText;
    if (!redacted && failures.by_code != null) {
      const codes = typeof failures.by_code === "object" && !Array.isArray(failures.by_code) ? failures.by_code : {};
      const keys = Object.keys(codes);
      codeText = keys.length ? keys.map((k) => k + "=" + codes[k]).join(" · ") : "无";
    }
    const totalText = isValidAuditCount(failures.total) ? String(failures.total) : missingText;
    const timeoutsText = isValidAuditCount(failures.timeouts) ? String(failures.timeouts) : missingText;
    wrap.appendChild(mkEl("p", "运行时失败：" + totalText + "（超时 " + timeoutsText + "）· 失败码：" + codeText, "muted"));
    root.appendChild(wrap);
  }
  function renderCostOnly(root, info, costReport) {
    if (!costReport || costReport._load_error) {
      renderStrata(root, costReport, info);
      renderAuditSection(root, costReport, info);
      return;
    }
    root.appendChild(mkEl("h3", "成本报告概览", "cfg-sub"));
    renderKpis(root, {}, costReport, true);
    renderStrata(root, costReport, info);
    const wrap = mkEl("div", null, "table-wrap");
    wrap.setAttribute("data-analytics-detail", "cost");
    if (isRedacted(info, costReport)) {
      const seatText = isFiniteNum(costReport.seat_count) ? String(costReport.seat_count) : "[redacted]";
      wrap.appendChild(mkEl("p", "脱敏摘要：席位 " + seatText + "（[redacted]）", "muted"));
    } else {
      const prior = costReport.public_prior || {};
      wrap.appendChild(mkEl("p", "公开先验：" + String(prior.status || "unknown"), "muted"));
      wrap.appendChild(seatTable(costReport.by_seat));
    }
    root.appendChild(wrap);
    renderAuditSection(root, costReport, info);
  }
  function renderAnalytics(data, costReport, analyticsFailed) {
    const root = byId("cc-analytics-summary"); if (!root) return;
    clearNode(root);
    const valid = !!data && typeof data === "object" && !Array.isArray(data) && Object.keys(data).length > 0;
    const info = valid ? data : {};
    if (analyticsFailed === true || !valid) {
      root.appendChild(mkEl("p", "派发统计暂不可用，请点击「刷新统计」重试", "muted"));
      renderCostOnly(root, info, costReport);
      return;
    }
    root.appendChild(mkEl("h3", "派发统计概览", "cfg-sub"));
    renderKpis(root, info, costReport, false);
    renderStrata(root, costReport, info);
    renderAnalyticsTabs(root, info, costReport);
    renderAuditSection(root, costReport, info);
    root.appendChild(renderHints(info.recommendations));
  }
  function isAnalyticsPaneVisible() {
    const pane = byId("view-config");
    return !pane || !pane.classList || !pane.classList.contains("hidden");
  }
  function flushPendingAnalytics() {
    if (analyticsPendingLoad && isAnalyticsPaneVisible()) {
      analyticsPendingLoad = false;
      loadAnalytics();
    }
  }
  function resetProjectScopedAnalyticsState() {
    analyticsSeq++;
    lastAnalyticsData = null;
    lastCostReport = null;
    lastAnalyticsFailed = false;
    analyticsPendingLoad = false;
    const summaryRoot = byId("cc-analytics-summary"); if (summaryRoot) summaryRoot.innerHTML = "";
    renderCooldowns([], "", analyticsSeq);
    const cooldownRoot = byId("cc-cooldown-list"); if (cooldownRoot) cooldownRoot.innerHTML = "";
    setCooldownStatus("");
  }
  const policyInputIds = ["cfg-ranking-preference", "cfg-allowed-sources", "cfg-include-models", "cfg-exclude-models",
    "cfg-pool-preferred-models", "cfg-role-model-bindings", "cfg-quorum-reviewers", "cfg-quorum-supervisors",
    "cfg-cost-balance-mode", "cfg-pool-allowed-roles", "cfg-public-prior-path", "cfg-probe-budget-per-dispatch",
    "cfg-allowed-audit-granularities", "cfg-advisory-seats-enabled", "cfg-advisory-seat-count",
    "cfg-audit-quorum-shortage-strategy", "cfg-plan-cross-review-mode",
    "cfg-cost-tolerance-ratio", "cfg-advisory-paid-cost-cap-ratio"];
  function clearPolicyInputs() {
    for (const id of policyInputIds) {
      const node = byId(id); if (!node) continue;
      if (node.type === "checkbox") node.checked = false; else node.value = "";
    }
    document.querySelectorAll("input[data-credit-tier], select[data-role-binding]").forEach(node => { node.value = ""; });
    const matrix = byId("cc-pool-model-matrix"); if (matrix) matrix.innerHTML = "";
  }
  function hasPolicyInputs() {
    return policyInputIds.some(id => { const node = byId(id); return node && (node.type === "checkbox" ? node.checked : Boolean(node.value)); })
      || Boolean(byId("cc-pool-model-matrix")?.innerHTML)
      || Array.from(document.querySelectorAll("input[data-credit-tier], select[data-role-binding]")).some(node => Boolean(node.value));
  }
  function invalidateControlCenterAuthState() {
    resetProjectScopedAnalyticsState();
    generation++;
    summaryPending = false; syncingPolicy = false; loaded = false; dirty = false; resetDraftMaps(); baseSnap = null; hasProjectSha = false;
    clearPreviewOnly(); showPolicy(""); renderModels([], []); lastProvenance = {}; effectivePoolModelControls = {}; poolModelControlsProvenance = {}; fillPolicy({});
    clearPolicyInputs(); lockPolicy(true);
  }
  window.__coopInvalidateControlCenterAuth = invalidateControlCenterAuthState;
  async function loadAnalytics() {
    analyticsPendingLoad = false;
    const seq = ++analyticsSeq;
    const project = activeProject();
    const query = analyticsQuery();
    const analyticsUrl = withProject("/api/v1/control-center/analytics?" + query);
    const costUrl = withProject("/api/v1/control-center/cost-report?" + query);
    let batchRedacted = false;
    const applyEarlyRedactionIfNeeded = (resp) => {
      if (seq !== analyticsSeq) return;
      if (resp && typeof resp === "object" && resp.redacted === true) {
        batchRedacted = true;
        lastAnalyticsData = null;
        lastCostReport = null;
        lastAnalyticsFailed = false;
        const summaryRoot = byId("cc-analytics-summary");
        if (summaryRoot) summaryRoot.innerHTML = "";
        const cooldownRoot = byId("cc-cooldown-list");
        if (cooldownRoot) cooldownRoot.innerHTML = "";
      }
    };
    const guardResponse = function (res) { applyEarlyRedactionIfNeeded(res); return res; };
    const results = await Promise.allSettled([
      coreRequest(analyticsUrl, "cc_analytics").then(function (res) { applyEarlyRedactionIfNeeded(res); return res; }),
      coreRequest(costUrl, "cc_cost_report").then(function (res) { applyEarlyRedactionIfNeeded(res); return res; })
    ]);
    if (seq !== analyticsSeq || project !== activeProject()) return null;
    const rawAnalytics = results[0].status === "fulfilled" ? results[0].value : null;
    const analyticsFailed = !rawAnalytics || typeof rawAnalytics !== "object" || Array.isArray(rawAnalytics) || !Object.keys(rawAnalytics).length;
    const analytics = analyticsFailed ? null : rawAnalytics;
    let cost = results[1].status === "fulfilled" ? results[1].value : null;
    if (!cost) {
      const reason = results[1].reason;
      cost = { _load_error: String(reason?.message || reason || "unavailable") };
    }
    const redactedMode = batchRedacted || isRedacted(analytics, cost);
    if (redactedMode) {
      const safeAnalytics = {
        redacted: true,
        window_days: (analytics && typeof analytics.window_days === "number" ? analytics.window_days : undefined),
        total_calls: (analytics && typeof analytics.total_calls === "number" ? analytics.total_calls : undefined)
      };
      const safeCostReport = { redacted: true };
      lastAnalyticsData = safeAnalytics;
      lastCostReport = safeCostReport;
      lastAnalyticsFailed = false;
      const cooldownRoot = byId("cc-cooldown-list");
      if (cooldownRoot) cooldownRoot.innerHTML = "";
      const serverRedactedCost = !!(cost && cost.redacted === true);
      if (serverRedactedCost) {
        const compatCost = { redacted: true };
        if (isFiniteNonNeg(cost.seat_count) && Number.isInteger(Number(cost.seat_count))) {
          compatCost.seat_count = Number(cost.seat_count);
        }
        if (cost.strata && typeof cost.strata === "object" && !Array.isArray(cost.strata)) {
          compatCost.strata = {};
          ["free_exec", "paid_exec", "audit"].forEach(function (name) {
            const row = cost.strata[name];
            if (!row || typeof row !== "object") return;
            compatCost.strata[name] = {
              calls: isFiniteNum(row.calls) ? Number(row.calls) : null,
              weight_drift_alert: row.weight_drift_alert === true
            };
          });
        }
        const rawVerdicts = cost.audit_verdicts && typeof cost.audit_verdicts === "object" &&
          !Array.isArray(cost.audit_verdicts) ? cost.audit_verdicts : {};
        const compatVerdicts = {};
        ["PASS", "SUPPORT", "CHANGES_REQUESTED", "BLOCK"].forEach(function (name) {
          if (isValidAuditCount(rawVerdicts[name])) compatVerdicts[name] = rawVerdicts[name];
        });
        compatCost.audit_verdicts = compatVerdicts;
        if (isValidAuditCount(cost.audit_rejections)) {
          compatCost.audit_rejections = cost.audit_rejections;
        }
        const rawFailures = cost.runtime_failures && typeof cost.runtime_failures === "object" &&
          !Array.isArray(cost.runtime_failures) ? cost.runtime_failures : {};
        const compatFailures = { failure_codes: "[redacted]" };
        if (isValidAuditCount(rawFailures.total)) compatFailures.total = rawFailures.total;
        if (isValidAuditCount(rawFailures.timeouts)) compatFailures.timeouts = rawFailures.timeouts;
        compatCost.runtime_failures = compatFailures;
        lastCostReport = compatCost;
        renderAnalytics(safeAnalytics, compatCost, false);
        return safeAnalytics;
      }
      renderAnalytics(safeAnalytics, safeCostReport, false);
      return safeAnalytics;
    }
    lastAnalyticsData = analytics;
    lastCostReport = cost;
    lastAnalyticsFailed = analyticsFailed;
    if (analyticsFailed) renderCooldowns([], project, seq);
    else renderCooldowns(Array.isArray(analytics.active_cooldowns) ? analytics.active_cooldowns : [], project, seq);
    renderAnalytics(analytics, cost, analyticsFailed);
    return analytics;
  }
  function setCooldownStatus(message) {
    const text = String(message == null ? "" : message), node = byId("cc-cooldown-status");
    if (node) { node.textContent = text; node.hidden = !text.trim(); }
    return text;
  }
  function writeCooldownFeedback(message) {
    const text = setCooldownStatus(message);
    writeText("cc-scan-status", text);
  }
  async function clearCooldown(pool, model, btnProject, btnSeq) {
    const curProject = activeProject();
    if (!Boolean(btnProject) || btnProject !== curProject || typeof btnSeq !== "string" || !/^\d+$/.test(btnSeq) || btnSeq !== String(analyticsSeq) || loaded !== true || policyLocked || isApplying()) {
      writeCooldownFeedback("项目已切换或配置未就绪，已取消过期解除冷却操作"); return;
    }
    if (!pool || !model) return;
    try {
      await request("/api/v1/control-center/cooldown/clear", {pool: String(pool), model: String(model), project_id: btnProject});
      writeCooldownFeedback("已解除冷却：" + String(pool) + " / " + String(model));
    } catch (error) { writeCooldownFeedback("解除冷却失败：" + String(error?.message || error)); }
    if (btnProject === activeProject() && btnSeq === String(analyticsSeq)) await loadAnalytics();
  }
  async function onScan() {
    if (isApplying()) return;
    const seq = ++scanSeq, start = generation, project = activeProject(), current = () => !isApplying(project) && seq === scanSeq && start === generation && project === activeProject();
    writeText("cc-scan-status", "探测中…");
    try {
      const result = await request(withProject("/api/v1/discover/scan"), {project_id: project}), ms = result.matrix_sync || {}; if (!current()) return;
      const staleSha = ms.status === "stale_scan_superseded" || (hasProjectSha && ms.project_sha256 !== undefined && ms.project_sha256 !== digests.project) || (digests.global !== null && ms.global_sha256 !== undefined && ms.global_sha256 !== digests.global) || (currentEffectiveDigest && ms.config_digest && currentEffectiveDigest !== ms.config_digest);
      if (staleSha) {
        const sumSt = await loadSummary(true); if (project !== activeProject()) return;
        if (sumSt === "superseded") { if (ms.resync_status !== "failed") return;
          if (seq === scanSeq) writeText("cc-scan-status", "已忽略过期扫描结果；能力矩阵重同步失败：" + String(ms.resync_error || "unknown") + "，请再次点击「扫描模型」重试"); return; }
        const sumOk = sumSt === "ok", sumErr = sumOk ? "" : String(byId("cc-scan-status")?.textContent || "summary_failed");
        const rsNote = ms.resync_status === "synced" ? "（能力矩阵已重同步）" : (ms.resync_status === "failed" ? "；能力矩阵重同步失败：" + String(ms.resync_error || "unknown") + "，请再次点击「扫描模型」重试" : "（能力矩阵未执行重同步，请再次点击「扫描模型」刷新）");
        const msg = sumOk
          ? (ms.resync_status === "synced" ? "配置已更新，已忽略过期扫描结果并同步最新基线" : "已忽略过期扫描结果并加载最新基线" + rsNote)
          : "已忽略过期扫描结果" + (ms.resync_status === "failed" ? "" : rsNote) + "，且最新配置基线加载失败：" + sumErr + (ms.resync_status === "failed" ? rsNote : "");
        writeText("cc-scan-status", msg); if ((!sumOk || ms.resync_status !== "synced") && !dirty && !applyNotices.get(project)?.failed) showPolicy(msg);
        return;
      }
      writeText("cc-scan-status", "已探测 " + clock(Date.now()) + (dirty ? " · 已保留草稿" : ""));
      if (!dirty && loaded) { scanProbes = result.probes || {}; renderModels(result.models, result.pools); renderMatrix(); }
      if (ms.status === "synced") {
        applyNotices.delete(project); if (!dirty) showPolicy("模型扫描完成 · 能力矩阵已同步恢复");
        window.dispatchEvent(new CustomEvent("coop:matrix-synced", {detail: {project_id: project, config_digest: ms.config_digest || currentEffectiveDigest || "", project_sha256: ms.project_sha256 !== undefined ? ms.project_sha256 : digests.project, global_sha256: ms.global_sha256 !== undefined ? ms.global_sha256 : digests.global}}));
      } else if (ms.status === "failed") writeText("cc-scan-status", "已探测，但能力矩阵同步失败：" + String(ms.error || "unknown"));
    } catch (error) { if (current()) writeText("cc-scan-status", error.message); }
  }
  function setApplyEnabled(enabled) { const button = byId("btn-model-policy-apply"); if (button) button.disabled = !enabled; }
  function showPolicy(html, trusted) { const node = byId("cc-model-policy-output"); if (!node) return; node.innerHTML = trusted ? html : esc(html); node.hidden = !String(node.textContent || "").trim(); }
  function effMapVal(k, mapObj, sk) {
    if (mapObj && typeof mapObj === "object" && Object.hasOwn(mapObj, sk)) { if (k === "pool_gates") return mapObj[sk]?.enabled ?? !!mapObj[sk]; if (k === "pool_usage_weights") return Number(mapObj[sk]); return mapObj[sk] ?? null; }
    if (k === "pool_gates") return Boolean(baseSnap?.raw?.default_pool_enabled ?? true); if (k === "pool_usage_weights") return 1; return null;
  }
  function previewConflicts(diff, result) {
    if (!baseSnap || !Array.isArray(result.changed_fields)) return [];
    const cfl = [];
    for (const k of Object.keys(diff)) {
      const cf = result.changed_fields.find(r => r && r.field === k), srv = cf && Object.hasOwn(cf, "old_value") ? cf.old_value : (result.next_effective && typeof result.next_effective === "object" ? result.next_effective[k] : undefined);
      if (srv === undefined) continue;
      if (SCALARS.includes(k)) { const b = Object.hasOwn(baseSnap.raw, k) ? baseSnap.raw[k] : baseSnap.cfg[k]; if (JSON.stringify(srv ?? null) !== JSON.stringify(b ?? null)) cfl.push(k); }
      else for (const sk of Object.keys(diff[k] || {})) { if (JSON.stringify(effMapVal(k, srv, sk)) !== JSON.stringify(effMapVal(k, baseSnap.raw?.[k], sk))) cfl.push(k + "." + sk); }
    }
    return cfl;
  }
  async function onPreview() {
    if (isApplying() || !loaded) {
      showPolicy(isApplying() ? "配置正在保存中，请稍候" : "请等待当前项目配置加载完成");
      return null;
    }
    clearPreviewOnly(); showPolicy("");
    if (poolRolesBad) { showPolicy("按池允许角色 JSON 非法，请修正后重试"); return null; }
    const seq = revision, gen = generation, project = activeProject(), scope = "project";
    try {
      const full = buildFullPolicy(), diff = baseSnap ? diffPolicy(full, baseSnap.cfg) : full;
      if (!Object.keys(diff).length) {
        dirty = false; draftTiers = {}; draftCreds = {}; draftGates = {}; draftWeights = {};
        showPolicy("当前无未保存配置变更");
        return null;
      }
      const patch = withTierTaxonomyVersion(dirty && baseSnap ? diff : full);
      const result = await request(withProject("/api/v1/config/preview"), {patch: patch, target_scope: scope, project_id: project || undefined});
      if (isApplying(project) || seq !== revision || gen !== generation || !loaded || project !== activeProject()) return null;
      if (!Object.prototype.hasOwnProperty.call(result, "base_sha256") || (result.base_sha256 !== null && !okSha(result.base_sha256))) throw new Error("预览响应缺少基线摘要");
      if (result.target_scope !== undefined && result.target_scope !== scope) throw new Error("预览响应作用域不匹配");
      const nPid = result.next_effective?.project_id;
      if (typeof nPid === "string" && scope === "project" && project && nPid !== project) throw new Error("预览响应项目不匹配");
      const cfl = previewConflicts(diff, result);
      if (cfl.length || (!dirty && hasProjectSha && result.next_effective && result.base_sha256 !== digests.project)) {
        await loadSummary(true);
        showPolicy(cfl.length ? "检测到远端已更新同字段（" + cfl.join(", ") + "），已同步最新基线并保留草稿，请核对后重新预览" : "检测到远端模型策略已更新，已同步最新基线，请核对后重新预览");
        return null;
      }
      const op = {};
      lastPatch = patch; lastPatchProject = project;
      lastPreviewOp = op; lastPreviewRev = seq; lastPreviewGen = gen;
      previewSha = Object.prototype.hasOwnProperty.call(result, "base_sha256") ? result.base_sha256 : null;
      renderAlignmentPreview(result.config_alignment_preview);
      showPolicy(policyHtml(result), true); setApplyEnabled(true);
      return op;
    } catch (error) {
      if (seq === revision && project === activeProject()) showPolicy(error.message || "preview failed");
      return null;
    }
  }
  async function onApply() {
    if (isApplying() || !lastPatch || !lastPreviewOp || !loaded || lastPatchProject !== activeProject() || lastPreviewRev !== revision || lastPreviewGen !== generation) return;
    const scope = "project", patch = withTierTaxonomyVersion(lastPatch), project = lastPatchProject, op = {}, expectedSha = previewSha === undefined ? digests[scope] : previewSha;
    applyingOps.set(project, op);
    lastPatch = null; lastPatchProject = "";
    lastPreviewOp = null; lastPreviewRev = -1; lastPreviewGen = -1;
    setApplyEnabled(false); lockPolicy(true);
    let result = null, failure = null;
    try {
      result = await request(withProject("/api/v1/config/apply"), {patch, target_scope: scope, project_id: project || undefined, expected_sha256: previewSha === undefined ? digests[scope] : previewSha});
      if (result.applied !== true) throw new Error("配置未生效");
      if (!okSha(result.applied_sha256)) throw new Error("应用结果缺少可核验摘要");
      if (result.target_scope !== undefined && result.target_scope !== scope) throw new Error("应用响应作用域不匹配");
      if (result.previous_sha256 !== undefined && result.previous_sha256 !== expectedSha) throw new Error("应用响应基线摘要不匹配");
      if (scope === "project" && project) { const rPid = result.effective_config?.effective?.project_id ?? result.effective_config?.project_id; if (typeof rPid === "string" && rPid !== project) throw new Error("应用响应项目不匹配"); }
    } catch (error) { failure = error; }
    finally { if (applyingOps.get(project) === op) applyingOps.delete(project); }
    if (project !== activeProject()) return;
    if (failure) { showPolicy("保存失败：" + (failure.message || "apply failed")); if (loaded) lockPolicy(false); else await loadSummary(false); return; }
    dirty = false; resetDraftMaps();
    const msg = "已保存并生效 · " + String(result.applied_sha256 || "ok") + matrixSyncSuffix(result.matrix_sync);
    applyNotices.set(project, {sha: result.applied_sha256, scope, digest: result.effective_config?.effective_digest || result.matrix_sync?.config_digest || "", msg, failed: !!(result.matrix_sync && result.matrix_sync.status && result.matrix_sync.status !== "synced")});
    showPolicy(msg);
    await loadSummary();
    if (project === activeProject()) showPolicy(msg);
    if (project !== activeProject()) return;
    bind.selfApplying = true;
    try { window.dispatchEvent(new CustomEvent("coop:config-applied", {detail: {project_id: project, source: "control-center-ui", applied_sha256: result.applied_sha256 || null}})); } finally { bind.selfApplying = false; }
  }
  async function onSaveAndApply() { const op = await onPreview(); if (op && op === lastPreviewOp && lastPatch) await onApply(); }
  async function onSaveClick() {
    const project = activeProject();
    if (isApplying(project) || isSaving(project)) return;
    const saveOp = {};
    savingOps.set(project, saveOp);
    syncSaveBtn();
    try { await onSaveAndApply(); }
    finally {
      if (savingOps.get(project) === saveOp) savingOps.delete(project);
      syncSaveBtn();
    }
  }
  function armAutoProbe() { clearInterval(probeTimer); if (byId("cc-auto-probe").checked) probeTimer = setInterval(() => { if (!byId("view-config")?.classList.contains("hidden")) onScan(); }, 120000); }
  function syncPolicyToolbar(group) {
    const toolbar = byId("cc-policy-toolbar");
    if (!toolbar) return;
    const show = group === "scheduler" || group === "pools";
    toolbar.hidden = !show;
    if (toolbar.hasAttribute && toolbar.hasAttribute("data-disabled-for-pane")) toolbar.removeAttribute?.("data-disabled-for-pane");
    if (toolbar.classList && toolbar.classList.remove) toolbar.classList.remove("disabled-for-pane");
  }
  function activateSettingsGroup(group) {
    if (!group) return false;
    const studio = byId("control-center-studio"), scope = studio && studio.querySelectorAll ? studio : document;
    const panes = scope.querySelectorAll(".settings-pane") || [];
    let hasTarget = false;
    panes.forEach((pane) => { if (pane.getAttribute && pane.getAttribute("data-settings-group") === group) hasTarget = true; });
    if (!hasTarget) return false;
    panes.forEach((pane) => {
      const on = pane.getAttribute && pane.getAttribute("data-settings-group") === group;
      if (pane.classList && pane.classList.toggle) pane.classList.toggle("is-active", !!on);
    });
    (scope.querySelectorAll(".settings-nav-btn") || []).forEach((btn) => {
      const on = btn.getAttribute && btn.getAttribute("data-settings-target") === group;
      if (btn.classList && btn.classList.toggle) btn.classList.toggle("is-active", !!on);
      if (btn.setAttribute) btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    syncPolicyToolbar(group);
    return true;
  }
  function revealSettingsTarget(targetId) {
    if (!targetId) return false;
    const target = byId(targetId); if (!target) return false;
    const pane = target.closest ? target.closest(".settings-pane") : null;
    if (pane && pane.getAttribute) activateSettingsGroup(pane.getAttribute("data-settings-group"));
    let cur = target;
    while (cur) {
      const det = cur.closest ? cur.closest("details") : null;
      if (!det) break;
      det.open = true;
      cur = det.parentElement || det.parentNode;
    }
    if (typeof target.scrollIntoView === "function") target.scrollIntoView({behavior: "smooth", block: "start"});
    return true;
  }
  function reloadSettingsSubmodules(projectId) {
    const pid = projectId === undefined ? activeProject() : projectId;
    if (typeof window === "undefined" || !window) return;
    try {
      const sRes = typeof window.__coopSchedulerAppUI?.reload === "function" ? window.__coopSchedulerAppUI.reload(pid) : null;
      if (sRes && typeof sRes.catch === "function") sRes.catch(() => {});
    } catch (error) {}
    try {
      const pRes = typeof window.__coopPluginsImportUI?.reload === "function" ? window.__coopPluginsImportUI.reload(pid) : null;
      if (pRes && typeof pRes.catch === "function") pRes.catch(() => {});
    } catch (error) {}
  }
  function bind() {
    const studio = byId("control-center-studio"), auto = byId("cc-auto-probe");
    window.__coopRevealSettingsTarget = revealSettingsTarget;
    window.__coopActivateSettingsGroup = activateSettingsGroup;
    const initialPane = studio?.querySelector ? studio.querySelector(".settings-pane.is-active") : null;
    syncPolicyToolbar((initialPane?.getAttribute ? initialPane.getAttribute("data-settings-group") : "") || "scheduler");
    const click = (id, fn) => { const node = byId(id); if (node) node.addEventListener("click", () => fn()); };
    const change = (id, fn) => { const node = byId(id); if (node) node.addEventListener("change", () => fn()); };
    click("btn-run-discovery-scan", onScan); click("btn-model-policy-preview", () => !byId("btn-model-policy-save")?.disabled && onPreview()); click("btn-model-policy-apply", onApply); click("btn-model-policy-save", onSaveClick); click("btn-cc-refresh-analytics", loadAnalytics);
    change("cc-analytics-days", loadAnalytics); change("cc-analytics-source-kind", loadAnalytics); change("cc-analytics-slice-id", loadAnalytics);
    if (typeof window.__coopActivateTab === "function" && !window.__coopActivateTab.__coopAnalyticsHooked) {
      const prev = window.__coopActivateTab;
      const wrapped = function (tabId) { const result = prev.apply(this, arguments); flushPendingAnalytics(); return result; };
      wrapped.__coopAnalyticsHooked = true;
      window.__coopActivateTab = wrapped;
    }
    document.addEventListener("click", (event) => {
      const target = event?.target?.closest ? event.target.closest('[data-tab="view-config"], [data-activate-tab="view-config"]') : null;
      if (target) flushPendingAnalytics();
    });
    window.addEventListener?.("load", () => {
      analyticsWindowLoaded = true;
      if (analyticsPendingLoad) { analyticsPendingLoad = false; loadAnalytics(); }
    });
    const onControlCenterAuthInvalidate = () => invalidateControlCenterAuthState();
    const onControlCenterPaired = () => {
      invalidateControlCenterAuthState();
      if (activeProject()) { loadSummary(true); loadAnalytics(); }
    };
    const onControlCenterDevicesChanged = () => {
      invalidateControlCenterAuthState();
      let credential = document.querySelector('meta[name="coop-session-token"]')?.content || "";
      try { credential ||= localStorage.getItem("synodx_device_token") || sessionStorage.getItem("synodx_device_token"); } catch {}
      if (credential && activeProject()) { loadSummary(true); loadAnalytics(); }
    };
    const onControlCenterSnapshot = (event) => {
      const data = event?.detail;
      if ((data?.viewer === true || data?.redacted === true || data?.config_view?.redacted === true)
          && (loaded || dirty || !policyLocked || summaryPending || hasPolicyInputs())) invalidateControlCenterAuthState();
    };
    const onControlCenterStorage = (event) => {
      if (event && event.key && /auth|token|session|role|pair|cookie/i.test(event.key)) invalidateControlCenterAuthState();
    };
    window.addEventListener?.("coop:logout", onControlCenterAuthInvalidate);
    window.addEventListener?.("coop:auth-changed", onControlCenterAuthInvalidate);
    window.addEventListener?.("coop:paired", onControlCenterPaired);
    window.addEventListener?.("coop:devices-changed", onControlCenterDevicesChanged);
    window.addEventListener?.("coop:snapshot-updated", onControlCenterSnapshot);
    window.addEventListener?.("storage", onControlCenterStorage);
    if (window.__coopCore && typeof window.__coopCore.registerCleanup === "function") {
      window.__coopCore.registerCleanup(function () {
        window.removeEventListener?.("coop:logout", onControlCenterAuthInvalidate);
        window.removeEventListener?.("coop:auth-changed", onControlCenterAuthInvalidate);
        window.removeEventListener?.("coop:paired", onControlCenterPaired);
        window.removeEventListener?.("coop:devices-changed", onControlCenterDevicesChanged);
        window.removeEventListener?.("coop:snapshot-updated", onControlCenterSnapshot);
        if (window.__coopInvalidateControlCenterAuth === invalidateControlCenterAuthState) delete window.__coopInvalidateControlCenterAuth;
        window.removeEventListener?.("storage", onControlCenterStorage);
      });
    }
    if (studio) studio.addEventListener("click", (event) => {
      const tabLink = event.target?.closest ? event.target.closest("[data-activate-tab]") : null;
      if (tabLink && tabLink.getAttribute && tabLink.getAttribute("data-activate-tab")) {
        event.preventDefault();
        const tabId = tabLink.getAttribute("data-activate-tab");
        if (typeof window.__coopActivateTab === "function") window.__coopActivateTab(tabId);
        return;
      }
      const navBtn = event.target?.closest ? event.target.closest(".settings-nav-btn") : null;
      if (navBtn && navBtn.getAttribute && navBtn.getAttribute("data-settings-target")) {
        activateSettingsGroup(navBtn.getAttribute("data-settings-target"));
        return;
      }
      const jumpBtn = event.target?.closest ? event.target.closest("[data-settings-jump-target]") : null;
      if (jumpBtn && jumpBtn.getAttribute && jumpBtn.getAttribute("data-settings-jump-target")) {
        revealSettingsTarget(jumpBtn.getAttribute("data-settings-jump-target"));
        return;
      }
      const analyticsTabBtn = event.target?.closest ? event.target.closest("[data-analytics-tab]") : null;
      if (analyticsTabBtn && analyticsTabBtn.hasAttribute?.("data-analytics-tab")) {
        activeAnalyticsTab = analyticsTabBtn.getAttribute("data-analytics-tab") || "pool";
        renderAnalytics(lastAnalyticsData, lastCostReport, lastAnalyticsFailed);
        return;
      }
      const tabBtn = event.target?.closest ? event.target.closest("[data-pool-tab]") : null;
      if (tabBtn && tabBtn.hasAttribute?.("data-pool-tab")) {
        activePoolTab = tabBtn.getAttribute("data-pool-tab") || "";
        (document.querySelectorAll("[data-pool-tab]") || []).forEach((btn) => {
          const on = btn.getAttribute("data-pool-tab") === activePoolTab;
          if (btn.classList && btn.classList.toggle) btn.classList.toggle("active", on);
          if (btn.setAttribute) btn.setAttribute("aria-selected", on ? "true" : "false");
        });
        (document.querySelectorAll(".pool-card") || []).forEach((card) => {
          const pool = card.getAttribute("data-pool") || "", hide = !!activePoolTab && activePoolTab !== "__all__" && activePoolTab !== pool;
          if (card.classList && card.classList.toggle) card.classList.toggle("is-tab-hidden", hide);
        });
        return;
      }
      const legacyBtn = event.target?.closest ? event.target.closest("[data-pool-disable-legacy]") : null;
      if (legacyBtn && legacyBtn.hasAttribute?.("data-pool-disable-legacy")) { disableLegacyModels(legacyBtn.getAttribute("data-pool")); return; }
      const clearBtn = event.target?.closest ? event.target.closest(".btn-clear-cooldown") : null;
      if (clearBtn && clearBtn.classList?.contains?.("btn-clear-cooldown")) { clearCooldown(clearBtn.getAttribute("data-pool"), clearBtn.getAttribute("data-model"), clearBtn.getAttribute("data-project-id"), clearBtn.getAttribute("data-analytics-seq")); return; }
      const button = event.target?.closest ? event.target.closest("[data-pool-add-btn]") : null, field = button?.parentNode?.querySelector ? button.parentNode.querySelector("[data-pool-add]") : null;
      if (button) addModel(button.getAttribute("data-pool"), field ? field.value : "");
    });
    if (studio) ["input", "change"].forEach((type) => studio.addEventListener(type, onMatrixInput));
    auto?.addEventListener("change", armAutoProbe);
    const switcher = byId("project-switcher"), onExternal = () => { if (!bind.selfApplying && !isApplying()) { clearPreviewOnly(); const note = applyNotices.get(activeProject()); if (!dirty && !(note && (note.failed || note.sha === digests.project))) showPolicy(""); loadSummary(true); } };
    if (switcher) switcher.addEventListener("change", () => { resetProjectScopedAnalyticsState(); loaded = false; dirty = false; resetDraftMaps(); baseSnap = null; hasProjectSha = false; clearPreviewOnly(); showPolicy(""); renderModels([], []); lastProvenance = {}; effectivePoolModelControls = {}; poolModelControlsProvenance = {}; fillPolicy({}); syncSaveBtn(); if (isApplying()) lockPolicy(true); else loadSummary(false); reloadSettingsSubmodules(activeProject()); });
    window.addEventListener?.("coop:config-applied", onExternal); window.addEventListener?.("coop:remote-config-updated", onExternal); loadSummary(); reloadSettingsSubmodules(activeProject());
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind); else bind();
})();
"""


def get_control_center_client_js() -> str:
    return _JS.strip("\n")
