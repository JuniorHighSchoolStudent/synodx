"""移动端本地优先语音面板、扫码工作区样式、安卓相机自动配对与一键退出。"""

_VOICE_CSS = """\
.voice-box { display: grid; gap: 10px; }
.voice-textarea { min-height: 88px; width: 100%; box-sizing: border-box; padding: 8px 10px; border-radius: 14px; border: 1px solid var(--line, #cbd5e1); font: inherit; line-height: 1.45; resize: vertical; }
.voice-preview { margin: 0; padding: 8px; border-radius: 10px; background: var(--panel-2, #f8fafd); }
.voice-preview pre { margin: 4px 0 8px; white-space: pre-wrap; word-break: break-word; }
.btn-danger-outline { min-height: 44px; padding: 8px 14px; background: transparent; color: #991b1b; border: 1px solid #dc2626; border-radius: 10px; font-weight: 600; cursor: pointer; }
.voice-box button, .voice-box select, .btn-danger-outline { min-height: 44px; }
.mobile-grid button { border-radius: 10px; padding: 8px 14px; font-weight: 600; cursor: pointer; border: 1px solid var(--line, #cbd5e1); background: var(--panel, #fff); color: var(--ink, #0f172a); transition: background 0.15s, border-color 0.15s; justify-self: start; }
.mobile-grid button:hover { border-color: #94a3b8; background: var(--panel-2, #f8fafc); }
.mobile-grid .btn-primary { background: #2563eb; color: #fff; border-color: #2563eb; } .mobile-grid .btn-primary:hover { background: #1d4ed8; border-color: #1d4ed8; color: #fff; }
.mobile-grid .btn-danger-outline, .mobile-grid .btn-danger-outline:hover { background: #fef2f2; color: #991b1b; border-color: #dc2626; }
.mobile-grid input, .mobile-grid select, .mobile-grid textarea { border: 1px solid var(--line, #cbd5e1); border-radius: 10px; padding: 8px 10px; background: var(--panel, #fff); color: var(--ink, #0f172a); font: inherit; }
.mobile-grid input:focus, .mobile-grid select:focus, .mobile-grid textarea:focus { outline: 2px solid #93c5fd; border-color: #2563eb; }
#mobile-action-status:empty, #voice-blurt-preview:empty, #pair-qr-host:empty, #paired-devices-list:empty { display: none; }
.mobile-grid p { margin: 0; } .mobile-grid h2 { margin: 0 0 6px; font-size: 1.05rem; font-weight: 700; } .mobile-grid h3 { margin: 0 0 4px; font-size: 0.95rem; }
.mobile-hero { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; padding: 12px 14px; border: 1px solid var(--line, #d6e0ee); border-radius: 16px; background: var(--panel, #fff); }
.hero-status, .hero-actions, .pair-row, .voice-toolbar, .voice-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.mobile-workspace, .mobile-col-main, .mobile-col-side { display: grid; gap: 12px; align-content: start; min-width: 0; }
.card-sub, .pair-guide { margin: 0 0 8px; color: var(--muted, #52627a); line-height: 1.45; }
.empty-state { margin: 0; padding: 14px 10px; text-align: center; color: var(--muted, #52627a); background: var(--panel-2, #f8fafc); border-radius: 12px; }
#mobile-inbox-list { display: grid; gap: 8px; } #mobile-inbox-list .inbox-card { display: grid; gap: 8px; margin: 0; background: var(--panel-2, #f8fafc); } #mobile-inbox-list .inbox-card select, #mobile-inbox-list .inbox-card input[type="text"] { width: 100%; }
#pair-qr-host { display: grid; place-items: center; margin: 10px auto; padding: 12px; width: min(100%, 260px); border-radius: 16px; background: #fff; box-shadow: 0 0 0 1px var(--line, #e2e8f0); }
#paired-devices-list { list-style: none; margin: 8px 0 0; padding: 0; display: grid; gap: 6px; } #paired-devices-list li { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 6px 12px; border-radius: 999px; background: var(--panel-2, #f8fafc); border: 1px solid var(--line, #e2e8f0); }
.mobile-fold { border: 1px solid var(--line, #d6e0ee); border-radius: 14px; background: var(--panel, #fff); padding: 2px 12px 10px; } .mobile-fold > summary { cursor: pointer; font-weight: 700; padding: 10px 0; }
.qr-box .mobile-fold { border: 0; background: transparent; padding: 0; margin-top: 4px; } .qr-box .mobile-fold input { width: 100%; }
.stage-mobile-list { grid-template-columns: 1fr 1fr; gap: 8px; } .stage-chip { display: grid; gap: 2px; padding: 8px 10px; border-radius: 12px; background: var(--panel-2, #f8fafc); border: 1px solid var(--line, #e2e8f0); }
.stage-kicker, .stage-chip span { color: var(--muted, #52627a); font-size: 12px; } .stage-kicker { grid-column: 1 / -1; margin: 2px 0 0; }
.submit-feedback { margin: 0; font-weight: 700; line-height: 1.45; color: var(--accent); }
.submit-feedback.ok, .submit-feedback.err { border: 1px solid; border-radius: 10px; padding: 8px 10px; }
.submit-feedback.ok { color: var(--success-text); background: var(--success-bg); border-color: var(--success-border); }
.submit-feedback.err { color: var(--danger-text); background: var(--danger-bg); border-color: var(--danger-border); }
.turn-failover { margin: 0; padding: 6px 8px; border-radius: 8px; background: var(--warning-bg); color: var(--warning-text); font-size: 12px; border-left: 3px solid var(--warning-border); }
.turn-card { display: grid; gap: 6px; } .turn-meta { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; color: var(--muted, #52627a); font-size: 12px; } .turn-pill { display: inline-block; border-radius: 999px; padding: 2px 8px; font-weight: 700; } .turn-pill.queued { background: #e0e7ff; color: #3730a3; } .turn-pill.running { background: #fef3c7; color: #92400e; } .turn-pill.completed { background: #dcfce7; color: #166534; } .turn-pill.failed { background: #fee2e2; color: #991b1b; } .turn-pill.cancelled { background: #e2e8f0; color: #334155; } .turn-reply { white-space: pre-wrap; word-break: break-word; background: var(--panel-2, #f8fafc); border-radius: 10px; padding: 8px 10px; margin: 4px 0 0; font: inherit; } .btn-cancel-turn { min-height: 36px; padding: 4px 10px; }
@media (min-width: 960px) { .mobile-workspace { grid-template-columns: minmax(0, 1.15fr) minmax(260px, .85fr); align-items: start; } }
#mobile-routing-controls .mob-compact-bar:not(:has(details[open])) { flex-wrap: nowrap; }
.voice-box .mob-advanced-drawer { padding: 0 6px; } .voice-box .mob-advanced-drawer[open] { flex: 1 0 100%; min-width: 0; } .voice-box .mob-advanced-drawer summary { line-height: 44px; font-size: .875rem; }
.submit-feedback:empty { display: none; } #btn-voice-submit-help { flex: 1; }
@media (max-width: 768px) {
  .stale-banner { position: sticky; top: 0; z-index: 2; }
  .swimlane-layout, .studio-grid, .mobile-grid { overflow-wrap: anywhere; }
  .mobile-grid button, .mobile-grid input, .mobile-grid select { min-height: 44px; }
}
@media (max-width: 820px) {
  .card-sub, .pair-guide { display: none; } #btn-voice-submit-help { font-size: 1.05rem; }
  .mobile-col-main:not(.has-pending) #mobile-voice-box { order: -1; }
}
""".strip("\n")

