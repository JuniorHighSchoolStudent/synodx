"""Layer 6 non-outer UI assets for the dashboard squad preset drawer."""
from __future__ import annotations

_TRIGGER_HTML = (
    '<button id="preset-drawer-trigger" class="preset-drawer-trigger" type="button" '
    'aria-haspopup="dialog" aria-expanded="false" aria-controls="preset-drawer-dialog">'
    '团队预设：<span id="preset-drawer-active-label">载入中…</span></button>'
)

_DRAWER_HTML = """\
<div id="preset-drawer-backdrop" class="preset-drawer-backdrop" hidden></div>
<aside id="preset-drawer-dialog" class="preset-drawer-panel" role="dialog" aria-modal="true" aria-labelledby="preset-drawer-title" hidden>
  <div class="preset-drawer-header">
    <div class="preset-drawer-heading">
      <h2 id="preset-drawer-title">团队预设</h2>
      <span id="preset-drawer-readonly-badge" class="badge preset-drawer-readonly" hidden>只读视图</span>
    </div>
    <button id="preset-drawer-close" class="preset-drawer-close" type="button" aria-label="关闭团队预设">关闭</button>
  </div>
  <p class="preset-drawer-subtitle">按协作护栏与审监强度快速切换项目级配置，不修改全局源池门禁或模型绑定。</p>
  <div id="preset-drawer-cards" class="preset-drawer-cards" role="radiogroup" aria-label="团队预设档位"></div>
  <section id="preset-drawer-preview" class="preset-drawer-preview" hidden>
    <div class="preset-drawer-preview-head">
      <h3>变更预览</h3>
      <span id="preset-drawer-feasibility" class="preset-drawer-badge" data-status="unknown">可行性未知</span>
    </div>
    <div id="preset-drawer-diffs" class="preset-drawer-diffs"></div>
    <label id="preset-drawer-confirm-gov-wrap" class="preset-drawer-check" hidden>
      <input id="preset-drawer-confirm-gov" type="checkbox">
      <span id="preset-drawer-confirm-gov-text">我确认执行此次治理模式或法定人数变更</span>
    </label>
    <label id="preset-drawer-confirm-quorum-wrap" class="preset-drawer-check" hidden>
      <input id="preset-drawer-confirm-quorum" type="checkbox">
      <span id="preset-drawer-confirm-quorum-text">已知当前审监可行性未就绪，仍保存预设（不豁免后续调度门禁）</span>
    </label>
  </section>
  <div id="preset-drawer-status" class="preset-drawer-status" role="status" aria-live="polite"></div>
  <div class="preset-drawer-footer">
    <button id="preset-drawer-cancel" type="button">取消</button>
    <button id="preset-drawer-apply" class="preset-drawer-apply" type="button" disabled>应用预设</button>
  </div>
</aside>
"""

