"""Layer 6：手机端调度路由恢复列表、冲突重载与派发事务 JS 片段。

外层 IIFE 注入契约（缺一不可）：byId、esc、isId、isRev、okTurnMatch、FOLLOW、draft、setStatus、refreshSeq、recoverSeq、abortMap、routeCtrls、recCtrls、wantedPools、routeTrusted、fetchRouting、pendingPoolProject、pendingPoolSeq、loadedProject、live、syncControls、rows、fillPools、routeTouched、loading、applyRouting、resetKey、ensureKey、signature、key、api、armedRecover、ui、window、document。
"""

_MOBILE_ROUTING_RECOVERY_JS = r"""  const RECOVERABLE = ["approval_binding_drifted", "approval_expired"], ISOLATED_CODES = ["stop_unproven_isolated", "worktree_isolation_persist_failed", "worktree_isolation_unreadable"];
  let dispSeq = 0; const submitted = {}, recoveries = {}, dismissed = {};
  function publicRecovery(rec) { return {project_id: String(rec.project_id || ""), route: String(rec.route || "approval_gated"), mode: String(rec.mode || "ask"), requested_pool: String(rec.requested_pool || FOLLOW), code: String(rec.code || "approval_expired")}; }
  function bindRecovery(node, tid) {
    if (!node || node.disabled || !node.addEventListener || node.dataset.bound === "1") return;
    if (!node.dataset.turn) node.dataset.turn = (node.getAttribute && node.getAttribute("data-turn")) || tid;
    node.dataset.bound = "1"; node.addEventListener("click", () => recover(node.dataset.turn));
  }
  function renderRecoveries() {
    const host = byId("mob-route-recovery"), tids = Object.keys(recoveries); if (!host) return;
    if (!tids.length) { host.hidden = true; host.innerHTML = ""; host.dataset.payload = ""; return; }
    host.innerHTML = tids.map((tid, i) => {
      const rec = recoveries[tid], dis = !!rec.disabled, text = esc("⛔ " + String(rec.code || "approval_expired") + "：本回合未执行。"), idAttr = i === 0 ? 'id="mob-route-recover" ' : "";
      const btn = dis ? '<button ' + idAttr + 'class="mob-route-recover" data-turn="' + esc(tid) + '" type="button" disabled>恢复不可用</button>' : '<button ' + idAttr + 'class="mob-route-recover" data-turn="' + esc(tid) + '" type="button">重新发起审批</button>';
      return '<span class="mob-route-recovery-item">' + text + ' ' + btn + '</span>';
    }).join(" ");
    host.dataset.payload = JSON.stringify(publicRecovery(recoveries[tids[0]])); host.hidden = false;
    const first = byId("mob-route-recover"); if (first) { first.dataset.turn = tids[0]; bindRecovery(first, tids[0]); }
    if (typeof host.querySelectorAll === "function") Array.prototype.forEach.call(host.querySelectorAll(".mob-route-recover"), (n, i) => bindRecovery(n, tids[i] || tids[0]));
  }
  function dropRecoveries(pid) {
    recoverSeq++; const target = String(pid || "");
    for (const tid of Object.keys(recoveries)) if (!target || recoveries[tid].project_id === target) delete recoveries[tid];
    for (const tid of Object.keys(submitted)) if (!target || submitted[tid].project_id === target) delete submitted[tid];
    for (const tid of Object.keys(dismissed)) if (!target || dismissed[tid] === target) delete dismissed[tid];
    renderRecoveries();
  }
  function disableRecoveries(pid) {
    recoverSeq++; const target = String(pid || "");
    for (const tid of Object.keys(recoveries)) if (!target || recoveries[tid].project_id === target) { recoveries[tid].disabled = true; recoveries[tid].prompt = ""; }
    renderRecoveries();
  }
  function mergeRecovery(turn, tid, code) {
    const snap = submitted[tid] || {}, pid = String(snap.project_id != null ? snap.project_id : (turn.project_id || draft().project_id || ""));
    if (recoveries[tid]?.disabled && routeTrusted[pid] !== true) return;
    const pool = snap.requested_pool != null ? snap.requested_pool : (turn.requested_pool != null ? turn.requested_pool : FOLLOW);
    recoveries[tid] = {project_id: pid, route: String(snap.route || turn.route || "approval_gated"), mode: String(snap.mode || turn.mode || "ask"), requested_pool: String(pool), code, prompt: String(snap.prompt != null ? snap.prompt : (turn.prompt || draft().prompt || "")), disabled: false};
  }
  function offerRecovery(turn, code, tid) { mergeRecovery(turn || {}, String(tid || (turn && turn.turn_id) || "dispatch-error"), code); renderRecoveries(); }
  function syncTurns(turns) {
    const list = Array.isArray(turns) ? turns : ((turns && (turns.turns || turns.items)) || []);
    list.forEach((turn) => {
      if (!turn || turn._unverifiedPid) return;
      const tid = String(turn.turn_id || ""), code = String(turn.error_code || ""); if (!tid || RECOVERABLE.indexOf(code) < 0) return;
      const pid = String(turn.project_id || submitted[tid]?.project_id || "");
      if (recoveries[tid]?.disabled && routeTrusted[pid] !== true) return;
      if (submitted[tid] || (((!recoveries[tid] || recoveries[tid].disabled) && !dismissed[tid]) && (!ui || isId(turn.project_id)))) { delete dismissed[tid]; mergeRecovery(turn, tid, code); }
    });
    if (!Object.keys(recoveries).length) return false;
    renderRecoveries(); return true;
  }
  function renderOutcome(turn) {
    const status = typeof turn?.status === "string" ? turn.status : "", code = typeof turn?.error_code === "string" ? turn.error_code : "", tid = String((turn && turn.turn_id) || "");
    if (ISOLATED_CODES.indexOf(code) >= 0) { setStatus("⛔ 工作树已隔离（" + code + "）：需 owner 经隔离解除接口处理后才能继续派发", "err"); return; }
    if (RECOVERABLE.indexOf(code) >= 0) { offerRecovery(turn || {}, code); return; }
    if (status === "awaiting_approval") setStatus("⏳ 已进入待审批（" + tid + "）：owner 批准前不会执行", "");
    else if (status === "queued") setStatus("✅ 已排队（" + tid + "），本地 Agent 即将执行", "ok");
    else if (status === "running") setStatus("🏃 正在执行（" + tid + "）", "ok");
    else if (status === "completed") setStatus("✅ 已完成（" + tid + "）", "ok");
    else if (status === "failed" || status === "cancelled") setStatus("❌ " + status + "：" + (code || "未执行"), "err");
    else setStatus("已提交（" + tid + "）", "ok");
  }
  async function resolveConflict(payload, txProj, guard) {
    const startSeq = refreshSeq; let data;
    try { data = await fetchRouting(txProj); } catch (err) {
      if (refreshSeq !== startSeq || !guard()) return null;
      routeTrusted[txProj] = false; disableRecoveries(txProj); pendingPoolProject = ""; pendingPoolSeq = 0; loadedProject = ""; live = null; syncControls();
      setStatus("调度路由读取失败：" + (err.message || "routing_unavailable"), "err"); return null;
    }
    if (refreshSeq !== startSeq || !guard()) return null;
    const projects = Array.isArray(data.projects) ? data.projects : [], targetRow = projects.filter((r) => r && r.project_id === txProj)[0] || null, badPid = ui ? data.project_id !== txProj : (data.project_id !== undefined && data.project_id !== txProj);
    if (badPid || !targetRow || targetRow.revision_status !== "ok" || !isRev(targetRow.live_revision) || targetRow.worktree_isolated) {
      routeTrusted[txProj] = false; disableRecoveries(txProj); pendingPoolProject = ""; pendingPoolSeq = 0; loadedProject = ""; live = null; syncControls();
      setStatus("实时版本不可用或已隔离，请刷新后再试", "err"); return null;
    }
    const avail = [FOLLOW, "auto"].concat((((data && data.executor_inspection) || {}).available_pools || []).map(String)), wantPool = String(payload.requested_pool || FOLLOW), route = byId("mob-route-route"), pool = byId("mob-route-pool");
    if (avail.indexOf(wantPool) < 0) {
      wantedPools[txProj] = wantPool; rows = projects; fillPools(data); if (pool) pool.value = ""; if (route) route.value = String(payload.route);
      routeTouched = true; refreshSeq += 1; pendingPoolProject = txProj; pendingPoolSeq = refreshSeq; loadedProject = ""; live = null; syncControls();
      setStatus("原指定源池（" + wantPool + "）已不可用，请重新选择源池后再提交", "err"); return null;
    }
    wantedPools[txProj] = wantPool; refreshSeq += 1; routeTrusted[txProj] = true; pendingPoolProject = ""; pendingPoolSeq = 0; loading = false; routeTouched = true; applyRouting(data, txProj);
    if (!byId("mob-route-project") || byId("mob-route-project").value !== txProj) { loadedProject = ""; live = null; syncControls(); setStatus("实时版本不可用或已隔离，请刷新后再试", "err"); return null; }
    if (route) route.value = String(payload.route); if (pool) pool.value = wantPool; loadedProject = txProj; resetKey(); syncControls();
    setStatus("实时版本已更新：已换新幂等键，请确认后重新提交", "err"); return null;
  }
  async function dispatch(payload) {
    const txKey = ensureKey(payload), txSig = signature(payload), txProj = String(payload.project_id || ""), mySeq = ++dispSeq;
    const sameTx = () => String((byId("mob-route-project") && byId("mob-route-project").value) || "") === txProj && signature(draft()) === txSig && key === txKey;
    setStatus("正在派发到 " + (payload.project_id || "目标项目") + "…", "");
    try {
      const expActor = ui?.expectedActor?.(txProj) || "", reqBody = {project_id: payload.project_id, prompt: payload.prompt, route: payload.route, mode: payload.mode, requested_pool: payload.requested_pool, idempotency_key: txKey, expected_revision: live};
      if (expActor) reqBody.expected_actor_id = expActor;
      const result = await api("POST", "/api/v1/scheduler/dispatch", reqBody);
      const turn = result && result.ok !== false && result.error == null && result.turn && typeof result.turn === "object" && result.turn.error == null ? result.turn : null, okId = ui ? (isId(turn?.project_id) && turn.project_id === txProj && isId(turn?.idempotency_key) && turn.idempotency_key === txKey) : ((turn?.project_id === undefined || turn?.project_id === txProj) && (turn?.idempotency_key === undefined || turn?.idempotency_key === txKey));
      if (!turn || !isId(turn.turn_id) || typeof turn.status !== "string" || VALID_ST.indexOf(turn.status) < 0 || !okId || !okTurnMatch(turn, reqBody, result?.route)) throw Object.assign(new Error("invalid_dispatch_response"), {code: "invalid_dispatch_response"});
      const tid = String(turn.turn_id);
      submitted[tid] = {project_id: String(payload.project_id || ""), route: String(payload.route || ""), mode: String(payload.mode || ""), requested_pool: String(payload.requested_pool || FOLLOW), prompt: String(payload.prompt || "")}; delete dismissed[tid];
      if (sameTx()) { renderOutcome(turn); if (!ui && turn.status !== "awaiting_approval") { const input = byId("voice-blurt-input"); if (input) { input.value = ""; window.dispatchEvent(new CustomEvent("coop:draft-mutated")); } resetKey(); } }
      window.dispatchEvent(new CustomEvent("coop:turns-updated")); return result;
    } catch (error) {
      const code = String((error && (error.code || error.message)) || ""), unknown = code === "invalid_response_body" || code === "invalid_dispatch_response" || code === "network_error" || (error?.status >= 500) || error?.status === 408;
      if (code === "actor_conflict") { const matched = sameTx(), msg = "⛔ 当前操作者与未决事务不一致（actor_conflict），已阻止重复建单"; window.dispatchEvent(new CustomEvent("coop:turns-updated")); refresh(txProj).then(() => { if (mySeq === dispSeq && matched && String((byId("mob-route-project") && byId("mob-route-project").value) || "") === txProj) setStatus(msg, "err"); }, () => {}); if (matched) setStatus(msg, "err"); return null; }
      if (unknown || /idempotency/i.test(code)) window.dispatchEvent(new CustomEvent("coop:turns-updated"));
      if (!sameTx()) return null;
      if (code === "revision_conflict") return await resolveConflict(payload, txProj, sameTx);
      if (/idempotency/i.test(code)) { setStatus("⚠️ 原幂等键已在服务端存在记录但当前配置已变（" + code + "）：已保留原幂等键，请先核对下方列表", "err"); return null; }
      if (RECOVERABLE.indexOf(code) >= 0) { offerRecovery(Object.assign({route: payload.route, mode: payload.mode, project_id: payload.project_id, requested_pool: payload.requested_pool}, {prompt: payload.prompt}), code); return null; }
      if (unknown) { setStatus("响应读取失败，结果未知：已保留原幂等键与草稿，请安全重试", "err"); return null; }
      if (sameTx()) setStatus("派发失败：" + (code || "dispatch_failed"), "err"); return null;
    }
  }
  async function inspectRecovery(payload, startSeq) {
    const pid = String(payload.project_id || ""), fresh = () => startSeq === undefined || recoverSeq === startSeq;
    const deny = () => { if (fresh()) routeTrusted[pid] = false; };
    let data; try { data = await fetchRouting(pid, true); } catch (error) {
      if (error?.code === "recover_aborted") return {error: "", disable: false, data: null};
      deny(); return {error: "目标项目路由读取失败，已禁用恢复入口", disable: true, data: null};
    }
    const projects = Array.isArray(data.projects) ? data.projects : [], targetRow = projects.filter((r) => r && r.project_id === pid)[0] || null, badPid = ui ? data.project_id !== pid : (data.project_id !== undefined && data.project_id !== pid);
    if (badPid || !targetRow || targetRow.revision_status !== "ok" || !isRev(targetRow.live_revision) || targetRow.worktree_isolated) { deny(); return {error: "目标项目实时版本不可用或已隔离，已禁用恢复入口", disable: !badPid, data: null}; }
    const avail = [FOLLOW, "auto"].concat((((data && data.executor_inspection) || {}).available_pools || []).map(String)), wantPool = String(payload.requested_pool || FOLLOW);
    if (avail.indexOf(wantPool) < 0) return {error: "原指定源池（" + wantPool + "）当前不可用，已保留恢复入口", data: null};
    if (fresh()) routeTrusted[pid] = true; return {data: data, wantPool: wantPool};
  }
  async function recover(tid) {
    const id = String(tid || ""), rec = id && recoveries[id]; if (!rec || rec.disabled) return;
    const targetId = String(rec.project_id || ""), start = ui ? ui.getVerifiedActor?.(targetId) : {actor_id: "", actor_verifiable: true};
    if (ui && (typeof ui.getVerifiedActor !== "function" || !start?.actor_verifiable || !start?.actor_id)) { recoverSeq++; setStatus("身份未核实，已阻止恢复", "err"); return; }
    const ctx = {targetId, startSeq: ++recoverSeq, startActor: start.actor_id}, inputEl = byId("voice-blurt-input"), startProj = String((byId("mob-route-project") && byId("mob-route-project").value) || ""), startDraft = inputEl ? String(inputEl.value || "") : "";
    if (startProj && startProj !== targetId && startDraft.trim() && armedRecover !== id) {
      armedRecover = id; setStatus("当前项目（" + startProj + "）存在未保存草稿，再次点击「重新发起审批」以确认切换并覆盖草稿", "err");
      const armSeq = recoverSeq; inspectRecovery(rec, armSeq).then((check) => {
        if (check.error && recoveries[id] && armedRecover === id && armSeq === recoverSeq) {
          armedRecover = "";
          if (check.disable) disableRecoveries(targetId);
          setStatus(check.error, "err");
        }
      });
      return;
    }
    const snap = () => JSON.stringify([byId("mob-route-project")?.value || "", inputEl?.value || "", byId("voice-turn-mode")?.value || "", byId("mob-route-pool")?.value || "", byId("mob-route-route")?.value || ""]), startSnap = snap(), check = await inspectRecovery(rec, ctx.startSeq);
    if (recoverSeq !== ctx.startSeq || snap() !== startSnap) { if (snap() !== startSnap) setStatus("草稿在恢复期间已更新，已取消覆盖并保留恢复入口", "err"); armedRecover = ""; return; }
    if (check.error || !check.data) {
      if (check.disable) disableRecoveries(targetId);
      if (check.error) setStatus(check.error, "err"); return;
    }
    const data = check.data, wantPool = check.wantPool, mode = document.querySelector("#voice-turn-mode");
    wantedPools[targetId] = wantPool; abortMap(routeCtrls); refreshSeq += 1; pendingPoolProject = ""; pendingPoolSeq = 0; loading = false; applyRouting(data, targetId, true);
    const route = byId("mob-route-route"), pool = byId("mob-route-pool"), project = byId("mob-route-project"), after = ui ? ui.getVerifiedActor?.(targetId) : start;
    const sameActor = !ui || (after?.actor_verifiable && after.actor_id === ctx.startActor);
    const canApply = recoverSeq === ctx.startSeq && !!project && project.value === targetId && routeTrusted[targetId] === true
      && sameActor && !!recoveries[id] && !recoveries[id].disabled;
    if (!canApply) { loadedProject = ""; live = null; syncControls(); setStatus("目标项目路由或身份校验失败，已中止恢复", "err"); return; }
    loadedProject = targetId; if (inputEl) { inputEl.value = rec.prompt; window.dispatchEvent(new CustomEvent("coop:draft-mutated")); }
    if (route) route.value = rec.route; if (pool) pool.value = wantPool; if (mode) mode.value = rec.mode;
    routeTouched = true; ui?.recovered?.(targetId, String(rec.route || "approval_gated")); resetKey(); delete recoveries[id]; delete submitted[id]; dismissed[id] = targetId || "__anon__"; renderRecoveries(); syncControls();
    setStatus("已回填最新实时版本与新幂等键，请确认后再提交", "ok"); armedRecover = "";
    if (startProj !== targetId) window.dispatchEvent(new CustomEvent("coop:project-changed", {detail: {project_id: targetId}}));
  }""".strip("\n")

def get_mobile_routing_recovery_js_fragment() -> str:
    """恢复列表与派发事务片段；由客户端 IIFE 注入共享闭包。"""
    return _MOBILE_ROUTING_RECOVERY_JS