_VOICE_HTML = """\
<section id="mobile-voice-box" class="inbox-card voice-box" aria-label="Local-first Voice Blurt Input">
  <div class="mob-compact-bar">
    <label>模式 <select id="voice-turn-mode"><option value="ask">💬 问答 (ask)</option><option value="work">🛠️ 执行 (work)</option></select></label>
    <details id="mob-voice-advanced" class="mob-advanced-drawer"><summary>⚙️ 语音与草稿</summary>
      <div class="voice-toolbar"><label>语言 <select id="voice-locale"><option value="zh-CN">中文 (zh-CN)</option><option value="en-US">English (en-US)</option></select></label>
        <button id="btn-voice-record" type="button">Record for Local STT</button>
        <button id="btn-voice-save" type="button" title="Clean &amp; Save Blurt">整理并保存</button><button id="btn-voice-fill-note" type="button">填入备注</button></div>
      <p id="voice-tier-hint" class="muted">Voice Blurt Input (Local-First). Tier 1 Android keyboard voice dictation works on any HTTP/HTTPS network. Tap here to dictate with Android keyboard mic. Tier 2 Web Speech works on HTTPS/localhost. Tier 3 local STT runs on your computer only with zero cloud upload.</p>
    </details>
  </div>
  <div id="mobile-routing-controls"></div>
  <textarea id="voice-blurt-input" class="voice-textarea" rows="4" placeholder="输入要执行的任务，或点下方语音按钮直接口述..."></textarea>
  <div class="voice-actions"><button id="btn-voice-speech" type="button">🎤 语音</button><button id="btn-voice-submit-help" class="btn-primary" type="button">🚀 提交任务</button></div>
  <p id="voice-submit-feedback" class="submit-feedback" role="status"></p>
  <div id="voice-blurt-preview" class="voice-preview"></div>
</section>
""".strip("\n")