_CSS = """\
.preset-drawer-trigger { cursor: pointer; }
.preset-drawer-backdrop { position: fixed; inset: 0; background: rgba(15, 23, 42, 0.45); z-index: 1090; }
.preset-drawer-panel {
  position: fixed; top: 0; right: 0; bottom: 0; width: min(460px, 100vw); max-width: 100vw;
  background: var(--bg, #ffffff); color: var(--text, #0f172a); z-index: 1100;
  border-left: 1px solid var(--border, rgba(148, 163, 184, 0.35));
  box-shadow: -8px 0 28px rgba(15, 23, 42, 0.18); padding: 16px;
  display: flex; flex-direction: column; gap: 12px; overflow-y: auto; box-sizing: border-box;
}
body.dark .preset-drawer-panel { background: var(--bg, #0f172a); color: var(--text, #e2e8f0); }
.preset-drawer-panel[hidden], .preset-drawer-backdrop[hidden] { display: none !important; }
.preset-drawer-header, .preset-drawer-heading, .preset-drawer-preview-head, .preset-drawer-footer {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}
.preset-drawer-header h2, .preset-drawer-preview-head h3 { margin: 0; font-size: 16px; }
.preset-drawer-subtitle { margin: 0; font-size: 13px; color: var(--muted, #64748b); }
.preset-drawer-cards { display: flex; flex-direction: column; gap: 8px; }
.preset-drawer-card {
  text-align: left; width: 100%; padding: 10px 12px; border-radius: 10px; cursor: pointer;
  background: var(--panel, rgba(148, 163, 184, 0.1)); color: inherit;
  border: 1px solid var(--border, rgba(148, 163, 184, 0.35));
}
.preset-drawer-card[data-selected="1"] { border-color: var(--accent, #0284c7); box-shadow: 0 0 0 1px var(--accent, #0284c7); }
.preset-drawer-card-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-weight: 600; }
.preset-drawer-card-desc { margin-top: 4px; font-size: 12px; color: var(--muted, #64748b); }
.preset-drawer-preview {
  border: 1px solid var(--border, rgba(148, 163, 184, 0.35)); border-radius: 10px;
  padding: 10px 12px; display: flex; flex-direction: column; gap: 8px;
}
.preset-drawer-badge { font-size: 12px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }
.preset-drawer-badge[data-status="feasible"] { background: rgba(16, 185, 129, 0.16); color: #047857; }
body.dark .preset-drawer-badge[data-status="feasible"] { color: #6ee7b7; }
.preset-drawer-badge[data-status="infeasible"] { background: rgba(239, 68, 68, 0.16); color: #b91c1c; }
body.dark .preset-drawer-badge[data-status="infeasible"] { color: #fca5a5; }
.preset-drawer-badge[data-status="unknown"] { background: var(--warning-bg, rgba(245, 158, 11, 0.16)); color: var(--warning-text, #92400e); }
.preset-drawer-diffs { display: flex; flex-direction: column; gap: 6px; font-size: 12px; overflow-wrap: anywhere; }
.preset-drawer-diff-row { padding: 6px 8px; border-radius: 6px; background: rgba(148, 163, 184, 0.12); }
.preset-drawer-check { display: flex; align-items: flex-start; gap: 8px; font-size: 13px; cursor: pointer; }
.preset-drawer-status { font-size: 13px; min-height: 18px; color: var(--muted, #64748b); overflow-wrap: anywhere; }
.preset-drawer-status[data-tone="err"] { color: #b91c1c; }
body.dark .preset-drawer-status[data-tone="err"] { color: #fca5a5; }
.preset-drawer-apply { background: var(--accent, #0284c7); color: #ffffff; border: 1px solid transparent; padding: 6px 14px; border-radius: 8px; cursor: pointer; }
.preset-drawer-apply:disabled { opacity: 0.5; cursor: not-allowed; }
@media (max-width: 768px) { .preset-drawer-panel { width: 100vw; padding: 14px; } }
"""

