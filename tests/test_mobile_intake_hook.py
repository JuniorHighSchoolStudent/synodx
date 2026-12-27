"""WP-M-HOOK 真实装配 JS 与隔离 HTTP 行为回归测试。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_ui_assets import get_mobile_ergonomics_client_js, render_dashboard_html
from synodx.device_pairing_policy import default_device_ledger_path
from synodx.mobile_task_turn_store import get_task_turn
from synodx.onboarded_project_registry import register_onboarded_project
from tests.test_frontend_layout_fullpage import _HARNESS, _run_full

SESSION = "mhook-session"
EXECUTOR = {
    "pool": "pool-a",
    "modes": ["ask", "work"],
    "argv_template": ["python", "-c", "pass"],
    "skip_which_check": True,
    "model_id": "model-a",
    "declared_readonly": True,
}

_APPROVE_CONTRACT_JS = r"""
let mode = "ok", grantId = "sgr-0123456789abcdef", turnsUp = 0;
handle = (url, _id, body) => {
  if (!url.includes("/scheduler/approve")) return null;
  if (mode === "bad_project") return response({ok: true, turn: {turn_id: body.turn_id, project_id: "B", approval_digest: body.approval_digest, approval_action: body.action, status: "queued"}});
  if (mode === "bad_turn") return response({ok: true, turn: {turn_id: "other", project_id: body.project_id, approval_digest: body.approval_digest, approval_action: body.action, status: "queued"}});
  if (mode === "bad_digest") return response({ok: true, turn: {turn_id: body.turn_id, project_id: body.project_id, approval_digest: "wrong", approval_action: body.action, status: "queued"}});
  if (mode === "bad_action") return response({ok: true, turn: {turn_id: body.turn_id, project_id: body.project_id, approval_digest: body.approval_digest, approval_action: "allow_once", status: "queued"}});
  if (mode === "deny_not_cancelled") return response({ok: true, turn: {turn_id: body.turn_id, project_id: body.project_id, approval_digest: body.approval_digest, approval_action: "deny", status: "queued"}});
  const turn = {turn_id: body.turn_id, project_id: body.project_id, approval_digest: body.approval_digest, approval_action: body.action, status: body.action === "deny" ? "cancelled" : "queued"};
  if (body.action === "allow_session" && grantId !== "__omit__") turn.session_grant_id = grantId;
  return response({ok: true, turn});
};
bootFullPage(); window.addEventListener("coop:turns-updated", () => turnsUp++); await wait(); await wait();
const hook = window.__coopMobileRoutingHook;
const call = (action, turn_id, approval_digest) => hook.approveTurn({project_id: "A", turn_id, action, approval_digest});
assert.equal(await call("allow_once", "t-1", "dg-1"), true);
const msgOnce = $("mob-route-status").textContent;
assert.equal(await call("allow_session", "t-2", "dg-2"), true);
const msgSess = $("mob-route-status").textContent;
assert.equal(await call("deny", "t-3", "dg-3"), true);
const msgDeny = $("mob-route-status").textContent;
assert.notEqual(msgOnce, msgSess); assert.notEqual(msgOnce, msgDeny); assert.notEqual(msgSess, msgDeny);
assert.match(msgOnce, /允许一次/); assert.match(msgSess, /会话/); assert.match(msgDeny, /拒绝/);
const approveCalls = calls.filter(c => c.url.includes("/scheduler/approve"));
assert.equal(approveCalls.length, 3);
for (const c of approveCalls) assert.deepEqual(Object.keys(c.body).sort(), ["action", "approval_digest", "project_id", "turn_id"]);
const badGrants = ["__omit__", null, "", "   ", " sgr-0123456789abcdef", "sgr-0123456789abcdef ", "sgr-short", "sgr-0123456789ABCDEF", "bad-0123456789abcdef"];
for (let i = 0; i < badGrants.length; i++) {
  grantId = badGrants[i]; const prev = turnsUp;
  assert.equal(await call("allow_session", "t-bg-" + i, "dg-bg-" + i), false);
  assert(turnsUp > prev); assert.match($("mob-route-status").textContent, /invalid_approval_response/);
  assert.match($("mob-route-status").textContent, /结果未知/);
}
grantId = "sgr-0123456789abcdef";
for (const [idx, m] of ["bad_project", "bad_turn", "bad_digest", "bad_action", "deny_not_cancelled"].entries()) {
  mode = m; const prev = turnsUp, act = m === "deny_not_cancelled" ? "deny" : (m === "bad_action" ? "allow_session" : "allow_once");
  assert.equal(await call(act, "t-m-" + idx, "dg-m-" + idx), false);
  assert(turnsUp > prev); assert.match($("mob-route-status").textContent, /invalid_approval_response/);
}
console.log(JSON.stringify({ok: true, count: approveCalls.length}));
"""

_STALE_409_AND_DISCONNECT_JS = r"""
let appMode = "409", turnsRows = [], turnsUp = 0;
handle = (url, _id, body) => {
  if (url.includes("/turns")) return response({ok: true, project_id: "A", actor_id: "owner", actor_verifiable: true, turns: turnsRows, pending_approvals: turnsRows.filter(t => t.status === "awaiting_approval"), has_more: false, total_turns: turnsRows.length});
  if (!url.includes("/scheduler/approve")) return null;
  if (appMode === "409") return response({error: "approval_digest_mismatch"}, 409);
  if (appMode === "disconnect") return Promise.reject(new Error("offline"));
  return response({ok: true, turn: {turn_id: body.turn_id, project_id: body.project_id, approval_digest: body.approval_digest, approval_action: body.action, status: body.action === "deny" ? "cancelled" : "queued"}});
};
bootFullPage(); window.addEventListener("coop:turns-updated", () => turnsUp++); await wait(); await wait();
const hook = window.__coopMobileRoutingHook;
const posts = () => calls.filter(c => c.url.includes("/scheduler/approve")).map(c => c.body);
const prev409 = turnsUp;
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-409", action: "allow_once", approval_digest: "dg-stale"}), false);
assert(turnsUp > prev409); assert.equal(posts().length, 1); assert.equal(posts()[0].action, "allow_once");
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-409", action: "allow_once", approval_digest: "dg-stale"}), false);
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-409", action: "deny", approval_digest: "dg-stale"}), false);
assert.equal(posts().length, 1);
appMode = "disconnect";
const prevNet = turnsUp;
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "allow_session", approval_digest: "dg-net"}), false);
assert(turnsUp > prevNet); assert.equal(posts().length, 2); assert.equal(posts()[1].action, "allow_session");
assert.match($("mob-route-status").textContent, /结果未知/);
await wait(); await wait();
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "allow_session", approval_digest: "dg-net"}), false);
assert.equal(posts().length, 2);
appMode = "ok";
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "allow_once", approval_digest: "dg-fresh"}), true);
assert.equal(posts().length, 3); assert.equal(posts()[2].approval_digest, "dg-fresh");
console.log(JSON.stringify({posts: posts().length}));
"""

_IDENTITY_ISOLATION_JS = r"""
let actorNow = "actor-a", dispMode = "504", resolveClean = null, cleanDone = false, origKey = "", seenTurns = 0;
handle = (url, id, body) => {
  const pid = id || "A";
  const act = actorNow === "unverifiable" ? {actor_id: null, actor_verifiable: false} : {actor_id: actorNow, actor_verifiable: true};
  if (url.includes("/scheduler/routing")) return response({ok: true, projects, project_id: pid, project_sha256: "1".repeat(64), scheduler_routing: sr("approval_gated"), executor_inspection: {available_pools: ["pool-" + pid], executors: []}, ...act});
  if (url.includes("/turns")) {
    seenTurns++;
    const rows = actorNow === "actor-a-reconcile" && origKey ? [{turn_id: "t-a-ok", project_id: "A", created_actor_id: "actor-a", actor_id: "actor-a", idempotency_key: origKey, prompt: "secret-A", mode: "work", route: "approval_gated", approval_required: true, requested_pool: "__follow_default__", expected_revision: REV_A, revision: REV_A, status: "completed"}] : [];
    const kl = origKey ? {[origKey]: actorNow === "actor-a-reconcile" ? rows[0] : (actorNow === "unverifiable" ? "unverifiable" : null)} : {};
    const turnAct = actorNow === "actor-a-reconcile" ? {actor_id: "actor-a", actor_verifiable: true} : act;
    return response({ok: true, project_id: pid, turns: rows, pending_approvals: [], total_turns: rows.length, has_more: false, key_lookup: kl, has_unreadable_turns: false, ...turnAct});
  }
  if (url.includes("/scheduler/dispatch")) { if (!origKey && body?.idempotency_key) origKey = body.idempotency_key; return dispMode === "504" ? response({error: "timeout"}, 504) : response({ok: true, turn: {turn_id: "t-ok", project_id: pid, idempotency_key: body.idempotency_key, status: "queued"}}); }
  if (url.includes("/voice/intake")) return new Promise(r => { resolveClean = () => { cleanDone = true; r(response({ok: true, raw_transcript: "secret-A", cleaned_text: "CLEANED-SECRET-A"})); }; });
  if (url.includes("/devices/logout")) return response({ok: true});
  return null;
};
const settle = async (n = 5) => { for (let i = 0; i < n; i++) await wait(); };
const syncActor = async (next) => {
  actorNow = next; const before = seenTurns;
  window.dispatchEvent(new CustomEvent("coop:turns-updated"));
  for (let i = 0; i < 40 && seenTurns === before; i++) await wait();
  await window.__coopMobileRoutingHook.refresh($("project-switcher").value);
  await settle(5);
};
// 1. Legacy ownerless v1/v2 drafts must never echo in full page
store.set("coop_project_drafts_v1", JSON.stringify({A: {prompt: "legacy-v1-secret", mode: "work", pool: "__follow_default__"}}));
store.set("coop_project_drafts_v2", JSON.stringify({A: {prompt: "ownerless-v2-secret", mode: "work", route: "", pool: "__follow_default__", route_source: "default", ts: 100}}));
bootFullPage(); await settle(6);
assert.equal($("voice-blurt-input").value, "");
assert.equal($("voice-turn-mode").value, "ask");
// 2. Actor A creates draft, attachment, preview, recovery, async clean, and 504 pending tx
const fileInput = document.createElement("input"); fileInput.setAttribute("type", "file"); fileInput.value = "C:\\fakepath\\secret.txt";
$("mobile-voice-box").appendChild(fileInput);
$("voice-turn-mode").value = "work"; $("voice-turn-mode").emit("change");
$("voice-blurt-input").value = "secret-A"; $("voice-blurt-input").emit("input");
$("voice-blurt-preview").innerHTML = "<pre>secret-preview</pre>";
assert.equal(JSON.parse(store.get("coop_project_drafts_v2")).A.prompt, "secret-A");
assert.equal(JSON.parse(store.get("coop_project_drafts_v2")).A.actor_id, "actor-a");
$("btn-voice-save").click(); await settle(2); assert(resolveClean);
$("btn-voice-submit-help").click(); await settle(5); assert(origKey);
window.__coopMobileRoutingHook.syncTurns([{turn_id: "rec-a", project_id: "A", created_actor_id: "actor-a", status: "failed", error_code: "approval_expired", prompt: "secret-A", mode: "work", route: "approval_gated", requested_pool: "__follow_default__"}]);
assert.equal($("mob-route-recovery").hidden, false);
// 3. Switch to Actor B: draft, preview, attachment, recovery cleared; late async result dropped; pending tx kept without leaking text
await syncActor("actor-b");
assert.equal($("voice-blurt-input").value, "");
assert.equal($("voice-turn-mode").value, "ask");
assert.equal($("voice-blurt-preview").innerHTML, "");
assert.equal(fileInput.value, "");
assert.equal($("mob-route-recovery").hidden, true);
resolveClean(); await settle(4);
assert.equal(cleanDone, true);
assert.equal($("voice-blurt-preview").innerHTML, "");
assert.equal($("voice-blurt-input").value, "");
const pendingAfterB = Object.values(JSON.parse(store.get("coop_pending_tx_v2") || "{}"));
assert.equal(pendingAfterB.length, 1); assert.equal(pendingAfterB[0].actor_id, "actor-a");
// Reload as Actor B: still no leak of Actor A draft or pending tx prompt
bootFullPage(); await settle(6);
assert.equal($("voice-blurt-input").value, "");
// Actor A returns: pending tx reconciles cleanly
await syncActor("actor-a-reconcile");
assert.equal(store.get("coop_pending_tx_v2"), "{}");
assert.equal($("voice-blurt-input").value, "");
// 4. Cross-project identity switch (A -> B project, switch actor on B, return to A) never leaks A's draft
actorNow = "actor-a"; bootFullPage(); await settle(6);
$("voice-blurt-input").value = "projA-actorA-only"; $("voice-blurt-input").emit("input");
switchTo("B"); await settle(6);
await syncActor("actor-b");
switchTo("A"); await settle(6);
assert.equal($("voice-blurt-input").value, "");
// 5. Logout clears DOM + persisted drafts while keeping pending tx for re-login reconciliation
actorNow = "actor-a"; origKey = ""; bootFullPage(); await settle(6);
const fileInput2 = document.createElement("input"); fileInput2.setAttribute("type", "file"); fileInput2.value = "C:\\fakepath\\logout.txt";
$("mobile-voice-box").appendChild(fileInput2);
$("voice-blurt-input").value = "before-logout"; $("voice-blurt-input").emit("input");
$("voice-blurt-preview").innerHTML = "<pre>before-logout-preview</pre>";
$("btn-voice-submit-help").click(); await settle(5); assert(origKey);
$("btn-mobile-logout").click(); await settle(4);
assert.equal($("voice-blurt-input").value, "");
assert.equal($("voice-blurt-preview").innerHTML, "");
assert.equal(fileInput2.value, "");
assert.equal(store.get("coop_project_drafts_v2") || "", "");
assert.equal(Object.values(JSON.parse(store.get("coop_pending_tx_v2") || "{}")).length, 1);
console.log(JSON.stringify({ok: true}));
"""

_CONFLICTING_SOURCES_IDENTITY_JS = r"""
let turnsActorNow = "actor-a", seenTurns = 0;
handle = (url, id) => {
  const pid = id || "A";
  if (url.includes("/scheduler/routing")) return response({ok: true, projects, project_id: pid, project_sha256: "1".repeat(64), scheduler_routing: sr("approval_gated"), executor_inspection: {available_pools: ["pool-" + pid], executors: []}, actor_id: "local", actor_verifiable: true});
  if (url.includes("/turns")) {
    seenTurns++;
    return response({ok: true, project_id: pid, turns: [], pending_approvals: [], total_turns: 0, has_more: false, key_lookup: {}, has_unreadable_turns: false, actor_id: turnsActorNow, actor_verifiable: true});
  }
  return null;
};
const settle = async (n = 5) => { for (let i = 0; i < n; i++) await wait(); };
const pollTurns = async (nextActor) => {
  turnsActorNow = nextActor; const before = seenTurns;
  window.dispatchEvent(new CustomEvent("coop:turns-updated"));
  for (let i = 0; i < 40 && seenTurns === before; i++) await wait();
  await settle(4);
};
const txSig = JSON.stringify(["A", "approval_gated", "work", "__follow_default__", "old-tx-prompt"]);
store.set("coop_pending_tx_v2", JSON.stringify({[txSig]: {ver: 3, project_id: "A", key: "ik-old-a", bodySig: txSig, rev: REV_A, prompt: "old-tx-prompt", mode: "work", route: "approval_gated", eff_route: "approval_gated", route_source: "user", pool: "__follow_default__", actor_id: "actor-a", compat: false, edit_seq: 0, unknown: true, ts: 10}}));
bootFullPage(); await settle(6);
const fileInput = document.createElement("input"); fileInput.setAttribute("type", "file"); fileInput.value = "C:\\fakepath\\conflict.txt";
$("mobile-voice-box").appendChild(fileInput);
$("voice-blurt-input").value = "synthetic-draft"; $("voice-blurt-input").emit("input");
$("voice-blurt-preview").innerHTML = "<pre>conflict-preview</pre>";
$("mob-route-recovery").hidden = false; $("mob-route-recovery").innerHTML = "<button class='mob-route-recover'>recover</button>";
// Same conflicting unknown poll must NOT erase user's in-progress typing
await pollTurns("actor-a");
assert.equal($("voice-blurt-input").value, "synthetic-draft");
assert.equal(fileInput.value, "C:\\fakepath\\conflict.txt");
assert.equal($("voice-blurt-preview").innerHTML, "<pre>conflict-preview</pre>");
// Real turns actor change (actor-a -> actor-b) while routing stays local MUST clear DOM draft/attachments/preview/recovery and preserve pending tx
await pollTurns("actor-b");
assert.equal($("voice-blurt-input").value, "");
assert.equal(fileInput.value, "");
assert.equal($("voice-blurt-preview").innerHTML, "");
assert.equal($("mob-route-recovery").hidden, true);
const keptTxs = Object.values(JSON.parse(store.get("coop_pending_tx_v2") || "{}"));
assert.equal(keptTxs.length, 1); assert.equal(keptTxs[0].key, "ik-old-a"); assert.equal(keptTxs[0].actor_id, "actor-a");
// Subsequent identical poll as actor-b must NOT erase new typing
$("voice-blurt-input").value = "actor-b-draft"; $("voice-blurt-input").emit("input");
await pollTurns("actor-b");
assert.equal($("voice-blurt-input").value, "actor-b-draft");
console.log(JSON.stringify({ok: true}));
"""

_BACKGROUND_SYNC_AND_CONFIRM_JS = r"""
const posts = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).map(c => c.body);
handle = (url, id) => {
  const pid = id || "A";
  if (url.includes("/scheduler/routing")) return response({ok: true, projects, project_id: pid, project_sha256: "f".repeat(64), scheduler_routing: sr("approval_gated"), executor_inspection: {available_pools: ["pool-" + pid], executors: []}, actor_id: "owner", actor_verifiable: true});
  if (url.includes("/turns")) return response({ok: true, project_id: pid, actor_id: "owner", actor_verifiable: true, turns: [], pending_approvals: [], total_turns: 0, has_more: false, key_lookup: {}, has_unreadable_turns: false});
  return null;
};
const settle = async (n = 4) => { for (let i = 0; i < n; i++) await wait(); };
const freshMeta = (pid, seq) => ({project_id: pid, fresh: true, complete: true, truncated: false, unreadable: false, actor_id: "owner", actor_unverifiable: false, sync_seq: seq, key_lookup: {}});
const sig = JSON.stringify(["A", "", "work", "__follow_default__", "prior"]);
store.set("coop_pending_tx_v2", JSON.stringify({[sig]: {project_id: "A", key: "k-unk", prompt: "prior", mode: "work", route: "", pool: "__follow_default__", rev: REV_A, unknown: true, bodySig: sig, actor_id: "owner"}}));
bootFullPage(); await settle(6);
$("voice-turn-mode").value = "work"; $("voice-turn-mode").emit("change");
$("voice-blurt-input").value = "typed-before-confirm"; $("voice-blurt-input").emit("input");
const storage = window.sessionStorage, normalSet = storage.setItem;
storage.setItem = function(k, v) { if (k === "coop_project_drafts_v2") throw new Error("QuotaExceededError"); return normalSet.call(this, k, v); };
$("voice-blurt-input").value = "kept-under-quota"; $("voice-blurt-input").emit("input");
window.__coopMobileRoutingHook.notifySyncFailed("B");
window.__coopMobileRoutingHook.syncTurns([], freshMeta("B", 8));
await settle(2);
assert.equal($("voice-blurt-input").value, "kept-under-quota");
assert.equal($("project-switcher").value, "A");
storage.setItem = normalSet;
$("voice-blurt-input").value = "prior"; $("voice-blurt-input").emit("input");
$("btn-voice-submit-help").click(); await settle(2);
assert.equal(posts().length, 0);
assert.match($("mob-route-status").textContent, /历史未决事务缺少原有效路由/);
window.__coopMobileRoutingHook.notifySyncFailed("B");
window.__coopMobileRoutingHook.syncTurns([], freshMeta("A", 9));
await settle(2);
$("btn-voice-submit-help").click(); await settle(3);
assert.equal(posts().length, 1);
assert.equal(posts()[0].idempotency_key, "k-unk");
assert.equal(posts()[0].route, "approval_gated");
console.log(JSON.stringify({ok: true, posts: posts().length}));
"""

_DISCONNECT_REFRESH_JS = r"""
let appMode = "disconnect";
const sameTurn = {turn_id: "t-net", project_id: "A", status: "awaiting_approval", approval_digest: "dg-net", created_actor_id: "owner", actor_id: "owner", prompt: "review", mode: "ask", route: "approval_gated", approval_required: true};
handle = (url, _id, body) => {
  if (url.includes("/turns")) return response({ok: true, project_id: "A", actor_id: "owner", actor_verifiable: true, turns: [sameTurn], pending_approvals: [sameTurn], total_turns: 1, has_more: false, key_lookup: {}, has_unreadable_turns: false});
  if (!url.includes("/scheduler/approve")) return null;
  if (appMode === "disconnect") return Promise.reject(new Error("offline"));
  return response({ok: true, turn: {turn_id: body.turn_id, project_id: body.project_id, approval_digest: body.approval_digest, approval_action: body.action, status: body.action === "deny" ? "cancelled" : "queued", session_grant_id: body.action === "allow_session" ? "sgr-0123456789abcdef" : undefined}});
};
bootFullPage(); await wait(); await wait();
const hook = window.__coopMobileRoutingHook;
const posts = () => calls.filter(c => c.url.includes("/scheduler/approve")).map(c => c.body);
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "allow_once", approval_digest: "dg-net"}), false);
assert.equal(posts().length, 1);
assert.equal(posts()[0].action, "allow_once");
assert.match($("mob-route-status").textContent, /结果未知/);
hook.syncTurns([sameTurn], {project_id: "A", fresh: true, complete: true, truncated: false, unreadable: false, actor_id: "owner", actor_unverifiable: false, sync_seq: 4, key_lookup: {}});
await wait(); await wait();
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "allow_once", approval_digest: "dg-net"}), false);
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "deny", approval_digest: "dg-net"}), false);
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "allow_session", approval_digest: "dg-net"}), false);
assert.equal(posts().length, 1);
appMode = "ok";
assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-net", action: "allow_once", approval_digest: "dg-fresh"}), true);
assert.equal(posts().length, 2);
assert.equal(posts()[1].approval_digest, "dg-fresh");
console.log(JSON.stringify({ok: true, posts: posts().length}));
"""

_OWN_PENDING_RECOVERY_JS = r"""
const ownSig = JSON.stringify(["A", "direct_turn", "work", "__follow_default__", "own-pending"]);
const foreignSig = JSON.stringify(["A", "direct_turn", "work", "__follow_default__", "foreign-secret"]);
store.set("coop_project_drafts_v1", JSON.stringify({A: {prompt: "legacy-secret", mode: "work", pool: "__follow_default__"}}));
store.set("coop_project_drafts_v2", JSON.stringify({
  A: {prompt: "ownerless-secret", mode: "work", route: "", pool: "__follow_default__", route_source: "default", ts: 1},
  B: {prompt: "intruder-secret", mode: "work", route: "", pool: "__follow_default__", route_source: "default", actor_id: "intruder", ts: 2}
}));
store.set("coop_pending_tx_v2", JSON.stringify({
  [ownSig]: {ver: 3, project_id: "A", key: "ik-own", bodySig: ownSig, rev: REV_A, prompt: "own-pending", mode: "work", route: "", eff_route: "direct_turn", route_source: "default", pool: "__follow_default__", actor_id: "owner", edit_seq: 0, unknown: true, ts: 50},
  [foreignSig]: {ver: 3, project_id: "A", key: "ik-foreign", bodySig: foreignSig, rev: REV_A, prompt: "foreign-secret", mode: "work", route: "", eff_route: "direct_turn", route_source: "default", pool: "__follow_default__", actor_id: "intruder", edit_seq: 0, unknown: true, ts: 90}
}));
const settle = async (n = 4) => { for (let i = 0; i < n; i++) await wait(); };
bootFullPage(); await settle(6);
assert.equal($("voice-blurt-input").value, "own-pending");
assert.equal($("voice-turn-mode").value, "work");
const visible = $("voice-blurt-input").value + " " + ($("voice-blurt-preview").innerHTML || "");
assert.doesNotMatch(visible, /legacy-secret|ownerless-secret|foreign-secret|intruder-secret/);
window.__coopMobileRoutingHook.notifySyncFailed("B");
window.__coopMobileRoutingHook.syncTurns([], {project_id: "B", fresh: true, complete: true, truncated: false, unreadable: false, actor_id: "owner", actor_unverifiable: false, sync_seq: 6, key_lookup: {}});
await settle(2);
assert.equal($("voice-blurt-input").value, "own-pending");
switchTo("B"); await settle(4);
assert.equal($("voice-blurt-input").value, "");
assert.doesNotMatch($("voice-blurt-input").value, /intruder-secret|own-pending|foreign-secret/);
switchTo("A"); await settle(4);
assert.equal($("voice-blurt-input").value, "own-pending");
const kept = Object.values(JSON.parse(store.get("coop_pending_tx_v2") || "{}")).map(tx => tx.key).sort();
assert.deepEqual(kept, ["ik-foreign", "ik-own"]);
console.log(JSON.stringify({ok: true}));
"""

_REAL_HTTP_RUNNER_JS = r"""
extraWin = {
  fetch: async (url, init = {}) => {
    const fullUrl = /^https?:\/\//.test(url) ? url : BASE_URL + url;
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push({url, method: init.method || "GET", body});
    if (url.includes("/events")) return {ok: true, body: {getReader: () => ({read: () => new Promise(() => {})})}};
    const res = await fetch(fullUrl, {method: init.method || "GET", headers: init.headers, body: init.body, signal: init.signal});
    const text = await res.text();
    return {ok: res.ok, status: res.status, json: async () => JSON.parse(text)};
  }
};
bootFullPage();
for (let i = 0; i < 8; i++) await wait();
const hook = window.__coopMobileRoutingHook;
const denyOk = await hook.approveTurn({project_id: PROJECT_ID, turn_id: TURNS.deny.turn_id, action: "deny", approval_digest: TURNS.deny.approval_digest});
const denyStale = await hook.approveTurn({project_id: PROJECT_ID, turn_id: TURNS.deny.turn_id, action: "allow_once", approval_digest: TURNS.deny.approval_digest});
const onceOk = await hook.approveTurn({project_id: PROJECT_ID, turn_id: TURNS.once.turn_id, action: "allow_once", approval_digest: TURNS.once.approval_digest});
const sessOk = await hook.approveTurn({project_id: PROJECT_ID, turn_id: TURNS.sess.turn_id, action: "allow_session", approval_digest: TURNS.sess.approval_digest});
const badDigest = await hook.approveTurn({project_id: PROJECT_ID, turn_id: TURNS.bad.turn_id, action: "allow_once", approval_digest: "0".repeat(64)});
const badDigestRepeat = await hook.approveTurn({project_id: PROJECT_ID, turn_id: TURNS.bad.turn_id, action: "allow_once", approval_digest: "0".repeat(64)});
const meta = document.querySelector('meta[name="coop-session-token"]');
if (meta) meta.content = "";
window.localStorage.setItem("synodx_device_token", OPERATOR_TOKEN);
const opForbidden = await hook.approveTurn({project_id: PROJECT_ID, turn_id: TURNS.bad.turn_id, action: "allow_once", approval_digest: TURNS.bad.approval_digest});
const approveCalls = calls.filter(c => c.url.includes("/scheduler/approve"));
console.log(JSON.stringify({denyOk, denyStale, onceOk, sessOk, badDigest, badDigestRepeat, opForbidden, approveBodies: approveCalls.map(c => c.body)}));
"""

# ---- v1.2 冻结契约新增回归场景（MC-R1-01 / MC-R1-02 / MC-R1-05 / MC-ADV-03） ----

_MC_R1_IDENTITY_RECOVERY_JS = r"""
let actorNow = "owner", actorVerifiable = true, routeStatus = 200;
handle = (url, id, body) => {
  const pid = id || "A";
  const act = actorNow === "unverifiable" ? {actor_id: "", actor_verifiable: false} : {actor_id: actorNow, actor_verifiable: actorVerifiable};
  if (url.includes("/scheduler/routing")) {
    if (routeStatus !== 200) return response({error: "routing_unavailable"}, routeStatus);
    return response({ok: true, projects, project_id: pid, project_sha256: "1".repeat(64), scheduler_routing: sr("approval_gated"), executor_inspection: {available_pools: ["pool-" + pid], executors: []}, ...act});
  }
  if (url.includes("/turns")) return response({ok: true, project_id: pid, turns: [], pending_approvals: [], total_turns: 0, has_more: false, key_lookup: {}, has_unreadable_turns: false, ...act});
  return null;
};
const settle = async (n = 5) => { for (let i = 0; i < n; i++) await wait(); };
const recTurn = (tid, prompt) => ({turn_id: tid, project_id: "A", created_actor_id: "owner", status: "failed", error_code: "approval_expired", prompt, mode: "work", route: "approval_gated", approval_required: true, requested_pool: "__follow_default__"});
const arm = async (tid, prompt) => {
  actorNow = "owner"; actorVerifiable = true; routeStatus = 200;
  await window.__coopMobileRoutingHook.refresh("A"); await settle(2);
  window.__coopMobileRoutingHook.dropRecoveries("A");
  window.__coopMobileRoutingHook.syncTurns([recTurn(tid, prompt)], {project_id: "A", actor_id: "owner", actor_unverifiable: false, fresh: true, complete: true}); await settle(2);
};
const draftHasOld = () => { try { return JSON.stringify(JSON.parse(store.get("coop_project_drafts_v2") || "{}")).includes('"old"'); } catch { return false; } };
const successShown = () => /已回填|恢复成功/.test($("mob-route-status").textContent);
bootFullPage(); await settle(6);
const hook = window.__coopMobileRoutingHook, out = {};
// 反例 1：恢复触发的路由刷新返回新操作者 new-user，必须中止且零回填
await arm("t-switch", "old"); actorNow = "new-user";
$("mob-route-recover").click(); await settle(5);
out.switch = [$("voice-blurt-input").value !== "old", !draftHasOld(), !successShown()];
// 反例 2：路由刷新返回 actor_verifiable:false，必须中止且零回填
await arm("t-unverifiable", "old"); actorVerifiable = false;
$("mob-route-recover").click(); await settle(5);
out.unverifiable = [$("voice-blurt-input").value !== "old", !draftHasOld(), !successShown()];
// 反例 3：核验接口不可核实（fail-closed，与「未提供」同分支），立即中止且零回填
await arm("t-noverify", "old"); hook.notifySyncFailed("A");
$("mob-route-recover")?.click(); await settle(5);
out.noVerify = [!$("mob-route-recover") && $("voice-blurt-input").value !== "old", !draftHasOld(), !successShown()];
// 正例：同项目、同已核实 owner、可信 2xx 路由，显式恢复成功回填
await arm("t-ok", "old"); $("mob-route-recover").click(); await settle(5);
out.positive = [$("voice-blurt-input").value, draftHasOld(), successShown()];
// 正例续：已手输的新草稿不得被显式恢复覆盖
await arm("t-keep", "old"); $("voice-blurt-input").value = "fresh-draft"; $("voice-blurt-input").emit("input");
$("mob-route-recover").click(); await settle(5);
out.kept = $("voice-blurt-input").value;
console.log(JSON.stringify(out));
"""

_MC_R1_02_EMPTY_INPUT_ZERO_EFFECT_JS = r"""
const sig = JSON.stringify(["A", "__unknown_route__", "work", "__follow_default__", "wal-secret"]);
const v1 = JSON.stringify({A: {key: "wal-key", bodySig: sig, rev: REV_A, prompt: "wal-secret", mode: "work"}});
const v2 = JSON.stringify({[sig]: {ver: 1, project_id: "A", key: "wal-key", bodySig: sig, rev: REV_A, prompt: "wal-secret", mode: "work", route: "", pool: "__follow_default__"}});
store.set("coop_project_drafts_v2", "{}");
store.set("coop_pending_tx_v1", v1);
store.set("coop_pending_tx_v2", v2);
store.set("coop_tx_recovery_wal_v1", JSON.stringify({ver: 1, project_id: "A", label: "v1-to-v2", rawV2: v2, rawV1: v1}));
handle = (url, id) => {
  const pid = id || "A";
  if (url.includes("/scheduler/routing")) return response({ok: true, actor_id: "owner", actor_verifiable: true, projects, project_id: pid, project_sha256: "1".repeat(64), scheduler_routing: sr("approval_gated"), executor_inspection: {available_pools: ["pool-" + pid], executors: []}});
  if (url.includes("/turns")) return response({ok: true, project_id: pid, actor_id: "owner", actor_verifiable: true, turns: [], pending_approvals: [], total_turns: 0, has_more: false, key_lookup: {}, has_unreadable_turns: false});
  return null;
};
const settle = async (n = 5) => { for (let i = 0; i < n; i++) await wait(); };
bootFullPage(); await settle(8);
// 页面初始化完成后才重置所有计数器，隔离空输入只读预检的副作用
const storage = window.sessionStorage, origSet = storage.setItem, origRemove = storage.removeItem;
let setCount = 0, removeCount = 0, keyCount = 0;
storage.setItem = function (k, v) { setCount++; return origSet.call(this, k, v); };
storage.removeItem = function (k) { removeCount++; return origRemove.call(this, k); };
const origUuid = window.crypto.randomUUID;
window.crypto.randomUUID = () => { keyCount++; return origUuid(); };
const postCount = () => calls.filter(c => c.url.includes("/scheduler/dispatch")).length;
const postsBefore = postCount();
$("voice-blurt-input").value = "";
$("btn-voice-submit-help").click(); await settle(3);
console.log(JSON.stringify({set: setCount, remove: removeCount, keys: keyCount, posts: postCount() - postsBefore, hint: $("mob-route-status").textContent}));
"""

_MC_R1_05_ROUTE_FAILURE_REBUILD_JS = r"""
let routeStatus = 200;
const sameTurn = {turn_id: "t-r15", project_id: "A", created_actor_id: "owner", status: "failed", error_code: "approval_expired", prompt: "old", mode: "work", route: "approval_gated", approval_required: true, requested_pool: "__follow_default__"};
handle = (url, id, body) => {
  const pid = id || "A";
  if (url.includes("/scheduler/routing")) {
    if (routeStatus !== 200) return response({error: "service_unavailable"}, routeStatus);
    return response({ok: true, projects, project_id: pid, project_sha256: "1".repeat(64), scheduler_routing: sr("approval_gated"), executor_inspection: {available_pools: ["pool-" + pid], executors: []}, actor_id: "owner", actor_verifiable: true});
  }
  if (url.includes("/turns")) return response({ok: true, project_id: pid, actor_id: "owner", actor_verifiable: true, turns: [], pending_approvals: [], total_turns: 0, has_more: false, key_lookup: {}, has_unreadable_turns: false});
  return null;
};
const settle = async (n = 5) => { for (let i = 0; i < n; i++) await wait(); };
bootFullPage(); await settle(6);
const hook = window.__coopMobileRoutingHook, btn = () => $("mob-route-recover"), out = {};
hook.syncTurns([sameTurn]); await settle(2);
out.initial = [!btn().hidden, btn().disabled === false, /重新发起审批/.test(btn().textContent)];
routeStatus = 503; await hook.refresh("A"); await settle(3);
out.disabled = [btn().disabled === true, /恢复不可用/.test(btn().textContent)];
$("voice-blurt-input").value = "typed-during-outage"; btn().click(); await settle(3);
out.outageDraft = $("voice-blurt-input").value;
routeStatus = 200; await hook.refresh("A"); await settle(3);
hook.syncTurns([sameTurn]); await settle(2);
out.rebuilt = [!btn().hidden, btn().disabled === false, /重新发起审批/.test(btn().textContent)];
$("voice-blurt-input").value = ""; btn().click(); await settle(4);
out.success = [$("voice-blurt-input").value, /已回填|恢复成功/.test($("mob-route-status").textContent)];
hook.dropRecoveries("A"); hook.syncTurns([sameTurn]); await settle(2);
$("voice-blurt-input").value = "new-draft"; $("voice-blurt-input").emit("input");
btn().click(); await settle(4);
out.kept = $("voice-blurt-input").value;
console.log(JSON.stringify(out));
"""

_MC_ADV_03_OLD_DIGEST_ZERO_RESEND_JS = r"""
let approveMode = "504", digest = "dg-old", turnsUp = 0;
handle = (url, id, body) => {
  const pid = id || "A";
  if (url.includes("/scheduler/routing")) return response({ok: true, projects, project_id: pid, project_sha256: "1".repeat(64), scheduler_routing: sr("approval_gated"), executor_inspection: {available_pools: ["pool-" + pid], executors: []}, actor_id: "owner", actor_verifiable: true});
  if (url.includes("/turns")) {
    const t = {turn_id: "t-m03", project_id: "A", status: "awaiting_approval", approval_digest: digest, created_actor_id: "owner", actor_id: "owner", prompt: "review", mode: "ask", route: "approval_gated", approval_required: true};
    return response({ok: true, project_id: pid, actor_id: "owner", actor_verifiable: true, turns: [t], pending_approvals: [t], total_turns: 1, has_more: false, key_lookup: {}, has_unreadable_turns: false});
  }
  if (url.includes("/scheduler/approve")) {
    if (approveMode === "504") return response({error: "gateway_timeout"}, 504);
    if (approveMode === "409") return response({error: "approval_digest_mismatch"}, 409);
    if (approveMode === "network") return Promise.reject(new Error("offline"));
    const turn = {turn_id: body.turn_id, project_id: body.project_id, approval_digest: body.approval_digest, approval_action: body.action, status: body.action === "deny" ? "cancelled" : "queued"};
    if (body.action === "allow_session") turn.session_grant_id = "sgr-0123456789abcdef";
    return response({ok: true, turn});
  }
  return null;
};
const settle = async (n = 3) => { for (let i = 0; i < n; i++) await wait(); };
bootFullPage(); window.addEventListener("coop:turns-updated", () => turnsUp++); await settle(4);
const hook = window.__coopMobileRoutingHook;
const posts = () => calls.filter(c => c.url.includes("/scheduler/approve")).map(c => c.body), resends = [];
for (const [i, m] of ["504", "409", "network"].entries()) {
  approveMode = m; digest = "dg-old-" + m;
  window.dispatchEvent(new CustomEvent("coop:turns-updated")); await settle(2);
  const c0 = posts().length;
  const first = await hook.approveTurn({project_id: "A", turn_id: "t-m03-" + i, action: "allow_once", approval_digest: digest});
  const c1 = posts().length;
  for (const act of ["allow_once", "allow_session", "deny"]) {
    assert.equal(await hook.approveTurn({project_id: "A", turn_id: "t-m03-" + i, action: act, approval_digest: digest}), false);
  }
  const c2 = posts().length;
  resends.push([first, c1 - c0, c2 - c1]);
}
approveMode = "ok"; digest = "dg-fresh";
window.dispatchEvent(new CustomEvent("coop:turns-updated")); await settle(2);
await hook.refresh("A"); await settle(2);
const c3 = posts().length;
const fresh = await hook.approveTurn({project_id: "A", turn_id: "t-m03-fresh", action: "allow_once", approval_digest: "dg-fresh"});
console.log(JSON.stringify({resends, fresh, freshCount: posts().length - c3, freshBody: posts().at(-1)}));
"""


class MobileIntakeHookContractTests(unittest.TestCase):
    def _git(self, root: Path, *args: str) -> None:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "mhook",
            "GIT_AUTHOR_EMAIL": "m@e",
            "GIT_COMMITTER_NAME": "mhook",
            "GIT_COMMITTER_EMAIL": "m@e",
        }
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=env)

    def _http_req(self, base: str, path: str, body=None, token=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["X-Synodx-Session-Token"] = token
        req = Request(base + path, data=data, headers=headers, method="POST" if data else "GET")
        try:
            with urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _run_real_http_js(self, base_url: str, project_id: str, turns: dict, operator_token: str) -> dict:
        full_html = render_dashboard_html(SESSION, project_id)
        script = re.search(r"<script>(.*)</script>", full_html, re.S)[1]
        markup = re.sub(r"<script>[\s\S]*?</script>", "", re.sub(r"<style>[\s\S]*?</style>", "", full_html))
        preamble = (
            f"const PAGE_HTML={json.dumps(markup)}, PAGE_SCRIPT={json.dumps(script)},\n"
            f"BASE_URL={json.dumps(base_url)}, PROJECT_ID={json.dumps(project_id)},\n"
            f"TURNS={json.dumps(turns)}, OPERATOR_TOKEN={json.dumps(operator_token)};\n"
        )
        code = f"{preamble}{_HARNESS}\n(async()=>{{{_REAL_HTTP_RUNNER_JS}}})().catch(e=>{{console.error(e);process.exitCode=1;}});"
        res = subprocess.run(["node", "-"], input=code, text=True, encoding="utf-8", capture_output=True, timeout=25)
        if res.returncode:
            raise AssertionError(res.stderr or res.stdout)
        return json.loads(res.stdout.strip())

    def test_single_approve_turn_definition_and_allow_session_grant_validation(self):
        js = get_mobile_ergonomics_client_js()
        self.assertEqual(js.count("hook.approveTurn ="), 1)
        out = json.loads(_run_full(_APPROVE_CONTRACT_JS))
        self.assertTrue(out["ok"])

    def test_m03_409_and_disconnect_block_stale_digest_resend_without_switching_action(self):
        out = json.loads(_run_full(_STALE_409_AND_DISCONNECT_JS))
        self.assertEqual(out["posts"], 3)

    def test_m04_fullpage_identity_isolation_for_draft_attachment_preview_recovery_logout_and_async(self):
        out = json.loads(_run_full(_IDENTITY_ISOLATION_JS))
        self.assertTrue(out["ok"])

    def test_m04_conflicting_actor_sources_clear_on_real_actor_change_without_erasing_same_poll(self):
        out = json.loads(_run_full(_CONFLICTING_SOURCES_IDENTITY_JS))
        self.assertTrue(out["ok"])

    def test_background_b_sync_failure_keeps_a_input_and_route_confirmation(self):
        out = json.loads(_run_full(_BACKGROUND_SYNC_AND_CONFIRM_JS))
        self.assertTrue(out["ok"])
        self.assertEqual(out["posts"], 1)

    def test_disconnect_refresh_same_awaiting_digest_blocks_resend_and_action_change(self):
        out = json.loads(_run_full(_DISCONNECT_REFRESH_JS))
        self.assertTrue(out["ok"])
        self.assertEqual(out["posts"], 2)

    def test_own_pending_record_restores_without_ownerless_or_cross_actor_echo(self):
        out = json.loads(_run_full(_OWN_PENDING_RECOVERY_JS))
        self.assertTrue(out["ok"])

    def test_isolated_real_http_approval_allow_once_allow_session_deny_and_409_with_real_js(self):
        with tempfile.TemporaryDirectory(prefix="mhook-http-") as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            self._git(root, "init", "-q")
            (root / "README.md").write_text("# mhook\n", encoding="utf-8")
            cfg = root / "coordination" / "project-config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({
                "schema": "project-coop-config/1",
                "mode": "active",
                "enforce_pool_gates": False,
                "default_pool_enabled": True,
                "scheduler_routing": {"default_route": "approval_gated", "default_preferred_pool": "pool-a"},
            }), encoding="utf-8")
            ex_dir = root / ".git" / "synodx"
            ex_dir.mkdir(parents=True, exist_ok=True)
            (ex_dir / "turn-executors.json").write_text(json.dumps([EXECUTOR]), encoding="utf-8")
            registry = Path(tmp) / "registry.json"
            register_onboarded_project("mhook-proj", root, cfg, "active", 0, registry_path=registry)
            self._git(root, "add", ".")
            self._git(root, "commit", "-qm", "init")
            server, _tok = make_dashboard_server(
                root, port=0, session_token=SESSION, device_ledger_path=default_device_ledger_path(root),
                enable_device_pairing=True, secure_transport=True, registry_path=registry,
                global_config_path=Path(tmp) / "global.json",
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                st, rt = self._http_req(base, "/api/v1/scheduler/routing", token=SESSION)
                self.assertEqual(st, 200)
                live = rt["projects"][0]["live_revision"]
                turns = {}
                for name in ("deny", "once", "sess", "bad"):
                    body = {"project_id": "mhook-proj", "prompt": f"p-{name}", "route": "approval_gated",
                            "mode": "work", "idempotency_key": f"ik-{name}", "expected_revision": live}
                    st, res = self._http_req(base, "/api/v1/scheduler/dispatch", body, SESSION)
                    self.assertEqual(st, 200)
                    turns[name] = res["turn"]
                    self.assertEqual(turns[name]["status"], "awaiting_approval")
                st, ch = self._http_req(base, "/api/v1/pair/challenge", {"role": "operator", "ttl_sec": 60}, SESSION)
                self.assertEqual(st, 200)
                st, paired = self._http_req(base, "/api/v1/pair/complete", {
                    "challenge_id": ch["challenge_id"], "one_time_code": ch["one_time_code"], "device_label": "op"})
                self.assertEqual(st, 200)
                out = self._run_real_http_js(base, "mhook-proj", turns, paired["device_token"])
                self.assertEqual(
                    (out["denyOk"], out["denyStale"], out["onceOk"], out["sessOk"],
                     out["badDigest"], out["badDigestRepeat"], out["opForbidden"]),
                    (True, False, True, True, False, False, False),
                )
                for req_body in out["approveBodies"]:
                    self.assertEqual(sorted(req_body.keys()), ["action", "approval_digest", "project_id", "turn_id"])
                # Stale bad-digest repeat must not send a second HTTP request
                bad_calls = [b for b in out["approveBodies"] if b["turn_id"] == turns["bad"]["turn_id"] and b["approval_digest"] == "0" * 64]
                self.assertEqual(len(bad_calls), 1)
                denied = get_task_turn(root, turns["deny"]["turn_id"])
                once = get_task_turn(root, turns["once"]["turn_id"])
                sess = get_task_turn(root, turns["sess"]["turn_id"])
                self.assertEqual((denied["status"], denied["error_code"]), ("cancelled", "approval_denied"))
                self.assertEqual((once["status"], once["approval_action"]), ("queued", "allow_once"))
                self.assertEqual((sess["status"], sess["approval_action"]), ("queued", "allow_session"))
                self.assertRegex(sess["session_grant_id"], r"^sgr-[0-9a-f]{16}$")
            finally:
                server.coop_state["task_bridge"].stop(timeout_sec=3)
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_mc_r1_01_recovery_fail_closed_on_identity_change_unverifiable_and_same_actor_positive(self):
        """MC-R1-01：切人/不可核实/缺失核验接口三反例零回填，同身份可信路由正例成功且不覆盖新草稿。"""
        out = json.loads(_run_full(_MC_R1_IDENTITY_RECOVERY_JS))
        for case in ("switch", "unverifiable", "noVerify"):
            self.assertEqual(out[case], [True, True, True], case)
        self.assertEqual(out["positive"], ["old", True, True])
        self.assertEqual(out["kept"], "fresh-draft")

    def test_mc_r1_02_empty_input_preview_is_readonly_under_wal_migration_prestate(self):
        """MC-R1-02：预置触发旧 hydrateTxs 写入的 WAL/迁移态下空输入四项零计数并显示清理提示。"""
        out = json.loads(_run_full(_MC_R1_02_EMPTY_INPUT_ZERO_EFFECT_JS))
        self.assertEqual((out["set"], out["remove"], out["keys"], out["posts"]), (0, 0, 0, 0))
        self.assertRegex(out["hint"], r"未决事务|损坏|回滚|清理|放弃")

    def test_mc_r1_05_routing_503_disables_then_trusted_rebuild_restores_recovery(self):
        """MC-R1-05：503 禁用恢复（恢复不可用、零回填）→ 可信路由 + 同身份回合重建并恢复可用。"""
        out = json.loads(_run_full(_MC_R1_05_ROUTE_FAILURE_REBUILD_JS))
        self.assertEqual(out["initial"], [True, True, True])
        self.assertEqual(out["disabled"], [True, True])
        self.assertEqual(out["outageDraft"], "typed-during-outage")
        self.assertEqual(out["rebuilt"], [True, True, True])
        self.assertEqual(out["success"], ["old", True])
        self.assertEqual(out["kept"], "new-draft")

    def test_mc_adv_03_old_approval_digest_cross_action_resend_is_quantified_zero(self):
        """MC-ADV-03：504/409/断连后旧摘要跨 allow_once/allow_session/deny 重发计数为 0，新摘要为 1。"""
        out = json.loads(_run_full(_MC_ADV_03_OLD_DIGEST_ZERO_RESEND_JS))
        for resend in out["resends"]:
            first, first_count, resend_count = resend
            self.assertFalse(first)
            self.assertEqual(first_count, 1)
            self.assertEqual(resend_count, 0)
        self.assertTrue(out["fresh"])
        self.assertEqual(out["freshCount"], 1)
        self.assertEqual(out["freshBody"]["approval_digest"], "dg-fresh")


if __name__ == "__main__":
    unittest.main()