_VOICE_JS = r"""
(function () {
  "use strict";
  const params = new URLSearchParams(window.location.search), pairCid = (params.get("pair_cid") || "").trim(), pairCode = (params.get("pair_code") || "").trim();
  if (pairCid && pairCode) window.history.replaceState(null, "", window.location.pathname + "#view-mobile");
  let cleanedText = "", cleanedVer = -1, cleanedFor = "", activeProj = "", saveCtrl = null, saveSeq = 0, opSeq = 0, voiceErrShown = false, voiceSource = "keyboard_dictation", booted = false, activeRec = null, activeMedia = null, activeStream = null, mediaOp = 0, mediaBusy = false, voiceEpoch = 0, inputVer = 0, selfInput = false;
  const byId = (id) => document.getElementById(id), stopTracks = (s) => { try { s?.getTracks?.().forEach((t) => { try { t.stop(); } catch {} }); } catch {} };
  function abortSave() { saveSeq++; const had = !!saveCtrl; try { saveCtrl?.abort?.(); } catch {} saveCtrl = null; if (had && byId("btn-voice-save")) byId("btn-voice-save").dataset.busy = ""; }
  function clearVoiceErr() { abortSave(); feedback("", ""); if (voiceErrShown) { voiceErrShown = false; status(""); } }
  function bumpDraft() { inputVer++; cleanedText = ""; cleanedVer = -1; cleanedFor = ""; clearVoiceErr(); const p = byId("voice-blurt-preview"); if (p) p.innerHTML = ""; }
  function esc(value) { return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[ch])); }
  function sessionToken() { return document.querySelector('meta[name="coop-session-token"]')?.content || ""; }
  function readToken(read) { try { return read().getItem("synodx_device_token") || ""; } catch (error) { return ""; } }
  function deviceToken() { return readToken(() => localStorage) || readToken(() => sessionStorage); }
  function writeToken(value) {
    try { if (value) sessionStorage.setItem("synodx_device_token", value); else sessionStorage.removeItem("synodx_device_token"); } catch {}
    try { if (value) localStorage.setItem("synodx_device_token", value); else localStorage.removeItem("synodx_device_token"); } catch {}
  }
  function markPaired() { if (document.body) document.body.dataset.pairedMobile = "1"; window.dispatchEvent(new CustomEvent("coop:paired")); }
  function authHeaders(json) {
    const headers = {Accept: "application/json"}, session = sessionToken(), device = deviceToken();
    if (json) headers["Content-Type"] = "application/json"; if (session) headers["X-Synodx-Session-Token"] = session; if (device) headers.Authorization = "Bearer " + device;
    return headers;
  }
  function tierHint(text) { const node = byId("voice-tier-hint"); if (node) node.textContent = text; }
  function status(text) { const node = byId("mobile-action-status"); if (node) node.textContent = text || ""; }
  function localeValue() { const node = byId("voice-locale"); return node && node.value ? node.value : "zh-CN"; }
  function modeValue() { const node = document.querySelector("#voice-turn-mode"); return node && node.value ? node.value : "ask"; }
  function blurtText() { const node = byId("voice-blurt-input"); return node ? node.value : ""; }
  async function send(url, body, signal) {
    const response = await fetch(url, {method: body ? "POST" : "GET", credentials: "same-origin", headers: authHeaders(!!body), body: JSON.stringify(body), signal}), payload = await response.json();
    if (!response.ok || !payload || typeof payload !== "object" || payload.ok === false || payload.error != null) throw Object.assign(new Error(payload?.error || ("http_" + response.status)), {code: payload?.error});
    return payload;
  }
  function showMobile() { if (window.__coopActivateTab) window.__coopActivateTab("view-mobile"); else byId("view-mobile")?.classList.remove("hidden"); }
  function currentProject() { return activeProj || byId("mob-route-project")?.value?.trim() || byId("project-switcher")?.value?.trim() || ""; }
  function renderPreview(raw, cleaned) { const host = byId("voice-blurt-preview"); if (host) host.innerHTML = "<p><strong>Raw</strong></p><pre>" + esc(raw) + "</pre><p><strong>Cleaned</strong></p><pre>" + esc(cleaned) + "</pre>"; }
  function refreshDevices() { window.dispatchEvent(new CustomEvent("coop:devices-changed")); }
  function feedback(text, kind) {
    const node = byId("voice-submit-feedback"); if (!node) return;
    node.textContent = text || ""; node.classList.toggle("ok", kind === "ok"); node.classList.toggle("err", kind === "err");
  }
  function saveBlurt(submitHelp) {
    const input = byId("voice-blurt-input"), button = byId("btn-voice-submit-help"), submitting = submitHelp === true, routeHook = window.__coopMobileRoutingHook;
    const hasText = !!(input && !input.readOnly && String(input.value || "").trim());
    if (submitting && routeHook && typeof routeHook.submit === "function") {
      if (!hasText) { feedback("", ""); routeHook.submit({prompt: "", mode: modeValue()}); return Promise.resolve(); }
      if (voiceErrShown) { voiceErrShown = false; status(""); }
      const busy = !!(button && button.textContent === "提交中…"), ok = routeHook.submit({prompt: blurtText(), mode: modeValue()});
      feedback(ok || busy ? "" : "⚠️ 当前项目不可提交，请先确认调度路由已就绪", ok || busy ? "" : "err");
      return Promise.resolve();
    }
    if (!hasText) { feedback("⚠️ 请先输入任务内容或语音口述", "err"); if (input && input.focus) input.focus(); return Promise.resolve(); }
    const project = currentProject(), ep = voiceEpoch, ver = inputVer, sentText = blurtText(), restore = () => { if (button) button.textContent = "🚀 提交任务"; };
    const Ctrl = typeof AbortController === "function" ? AbortController : window.AbortController, ctrl = Ctrl ? new Ctrl() : null, st = window.setTimeout || setTimeout, ct = window.clearTimeout || clearTimeout; let timer = 0;
    if (!submitting) { abortSave(); saveCtrl = ctrl; } else if (button) button.textContent = "提交中…";
    const mySave = saveSeq;
    const req = send("/api/v1/voice/intake", Object.assign({project_id: project || undefined, raw_transcript: sentText, source: voiceSource, locale: localeValue(), submit_as_help_request: submitting}, submitting ? {mode: modeValue(), dispatch_turn: true} : {}), ctrl?.signal);
    return (st ? new Promise((res, rej) => { timer = st(() => { ctrl?.abort?.(); rej(new Error("request_timeout")); }, 8000); timer?.unref?.(); req.then(res, rej); }) : req).finally(() => { ct?.(timer); if (saveCtrl === ctrl) saveCtrl = null; }).then((body) => {
      if (ep !== voiceEpoch || project !== currentProject() || (!submitting && (mySave !== saveSeq || ctrl?.signal?.aborted))) return;
      const sameDraft = ver === inputVer && input && input.value === sentText;
      if (!submitting) { if (!sameDraft) return; cleanedText = body?.cleaned_text ? String(body.cleaned_text) : sentText; cleanedVer = ver; cleanedFor = sentText; renderPreview(body.raw_transcript, body.cleaned_text); feedback("", ""); return body; }
      if (sameDraft) { bumpDraft(); renderPreview(body.raw_transcript, body.cleaned_text); input.value = ""; }
      restore(); const turnId = String((body.turn && body.turn.turn_id) || ""), helpId = String((body.help_request && body.help_request.help_id) || body.help_id || "");
      feedback(turnId ? ("⏳ 任务已派发（" + turnId + "），本地 Agent 正在执行，结果将自动显示在下方") : ("✅ 任务已提交（" + helpId + "），已同步到下方反馈列表"), "ok"); window.dispatchEvent(new CustomEvent("coop:turns-updated")); byId("btn-refresh-inbox")?.click();
      return body;
    }).catch((error) => { if (ep !== voiceEpoch || project !== currentProject() || ver !== inputVer || !input || input.value !== sentText || (!submitting && (mySave !== saveSeq || ctrl?.signal?.aborted))) return; if (submitting) restore(); feedback("❌ 提交失败：" + ((error && error.message) || "请求失败"), "err"); throw error; });
  }
  function fillNote() {
    const note = Array.from(document.querySelectorAll("#mobile-inbox-list .help-note")).find(n => n.closest("[data-project]")?.dataset.project === currentProject()), cur = blurtText();
    if (note && !byId("voice-blurt-input")?.readOnly) { note.value = (cleanedText && cleanedVer === inputVer && cleanedFor === cur) ? cleanedText : cur; note.dispatchEvent?.(new Event("input", {bubbles: true})); }
    else status("请先打开当前项目的求助卡片。");
  }
  function bindActions() {
    const bind = (id, run) => {
      const button = byId(id); if (!button) return; button.dataset.voiceBound = "1";
      button.addEventListener("click", () => {
        if (button.dataset.busy) return; const op = String(++opSeq), ep = voiceEpoch, ver = inputVer; button.dataset.busy = op;
        Promise.resolve(run()).catch((error) => { if (button.dataset.busy === op && ep === voiceEpoch && (id === "btn-mobile-logout" || ver === inputVer)) { voiceErrShown = true; status(error && error.message ? error.message : "voice_failed"); } }).finally(() => { if (button.dataset.busy === op) button.dataset.busy = ""; });
      });
    };
    bind("btn-mobile-logout", logout);
    bind("btn-voice-save", () => saveBlurt(false));
    bind("btn-voice-fill-note", fillNote);
    if (!window.__coopMobileRoutingHook) bind("btn-voice-submit-help", () => saveBlurt(true));
  }
  function bindSpeech(Recognition) {
    const button = byId("btn-voice-speech"), input = byId("voice-blurt-input");
    if (!button || !input || !Recognition) return;
    button.addEventListener("click", () => {
      if (activeRec) { const old = activeRec; activeRec = null; button.textContent = "🎤 语音"; try { old.stop(); } catch {} return; }
      const session = activeRec = new Recognition(); session.lang = localeValue(); session.interimResults = true; session.continuous = true;
      const base = input.value, project = currentProject(), ep = voiceEpoch, ver = inputVer; let expectedVal = base;
      session.onresult = (event) => {
        if (session !== activeRec || ep !== voiceEpoch || ver !== inputVer || input.value !== expectedVal || project !== currentProject() || input.readOnly) return;
        let spoken = "";
        for (let index = 0; index < event.results.length; index += 1) spoken += event.results[index][0].transcript;
        input.value = expectedVal = base + (base && spoken && !/\s$/.test(base) ? " " : "") + spoken; voiceSource = "browser_web_speech";
        selfInput = true; try { input.dispatchEvent(new Event("input")); } finally { selfInput = false; }
      };
      session.onerror = (event) => { if (session === activeRec && ep === voiceEpoch && project === currentProject()) status("Web Speech: " + (event && event.error ? event.error : "failed")); };
      session.onend = () => { if (session === activeRec) { activeRec = null; button.textContent = "🎤 语音"; } };
      button.textContent = "Stop Web Speech";
      try { session.start(); } catch (error) { if (activeRec === session) activeRec = null; button.textContent = "🎤 语音"; status(error && error.message ? error.message : "speech_failed"); }
    });
  }
  function uploadClip(blob, project, ep, ver, startVal, myOp) {
    const reader = new FileReader();
    reader.onerror = () => { if (myOp === mediaOp && ep === voiceEpoch && project === currentProject()) status("Could not read the recording."); };
    reader.onload = () => {
      if (myOp !== mediaOp || ep !== voiceEpoch) return;
      const text = String(reader.result || ""), comma = text.indexOf(",");
      send("/api/v1/voice/transcribe", {audio_b64: comma >= 0 ? text.slice(comma + 1) : text, filename: "clip.webm", locale: localeValue()}).then((body) => {
        const input = byId("voice-blurt-input");
        if (myOp !== mediaOp || ep !== voiceEpoch || ver !== inputVer || !input || input.value !== startVal || project !== currentProject() || input.readOnly) return;
        input.value = body.raw_transcript || ""; voiceSource = "local_stt";
        selfInput = true; try { input.dispatchEvent(new Event("input")); } finally { selfInput = false; }
        status("Local STT transcript is ready. Audio stayed on this computer with zero cloud upload.");
      }).catch((error) => { if (myOp !== mediaOp || ep !== voiceEpoch || project !== currentProject()) return; const code = String(error && (error.code || error.message) || ""); status(code.indexOf("capability_missing") >= 0 ? "capability_missing: this computer has no local Whisper installed. Audio was not uploaded." : (code || "transcribe_failed")); });
    };
    reader.readAsDataURL(blob);
  }
  function bindRecord() {
    const button = byId("btn-voice-record");
    if (!button || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") { if (button) button.disabled = true; return; }
    button.addEventListener("click", () => {
      if (activeMedia && activeMedia.state === "recording") { if (!activeMedia._stopping) { activeMedia._stopping = true; activeMedia.stop(); } return; }
      if (mediaBusy || activeMedia) return;
      const myOp = ++mediaOp, project = currentProject(), ep = voiceEpoch, ver = inputVer, startVal = blurtText();
      mediaBusy = true; button.dataset.mediaOp = String(myOp);
      navigator.mediaDevices.getUserMedia({audio: true}).then((stream) => {
        if (!mediaBusy || myOp !== mediaOp || ep !== voiceEpoch || project !== currentProject() || activeMedia) { stopTracks(stream); return; }
        let recorder = null;
        try {
          const chunks = []; recorder = activeMedia = new MediaRecorder(stream); activeStream = stream;
          recorder.ondataavailable = (ev) => { if (recorder === activeMedia && myOp === mediaOp && ep === voiceEpoch && ev.data && ev.data.size) chunks.push(ev.data); };
          recorder.onstop = () => {
            stopTracks(stream); if (activeStream === stream) activeStream = null;
            if (activeMedia !== recorder) return;
            activeMedia = null; mediaBusy = false; button.dataset.mediaOp = ""; button.textContent = "Record for Local STT";
            if (myOp === mediaOp && ep === voiceEpoch && project === currentProject()) uploadClip(new Blob(chunks, {type: recorder.mimeType || "audio/webm"}), project, ep, ver, startVal, myOp);
          };
          recorder.start(); mediaBusy = false; button.textContent = "Stop Local STT";
        } catch (err) {
          if (activeMedia === recorder) activeMedia = null; if (activeStream === stream) activeStream = null;
          if (myOp === mediaOp) { mediaBusy = false; button.dataset.mediaOp = ""; button.textContent = "Record for Local STT"; }
          stopTracks(stream); try { if (recorder?.state === "recording") recorder.stop(); } catch {}
          if (ep === voiceEpoch && project === currentProject()) status(err && err.message ? err.message : "record_start_failed");
        }
      }).catch((error) => { if (myOp === mediaOp) { mediaBusy = false; button.dataset.mediaOp = ""; if (ep === voiceEpoch && project === currentProject()) status(error && error.message ? error.message : "microphone_denied"); } });
    });
  }
  function bootVoice() {
    const speech = byId("btn-voice-speech"), record = byId("btn-voice-record");
    const secure = window.isSecureContext === true;
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    bindActions(); byId("voice-blurt-input")?.addEventListener("input", () => { if (!selfInput) bumpDraft(); }); window.addEventListener("coop:draft-mutated", bumpDraft); window.addEventListener("coop:voice-clear", clearVoiceErr);
    if (!secure) {
      if (speech) speech.disabled = true; if (record) record.disabled = true;
      tierHint("Tier 1: tap the text box and use your phone keyboard microphone. Android keyboard voice dictation works on any HTTP or HTTPS network. Tier 2 Web Speech works on HTTPS/localhost. Tier 3 local STT runs on your computer only with zero cloud upload.");
      return;
    }
    tierHint(Recognition ? "Tier 1 keyboard dictation still works. Tier 2 Web Speech is ready on this HTTPS or localhost page. Tier 3 local STT runs on your computer only with zero cloud upload." : "Tier 2 Web Speech is unavailable because this browser has no SpeechRecognition. Use the text box or Record for Local STT. Tier 3 stays on your computer with zero cloud upload.");
    if (!Recognition && speech) speech.disabled = true;
    bindSpeech(Recognition); bindRecord();
  }
  async function logout() {
    await send("/api/v1/devices/logout", {revoke_current: true}); writeToken("");
    if (document.body) delete document.body.dataset.pairedMobile; status("Logged out. This device session is disconnected."); refreshDevices();
  }
  function finishPair(message) { if (document.body) delete document.body.dataset.pairingMobile; markPaired(); status(message); return refreshDevices(); }
  function recoverPair(error) {
    if (document.body) delete document.body.dataset.pairingMobile;
    const code = String((error && (error.code || error.message)) || "");
    if (code.indexOf("pairing_challenge_consumed") < 0) { status("Pairing failed: " + (error && error.message ? error.message : "unknown")); return; }
    fetch("/api/v1/inbox" + (currentProject() ? "?project=" + encodeURIComponent(currentProject()) : ""), {credentials: "same-origin", headers: authHeaders(false)}).then((response) => {
      if (!response.ok) { status("Pairing failed: pairing_challenge_consumed"); return; }
      markPaired(); status("已连接（持久登录有效）");
    }).catch(() => status("Pairing failed: pairing_challenge_consumed"));
  }
  function autoPair() {
    if (!pairCid || !pairCode) { if (window.location.hash === "#view-mobile") showMobile(); return; }
    showMobile(); if (document.body) document.body.dataset.pairingMobile = "1"; status("Pairing this Android browser...");
    send("/api/v1/pair/complete", {challenge_id: pairCid, one_time_code: pairCode, device_label: "android-browser"}).then((body) => {
      if (body && body.device_token) writeToken(body.device_token);
      return finishPair("Paired. This browser keeps the HttpOnly session cookie.");
    }).catch(recoverPair);
  }
  function loadConnectEndpoints() {
    send("/api/v1/control-center/summary").then((body) => {
      const quick = (body && body.quick_connect_urls) || {}, select = byId("pair-endpoint-select"), recommended = String(quick.recommended_url || "");
      if (!select) return;
      (Array.isArray(quick.candidates) ? quick.candidates : []).forEach((row) => { if (!row || !row.url) return; const kind = String(row.kind || ""), option = document.createElement("option"); option.value = String(row.url); option.textContent = kind === "tailscale" ? ("Tailscale 跨网: " + option.value) : kind === "lan" ? ("局域网 Wi-Fi: " + option.value) : option.value; option.selected = option.value === recommended; select.appendChild(option); });
    }).catch(() => {});
  }
  function bindSync() { /* mobile-sync-client */ }
  function boot() {
    if (booted) return; booted = true; bindSync();
    if (!sessionToken() && window.innerWidth <= 820 && document.body) document.body.classList.add("remote-phone");
    if (window.innerWidth <= 820) showMobile();
    if (deviceToken() && !(pairCid && pairCode)) markPaired();
    autoPair(); bootVoice(); loadConnectEndpoints();
  }
  window.addEventListener("coop:project-changed", (e) => {
    if (e?.detail?.project_id) { activeProj = String(e.detail.project_id).trim(); Promise.resolve().then(() => { activeProj = ""; }); }
    voiceEpoch++; mediaOp++; mediaBusy = false; bumpDraft(); feedback("", ""); voiceSource = "keyboard_dictation";
    const oldRec = activeRec, oldMedia = activeMedia, oldStream = activeStream; activeRec = null; activeMedia = null; activeStream = null;
    if (byId("btn-voice-speech")) byId("btn-voice-speech").textContent = "🎤 语音";
    if (byId("btn-voice-record")) { byId("btn-voice-record").dataset.mediaOp = ""; byId("btn-voice-record").textContent = "Record for Local STT"; }
    stopTracks(oldStream); try { oldRec?.stop?.(); } catch {} try { if (oldMedia && oldMedia.state !== "inactive") oldMedia.stop(); } catch {}
  });
  document.addEventListener("DOMContentLoaded", boot); if (document.readyState !== "loading") boot();
})();
""".strip("\n")

def get_mobile_voice_css() -> str:
    """Return touch-friendly styles for the local-first voice panel."""
    return _VOICE_CSS

def render_mobile_voice_panel_html() -> str:
    """Return the local-first voice blurt panel."""
    return _VOICE_HTML

def get_mobile_voice_and_autopair_js(sync_client: str = "") -> str:
    """Return auto-pair, logout, and three-tier voice client script."""
    fragment = "\n".join("  " + line for line in sync_client.splitlines())
    return _VOICE_JS.replace("/* mobile-sync-client */", "\n" + fragment + "\n  ")