_JS = r"""
(function () {
  var previewSeq = 0;
  var state = {
    open: false,
    presets: [],
    activePreset: "custom",
    selectedPreset: "",
    readOnly: false,
    preview: null,
    busy: false
  };
  var LABELS = {
    observe_audit: "只读观察审计",
    balanced_delivery: "均衡协作交付",
    strict_governance: "严格治理护栏",
    custom: "自定义"
  };

  function byId(id) { return document.getElementById(id); }
  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[ch];
    });
  }
  function sessionToken() {
    var node = document.querySelector('meta[name="coop-session-token"]');
    return node && node.content ? node.content : "";
  }
  function deviceToken() {
    try {
      return localStorage.getItem("synodx_device_token") || sessionStorage.getItem("synodx_device_token") || "";
    } catch (error) {
      return "";
    }
  }
  function authHeaders(json) {
    var out = {Accept: "application/json"}, session = sessionToken(), device = session ? "" : deviceToken();
    if (json) out["Content-Type"] = "application/json";
    if (session) out["X-Synodx-Session-Token"] = session;
    else if (device) out.Authorization = "Bearer " + device;
    return out;
  }
  function currentProjectId() {
    var switcher = byId("project-switcher");
    return switcher && switcher.value ? switcher.value : "";
  }
  function withProject(path) {
    var project = currentProjectId();
    if (!project) return path;
    return path + (path.indexOf("?") < 0 ? "?" : "&") + "project=" + encodeURIComponent(project);
  }
  function setStatus(text, tone) {
    var node = byId("preset-drawer-status");
    if (!node) return;
    node.textContent = text || "";
    node.setAttribute("data-tone", tone || "info");
  }
  function updateTriggerLabel() {
    var labelNode = byId("preset-drawer-active-label");
    if (labelNode) labelNode.textContent = LABELS[state.activePreset] || state.activePreset || "自定义";
  }
  function updateApplyState() {
    var btn = byId("preset-drawer-apply");
    if (!btn) return;
    if (state.readOnly || state.busy || !state.preview || !state.selectedPreset || state.preview.preset_id !== state.selectedPreset) {
      btn.disabled = true;
      return;
    }
    var govNeeded = !!state.preview.requires_governance_confirmation;
    var govEl = byId("preset-drawer-confirm-gov");
    var qInfo = state.preview.quorum_feasibility || {};
    var qNeeded = qInfo.status !== "feasible";
    var qEl = byId("preset-drawer-confirm-quorum");
    btn.disabled = (govNeeded && !(govEl && govEl.checked)) || (qNeeded && !(qEl && qEl.checked));
  }
  function renderCards() {
    var box = byId("preset-drawer-cards");
    if (!box) return;
    box.innerHTML = state.presets.map(function (item) {
      var pid = item.preset_id || "";
      var isAct = pid === state.activePreset;
      var isSel = pid === state.selectedPreset;
      return '<button type="button" class="preset-drawer-card" data-preset-id="' + esc(pid) +
        '" data-selected="' + (isSel ? "1" : "0") + '" role="radio" aria-checked="' + (isSel ? "true" : "false") + '">' +
        '<div class="preset-drawer-card-top"><span>' + esc(item.label || pid) + '</span>' +
        (isAct ? '<span class="badge">当前</span>' : "") + '</div>' +
        '<div class="preset-drawer-card-desc">' + esc(item.summary || "") + '</div></button>';
    }).join("");
    Array.prototype.forEach.call(box.querySelectorAll(".preset-drawer-card"), function (card) {
      card.addEventListener("click", function () { selectPreset(card.getAttribute("data-preset-id") || ""); });
    });
  }
  function formatVal(val) {
    if (val === undefined) return "未设置";
    try { return JSON.stringify(val); } catch (err) { return String(val); }
  }
  function renderPreview(data) {
    var sec = byId("preset-drawer-preview");
    var badge = byId("preset-drawer-feasibility");
    var diffsEl = byId("preset-drawer-diffs");
    var govWrap = byId("preset-drawer-confirm-gov-wrap");
    var govEl = byId("preset-drawer-confirm-gov");
    var qWrap = byId("preset-drawer-confirm-quorum-wrap");
    var qEl = byId("preset-drawer-confirm-quorum");
    if (!sec) return;
    if (!data) { sec.hidden = true; updateApplyState(); return; }
    sec.hidden = false;
    var q = data.quorum_feasibility || {status: "unknown", feasible: false, reason: "quorum_feasibility_unavailable"};
    var st = q.status === "feasible" ? "feasible" : (q.status === "infeasible" ? "infeasible" : "unknown");
    if (badge) {
      badge.setAttribute("data-status", st);
      badge.textContent = st === "feasible" ? "审监可行" : (st === "infeasible" ? "审监不可行：" + (q.reason || "") : "可行性未知：" + (q.reason || ""));
    }
    var diffs = Array.isArray(data.field_diffs) ? data.field_diffs : [];
    if (diffsEl) {
      diffsEl.innerHTML = diffs.length ? diffs.map(function (row) {
        return '<div class="preset-drawer-diff-row"><strong>' + esc(row.field) + '</strong>: ' +
          esc(formatVal(row.before)) + ' → ' + esc(formatVal(row.after)) + '</div>';
      }).join("") : '<p class="muted">当前配置已与该预设一致，无字段变更。</p>';
    }
    if (govWrap && govEl) { govEl.checked = false; govWrap.hidden = !data.requires_governance_confirmation; }
    if (qWrap && qEl) { qEl.checked = false; qWrap.hidden = st === "feasible"; }
    updateApplyState();
  }
  async function loadPresets() {
    try {
      var resp = await fetch(withProject("/api/v1/presets"), {cache: "no-store", credentials: "same-origin", headers: authHeaders(false)});
      if (!resp.ok) throw new Error("presets_load_failed");
      var data = await resp.json();
      state.presets = Array.isArray(data.presets) ? data.presets : [];
      state.activePreset = data.active_preset || "custom";
      state.readOnly = !!data.read_only;
      var roBadge = byId("preset-drawer-readonly-badge");
      if (roBadge) roBadge.hidden = !state.readOnly;
      updateTriggerLabel();
      renderCards();
      updateApplyState();
    } catch (error) {
      setStatus("团队预设读取失败：" + String((error && error.message) || error), "err");
    }
  }
  async function selectPreset(presetId) {
    var seq = ++previewSeq;
    var reqProject = currentProjectId();
    state.selectedPreset = presetId;
    state.preview = null;
    renderCards();
    if (state.readOnly) {
      renderPreview(null);
      setStatus("当前为只读角色，无法预览或修改预设。", "info");
      return;
    }
    state.busy = true;
    setStatus("正在计算变更预览…", "info");
    updateApplyState();
    try {
      var body = {preset_id: presetId};
      if (reqProject) body.project_id = reqProject;
      var resp = await fetch(withProject("/api/v1/presets/preview"), {
        method: "POST", credentials: "same-origin", headers: authHeaders(true),
        body: JSON.stringify(body), cache: "no-store"
      });
      var data = await resp.json().catch(function () { return {}; });
      if (seq !== previewSeq || state.selectedPreset !== presetId || currentProjectId() !== reqProject) {
        return;
      }
      if (!resp.ok) throw new Error(data.error || String(resp.status));
      state.preview = data;
      renderPreview(data);
      setStatus("", "info");
    } catch (error) {
      if (seq !== previewSeq || state.selectedPreset !== presetId || currentProjectId() !== reqProject) {
        return;
      }
      renderPreview(null);
      setStatus("预览失败：" + String((error && error.message) || error), "err");
    } finally {
      if (seq === previewSeq) {
        state.busy = false;
        updateApplyState();
      }
    }
  }
  async function applyPreset() {
    if (!(state.preview && state.preview.preset_id === state.selectedPreset) || !state.selectedPreset || state.readOnly || state.busy) return;
    ++previewSeq;
    state.busy = true;
    setStatus("正在应用预设…", "info");
    updateApplyState();
    try {
      var govEl = byId("preset-drawer-confirm-gov");
      var qEl = byId("preset-drawer-confirm-quorum");
      var body = {
        preset_id: state.selectedPreset,
        expected_sha256: state.preview.expected_sha256,
        expected_effective_digest: state.preview.expected_effective_digest,
        confirm_governance_change: !!(govEl && govEl.checked),
        acknowledge_infeasible_quorum: !!(qEl && qEl.checked)
      };
      var pid = currentProjectId();
      if (pid) body.project_id = pid;
      var resp = await fetch(withProject("/api/v1/presets/apply"), {
        method: "POST", credentials: "same-origin", headers: authHeaders(true),
        body: JSON.stringify(body), cache: "no-store"
      });
      var data = await resp.json().catch(function () { return {}; });
      if (!resp.ok) throw new Error(data.error || String(resp.status));
      state.activePreset = data.active_preset || state.selectedPreset;
      state.preview = null;
      updateTriggerLabel();
      renderPreview(null);
      await loadPresets();
      setStatus("预设已应用。", "info");
      if (window.dispatchEvent) window.dispatchEvent(new CustomEvent("coop:config-applied"));
    } catch (error) {
      setStatus("应用失败：" + String((error && error.message) || error), "err");
    } finally {
      state.busy = false;
      updateApplyState();
    }
  }
  function setOpen(nextOpen) {
    state.open = !!nextOpen;
    ++previewSeq;
    state.busy = false;
    state.preview = null;
    state.selectedPreset = "";
    var dialog = byId("preset-drawer-dialog");
    var backdrop = byId("preset-drawer-backdrop");
    var trigger = byId("preset-drawer-trigger");
    if (dialog) dialog.hidden = !state.open;
    if (backdrop) backdrop.hidden = !state.open;
    if (trigger) trigger.setAttribute("aria-expanded", state.open ? "true" : "false");
    renderPreview(null);
    if (state.open) {
      setStatus("", "info");
      loadPresets();
    }
  }
  function boot() {
    var trigger = byId("preset-drawer-trigger");
    if (!trigger || trigger.dataset.presetBound === "1") return;
    trigger.dataset.presetBound = "1";
    trigger.addEventListener("click", function () { setOpen(!state.open); });
    var closeBtn = byId("preset-drawer-close");
    var cancelBtn = byId("preset-drawer-cancel");
    var backdrop = byId("preset-drawer-backdrop");
    var applyBtn = byId("preset-drawer-apply");
    var govEl = byId("preset-drawer-confirm-gov");
    var qEl = byId("preset-drawer-confirm-quorum");
    if (closeBtn) closeBtn.addEventListener("click", function () { setOpen(false); });
    if (cancelBtn) cancelBtn.addEventListener("click", function () { setOpen(false); });
    if (backdrop) backdrop.addEventListener("click", function () { setOpen(false); });
    if (applyBtn) applyBtn.addEventListener("click", applyPreset);
    if (govEl) govEl.addEventListener("change", updateApplyState);
    if (qEl) qEl.addEventListener("change", updateApplyState);
    document.addEventListener("keydown", function (ev) {
      if (state.open && ev && (ev.key === "Escape" || ev.key === "Esc")) setOpen(false);
    });
    if (window.addEventListener) {
      window.addEventListener("coop:project-changed", function () {
        ++previewSeq;
        state.busy = false;
        state.preview = null;
        state.selectedPreset = "";
        renderPreview(null);
        loadPresets();
      });
      window.addEventListener("coop:config-applied", function () { loadPresets(); });
    }
    loadPresets();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
"""


def render_preset_trigger_html() -> str:
    """Return the workbench trigger button for the squad preset drawer."""
    return _TRIGGER_HTML


def render_preset_drawer_html() -> str:
    """Return the squad preset drawer markup for #view-simple."""
    return _DRAWER_HTML.strip("\n")


def get_preset_ui_css() -> str:
    """Return the isolated CSS rules for the squad preset drawer."""
    return _CSS.strip("\n")


def get_preset_ui_client_js() -> str:
    """Return the self-contained client script for the squad preset drawer."""
    return _JS.strip("\n")
