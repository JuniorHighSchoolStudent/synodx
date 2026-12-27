"""Unit tests for Layer 6 Scheduler App Control and Plugins/Import/GC UI modules."""

import ast
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from synodx.dashboard_plugins_ui import (
    get_plugins_and_import_client_js,
    get_plugins_ui_css,
    render_bootstrap_eval_card_html,
    render_gc_and_cost_card_html,
    render_plugins_and_import_html,
    render_plugins_card_html,
    render_remote_import_card_html,
)
from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_scheduler_app_ui import (
    get_scheduler_app_client_js,
    render_scheduler_app_card_html,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_MODULE_PATHS = [
    REPO_ROOT / "synodx" / "dashboard_client_core_js.py",
    REPO_ROOT / "synodx" / "dashboard_scheduler_app_ui.py",
    REPO_ROOT / "synodx" / "dashboard_plugins_ui.py",
]
TEST_FILE_PATH = Path(__file__).resolve()
_NODE = shutil.which("node")
_ALLOWED_VARS = frozenset({
    "--surface", "--surface-subtle", "--ink", "--muted", "--border",
    "--status-ok", "--status-ok-bg", "--status-warn", "--status-warn-bg",
    "--status-err", "--status-err-bg", "--accent-soft", "--accent",
})

_REAL_SCHED_APP = {
    "schema": "scheduler-app-status/1",
    "project_id": "proj-A",
    "viewer_redacted": False,
    "scheduler_hub": {
        "running": True, "project_mode": "active", "active_turn_id": "turn-9",
        "queued_turns": 2, "in_flight_attempts": 3,
    },
    "effective_routing": {
        "default_preferred_pool": "pool-x",
        "pool_preferred_models": {"pool-a": ["m1"]},
    },
    "lease": {"state": "active_verified", "enabled": True},
    "scheduler_role_binding": {
        "configured": True, "status_label": "仅配置保存 · 运行时未接入",
        "bound_value": {"pool": "pool-a"},
    },
    "executor_inspection": {
        "configured": True, "ready_count": 2, "blocked_pools": ["blocked-pool"],
        "executors": [{
            "pool": "pool-a", "resolved_model": "model-a",
            "pool_gate_allowed": True, "command_ready": True,
        }],
    },
}
_REAL_SCHED_SNAP = {
    "config_view": {"project_sha256": "sha-1"},
    "mobile_sync": {"dispatch_state": "snapshot-state"},
}
_REAL_SCHED_INBOX = {
    "project_id": "proj-A", "inbox_revision": 7, "dispatch_state": "paused",
}

_NODE_HARNESS = r"""
const __els = {};
function __makeEl(id) {
  const el = {
    id: id || "", _html: "", _text: "", style: {}, attributes: {}, listeners: {},
    hidden: false, disabled: false, checked: false, value: "", className: "",
    classList: {
      add: function () {}, remove: function () {},
      toggle: function () {}, contains: function () { return false; }
    },
    setAttribute: function (k, v) { this.attributes[k] = String(v); },
    getAttribute: function (k) {
      return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null;
    },
    addEventListener: function (type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    appendChild: function () {}, remove: function () {}, click: function () {},
    querySelectorAll: function () { return []; }, closest: function () { return null; },
    contains: function () { return true; }
  };
  Object.defineProperty(el, "innerHTML", {
    get: function () { return this._html; },
    set: function (v) { this._html = String(v); this._text = ""; }
  });
  Object.defineProperty(el, "textContent", {
    get: function () { return this._text; },
    set: function (v) { this._text = String(v); this._html = ""; }
  });
  return el;
}
function __el(id) {
  if (!__els[id]) { __els[id] = __makeEl(id); }
  return __els[id];
}
function __read(id) {
  const el = __el(id);
  return el._text || el.innerHTML;
}
function __clearEls() {
  Object.keys(__els).forEach(function (key) { delete __els[key]; });
}
function __jsonResponse(payload, status) {
  const code = status || 200;
  return {
    ok: code >= 200 && code < 300,
    status: code,
    headers: { get: function (name) { return name === "ETag" ? "etag-1" : null; } },
    text: function () { return Promise.resolve(JSON.stringify(payload)); },
    json: function () { return Promise.resolve(payload); }
  };
}
global.__META = "";
global.__STORAGE = {};
global.window = global;
global.document = {
  readyState: "complete", cookie: "",
  getElementById: function (id) { return __el(id); },
  querySelector: function (sel) {
    return sel && sel.indexOf("meta") === 0 ? { content: global.__META } : null;
  },
  querySelectorAll: function () { return []; }, addEventListener: function () {},
  createElement: function (tag) { return __makeEl(tag); },
  body: { appendChild: function () {}, removeChild: function () {} }
};
global.localStorage = {
  getItem: function (key) {
    return Object.prototype.hasOwnProperty.call(global.__STORAGE, key) ? global.__STORAGE[key] : null;
  },
  setItem: function () {}
};
global.sessionStorage = {
  getItem: function () { return null; }, setItem: function () {}
};
global.addEventListener = function () {};
"""

_SCHED_DTO_SCENARIO = r"""
const APP = __APP__;
const SNAP = __SNAP__;
const INBOX = __INBOX__;
(async function () {
  try {
    __META = "sess-meta";
    __STORAGE = { synodx_device_token: "dev-tok", coop_session_token: "stale-store" };
    const calls = [];
    const byPath = {
      "/api/v1/scheduler/app": APP, "/api/v1/snapshot": SNAP, "/api/v1/inbox": INBOX
    };
    global.fetch = function (url, opts) {
      calls.push({ url: String(url), opts: opts || {} });
      const key = String(url).split("?")[0];
      return Promise.resolve(__jsonResponse(byPath[key] || {}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    console.log(JSON.stringify([{
      calls: calls.map(c => ({
        url: c.url, method: c.opts.method || "GET", headers: c.opts.headers || {}
      })),
      hubRunning: __read("sched-app-hub-running"),
      projectMode: __read("sched-app-project-mode"),
      activeTurn: __read("sched-app-active-turn"),
      queued: __read("sched-app-queued-turns"),
      inflight: __read("sched-app-inflight-attempts"),
      dispatch: __read("sched-app-dispatch-state"),
      defaultPool: __read("sched-app-default-pool-display"),
      poolModels: __read("sched-app-pool-models-display"),
      poolModelsProjection: __el("sched-app-pool-models").value,
      routingVersion: __read("sched-app-routing-version"),
      lease: __read("sched-app-lease-badge"),
      ready: __read("sched-app-executors-ready"),
      blocked: __read("sched-app-executors-blocked"),
      executors: __read("sched-app-executor-list"),
      binding: __read("sched-app-binding-value"),
      feedback: __read("sched-app-feedback")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_VIEWER_SCENARIO = r"""
const CASES = __CASES__;
(async function () {
  try {
    const results = [];
    for (let i = 0; i < CASES.length; i++) {
      __clearEls();
      const appPayload = CASES[i];
      const calls = [];
      global.fetch = function (url, opts) {
        const u = String(url);
        const o = opts || {};
        calls.push({ url: u, method: o.method || "GET", opts: o });
        const key = u.split("?")[0];
        let payload = {};
        if (key === "/api/v1/scheduler/app") { payload = appPayload; }
        else if (key === "/api/v1/snapshot") { payload = { config_view: { project_sha256: "sha-v" } }; }
        else if (key === "/api/v1/inbox") { payload = { inbox_revision: 3, dispatch_state: "active" }; }
        return Promise.resolve(__jsonResponse(payload));
      };
      await window.__coopSchedulerAppUI.reload("proj-A");
      const ids = [
        "sched-app-pause-btn", "sched-app-resume-btn", "sched-app-save-routing",
        "sched-app-default-pool"
      ];
      const disabled = ids.map(id => Boolean(__el(id).disabled));
      __el("sched-app-default-pool").value = "pool-x";
      const beforeWrites = calls.filter(c => c.method !== "GET").length;
      await window.__coopSchedulerAppUI.sendProjectMode("paused");
      await window.__coopSchedulerAppUI.sendProjectMode("active");
      await window.__coopSchedulerAppUI.saveRouting();
      const afterWrites = calls.filter(c => c.method !== "GET").length;
      results.push({
        disabled: disabled,
        newWrites: afterWrites - beforeWrites,
        viewerNoteHidden: Boolean(__el("sched-app-viewer-note").hidden),
        feedback: __read("sched-app-feedback")
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_MULTI_PROJECT_SCENARIO = r"""
const APPS = __APPS__;
const SNAPS = __SNAPS__;
(async function () {
  try {
    let applyCount = 0;
    const calls = [];
    global.fetch = function (url, opts) {
      const u = String(url);
      const o = opts || {};
      const body = o.body ? JSON.parse(o.body) : null;
      calls.push({ url: u, method: o.method || "GET", headers: o.headers || {}, body: body });
      const key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      if (key === "/api/v1/intents") { return Promise.resolve(__jsonResponse({ ok: true })); }
      if (key === "/api/v1/config/apply") {
        applyCount += 1;
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-applied-" + applyCount }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ inbox_revision: 5, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse(SNAPS[pid] || {}));
      }
      if (key === "/api/v1/scheduler/app") {
        if (!APPS[pid]) { return Promise.resolve(__jsonResponse({ error: "down" }, 500)); }
        return Promise.resolve(__jsonResponse(APPS[pid]));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    calls.length = 0;
    __el("project-switcher").value = "proj-B";
    await window.__coopSchedulerAppUI.sendProjectMode("paused");
    await window.__coopSchedulerAppUI.sendProjectMode("active");
    __el("sched-app-default-pool").value = "pool-z";
    await window.__coopSchedulerAppUI.saveRouting();
    const refusedWrites = calls.filter(c => c.method !== "GET");
    const refusedFeedback = __read("sched-app-feedback");
    calls.length = 0;
    await window.__coopSchedulerAppUI.reload("proj-B");
    const loadedPool = __read("sched-app-default-pool-display");
    const modelsProjection = __el("sched-app-pool-models").value;
    await window.__coopSchedulerAppUI.sendProjectMode("paused");
    await window.__coopSchedulerAppUI.sendProjectMode("active");
    __el("sched-app-default-pool").value = "pool-b2";
    await window.__coopSchedulerAppUI.saveRouting();
    const writes = calls.filter(c => c.method !== "GET");
    const inboxGets = calls.filter(c => c.method === "GET" && c.url.indexOf("/api/v1/inbox") === 0);
    console.log(JSON.stringify([{
      refusedWrites: refusedWrites,
      refusedFeedback: refusedFeedback,
      loadedPool: loadedPool,
      modelsProjection: modelsProjection,
      writes: writes,
      inboxGets: inboxGets
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_FEEDBACK_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    let applyStatus = 200;
    global.fetch = function (url, opts) {
      const key = String(url).split("?")[0];
      if (key === "/api/v1/config/apply") {
        if (applyStatus === 409) {
          return Promise.resolve(__jsonResponse({ error: "conflict" }, 409));
        }
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-2" }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ inbox_revision: 5, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ config_view: { project_sha256: "sha-1" } }));
      }
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(APP));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-z";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const successFeedback = __read("sched-app-feedback");
    applyStatus = 409;
    await window.__coopSchedulerAppUI.saveRouting();
    const conflictFeedback = __read("sched-app-feedback");
    console.log(JSON.stringify([{
      successFeedback: successFeedback,
      conflictFeedback: conflictFeedback
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_REQSEQ_SCENARIO = r"""
(async function () {
  try {
    let pending = [];
    global.fetch = function (url) {
      return new Promise(function (resolve) { pending.push({ url: String(url), resolve: resolve }); });
    };
    const pA = window.__coopSchedulerAppUI.reload("proj-A");
    await new Promise(function (resolve) { setTimeout(resolve, 0); });
    const pB = window.__coopSchedulerAppUI.reload("proj-B");
    await new Promise(function (resolve) { setTimeout(resolve, 0); });
    function resolveFor(pid) {
      const mine = pending.filter(c => c.url.indexOf("project=" + pid) !== -1);
      pending = pending.filter(c => c.url.indexOf("project=" + pid) === -1);
      mine.forEach(function (call) {
        const key = call.url.split("?")[0];
        let payload = {};
        if (key === "/api/v1/scheduler/app") {
          payload = {
            viewer_redacted: false, project_id: pid,
            scheduler_hub: { running: true, project_mode: "active", active_turn_id: "turn-" + pid }
          };
        } else if (key === "/api/v1/snapshot") {
          payload = { config_view: { project_sha256: "sha-" + pid } };
        } else if (key === "/api/v1/inbox") {
          payload = { inbox_revision: 1, dispatch_state: "dispatch-" + pid };
        }
        call.resolve(__jsonResponse(payload));
      });
    }
    resolveFor("proj-B");
    await pB;
    const afterB = {
      turn: __read("sched-app-active-turn"), version: __read("sched-app-routing-version"),
      dispatch: __read("sched-app-dispatch-state")
    };
    resolveFor("proj-A");
    await pA;
    await new Promise(function (resolve) { setTimeout(resolve, 10); });
    console.log(JSON.stringify([{
      afterB: afterB,
      final: {
        turn: __read("sched-app-active-turn"), version: __read("sched-app-routing-version"),
        dispatch: __read("sched-app-dispatch-state"), feedback: __read("sched-app-feedback")
      }
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_CORE_SCENARIO = r"""
(async function () {
  try {
    let seen = {};
    global.fetch = function (url, opts) {
      seen = (opts && opts.headers) || {};
      const key = String(url).split("?")[0];
      let payload = {};
      if (key === "/api/v1/scheduler/app") {
        payload = { viewer_redacted: false, scheduler_hub: { running: true, project_mode: "active" } };
      }
      return Promise.resolve(__jsonResponse(payload));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    console.log(JSON.stringify([{ headers: seen }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_SHELL_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    let applyCount = 0;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const body = o.body ? JSON.parse(o.body) : null;
      calls.push({ url: u, method: o.method || "GET", body: body });
      if (key === "/api/v1/scheduler/app") {
        const pid = (u.match(/project=([^&]+)/) || [])[1] || "proj-a";
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ inbox_revision: 5, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        const pid = u.indexOf("proj-b") !== -1 ? "proj-b" : "proj-a";
        const sha = pid === "proj-b" ? "sha-lazy" : "sha-snap";
        return Promise.resolve(__jsonResponse({ project_id: pid, config_view: { project_sha256: sha } }));
      }
      if (key === "/api/v1/config/apply") {
        applyCount += 1;
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-after-" + applyCount }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    await window.__coopSchedulerAppUI.reload("proj-a");
    const reloadASnapshots = calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length;
    global.__emit("coop:snapshot-updated", {
      project_id: "proj-a", config_view: { project_sha256: "sha-event" }
    });
    const versionAfterEvent = __read("sched-app-routing-version");
    __el("sched-app-default-pool").value = "pool-z";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const applyA = calls.filter(c => c.url.indexOf("/api/v1/config/apply") === 0)[0];
    const snapshotsThroughSaveA = calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length;
    calls.length = 0;
    await window.__coopSchedulerAppUI.reload("proj-b");
    const reloadBSnapshots = calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length;
    __el("sched-app-default-pool").value = "pool-b";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const applyBIndex = calls.findIndex(c => c.url.indexOf("/api/v1/config/apply") === 0);
    const lazySnapshots = calls.slice(0, applyBIndex < 0 ? calls.length : applyBIndex)
      .filter(c => c.url.indexOf("/api/v1/snapshot") === 0 && c.method === "GET");
    const postSaveBSnapshots = calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0 && c.method === "GET");
    const applyB = calls.filter(c => c.url.indexOf("/api/v1/config/apply") === 0)[0];
    console.log(JSON.stringify([{
      reloadASnapshots: reloadASnapshots,
      snapshotsThroughSaveA: snapshotsThroughSaveA,
      versionAfterEvent: versionAfterEvent,
      applyASha: applyA ? applyA.body.expected_sha256 : null,
      reloadBSnapshots: reloadBSnapshots,
      lazySnapshotCount: lazySnapshots.length,
      postSaveBSnapshotCount: postSaveBSnapshots.length,
      applyBSha: applyB ? applyB.body.expected_sha256 : null
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_SWITCH_FAIL_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      calls.push({ url: u, method: o.method || "GET" });
      if (key === "/api/v1/scheduler/app") {
        if (pid === "proj-B") { return Promise.resolve(__jsonResponse({ error: "down" }, 500)); }
        return Promise.resolve(__jsonResponse(APP));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", config_view: { project_sha256: "sha-a" }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ inbox_revision: 1, dispatch_state: "active" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-edited";
    __el("sched-app-pool-models").value = JSON.stringify({ "pool-a": ["m"] });
    await window.__coopSchedulerAppUI.reload("proj-B");
    calls.length = 0;
    (__el("sched-app-save-routing").listeners.click || []).forEach(function (fn) { fn(); });
    (__el("sched-app-pause-btn").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    const postCalls = calls.filter(c => c.method !== "GET");
    console.log(JSON.stringify([{
      poolValue: __el("sched-app-default-pool").value,
      modelsValue: __el("sched-app-pool-models").value,
      version: __read("sched-app-routing-version"),
      pauseDisabled: Boolean(__el("sched-app-pause-btn").disabled),
      resumeDisabled: Boolean(__el("sched-app-resume-btn").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      postCount: postCalls.length,
      feedback: __read("sched-app-feedback")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_LAZY_SNAPSHOT_503_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      calls.push({
        url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null
      });
      if (key === "/api/v1/scheduler/app") {
        const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ error: "busy" }, 503));
      }
      if (key === "/api/v1/config/apply") {
        return Promise.resolve(__jsonResponse({ applied_sha256: "should-not-apply" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    await window.__coopSchedulerAppUI.reload("proj-503");
    __el("sched-app-default-pool").value = "pool-new";
    __el("sched-app-pool-models").value = "{}";
    calls.length = 0;
    await window.__coopSchedulerAppUI.saveRouting();
    const applyCalls = calls.filter(c => c.url.indexOf("/api/v1/config/apply") === 0);
    const snapCalls = calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0);
    console.log(JSON.stringify([{
      applyCount: applyCalls.length,
      applyBodies: applyCalls.map(c => c.body),
      snapCount: snapCalls.length,
      feedback: __read("sched-app-feedback")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_SHELL_409_FORCE_SNAPSHOT_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    let snapCount = 0;
    let applyCount = 0;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/scheduler/app") {
        const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        snapCount += 1;
        return Promise.resolve(__jsonResponse({
          project_id: "proj-c",
          config_view: { project_sha256: snapCount === 1 ? "sha-old-1" : "sha-new-2" }
        }));
      }
      if (key === "/api/v1/config/apply") {
        applyCount += 1;
        if (applyCount === 1) { return Promise.resolve(__jsonResponse({ error: "conflict" }, 409)); }
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-applied-2" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    await window.__coopSchedulerAppUI.reload("proj-c");
    const reloadSnapCount = snapCount;
    __el("sched-app-default-pool").value = "pool-c";
    __el("sched-app-pool-models").value = "{}";
    calls.length = 0;
    await window.__coopSchedulerAppUI.saveRouting();
    const firstApply = calls.filter(c => c.url.indexOf("/api/v1/config/apply") === 0)[0];
    const snapshotGets = calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0);
    const versionAfter409 = __read("sched-app-routing-version");
    calls.length = 0;
    __el("sched-app-default-pool").value = "pool-c";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const secondApply = calls.filter(c => c.url.indexOf("/api/v1/config/apply") === 0)[0];
    console.log(JSON.stringify([{
      reloadSnapCount: reloadSnapCount,
      firstApplySha: firstApply ? firstApply.body.expected_sha256 : null,
      snapshotGets: snapshotGets.length,
      versionAfter409: versionAfter409,
      secondApplySha: secondApply ? secondApply.body.expected_sha256 : null
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_DIRTY_EVENT_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    let applyCount = 0;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/scheduler/app") {
        const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/config/apply") {
        applyCount += 1;
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-applied-" + applyCount }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    window.__coopLastSnapshot = {
      project_id: "proj-d", config_view: { project_sha256: "sha-1" }
    };
    await window.__coopSchedulerAppUI.reload("proj-d");
    __el("sched-app-default-pool").value = "pool-edit";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    global.__emit("coop:snapshot-updated", {
      project_id: "proj-d", config_view: { project_sha256: "sha-2" }
    });
    const versionAfterEvent = __read("sched-app-routing-version");
    calls.length = 0;
    await window.__coopSchedulerAppUI.saveRouting();
    const applyCall = calls.filter(c => c.url.indexOf("/api/v1/config/apply") === 0)[0];
    console.log(JSON.stringify([{
      versionAfterEvent: versionAfterEvent,
      applySha: applyCall ? applyCall.body.expected_sha256 : null
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_PLUGINS_OPERATOR_GUARD_SCENARIO = r"""
(async function () {
  try {
    const calls = [];
    let failPlugins = false;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/plugins") {
        if (failPlugins) { return Promise.resolve(__jsonResponse({ error: "down" }, 500)); }
        return Promise.resolve(__jsonResponse({
          role: "operator", plugins: [], project_sha256: "sha-op", bootstrap_eval: null
        }));
      }
      if (key === "/api/v1/bootstrap/status") {
        return Promise.resolve(__jsonResponse({ bootstrap_eval: null }));
      }
      if (key === "/api/v1/gc/plan") {
        return Promise.resolve(__jsonResponse({ plan_digest: "digest-op", candidates: [] }));
      }
      if (key === "/api/v1/gc/apply") {
        return Promise.resolve(__jsonResponse({ freed_bytes: 1 }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopPluginsImportUI.reload("proj-op");
    const operatorState = {
      dryRunDisabled: Boolean(__el("btn-gc-dry-run").disabled),
      applyDisabled: Boolean(__el("btn-gc-apply").disabled),
      toggleDisabled: Boolean(__el("btn-toggle-trellis-plugin").disabled),
      inspectDisabled: Boolean(__el("btn-inspect-project").disabled),
      importDisabled: Boolean(__el("btn-import-remote").disabled),
      noteHidden: Boolean(__el("plugins-viewer-note").hidden)
    };
    calls.length = 0;
    (__el("btn-gc-dry-run").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    const planCalls = calls.filter(c => c.url.indexOf("/api/v1/gc/plan") === 0);
    (__el("btn-gc-apply").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    const applyCalls = calls.filter(c => c.url.indexOf("/api/v1/gc/apply") === 0);
    const operatorAfter = {
      planCount: planCalls.length,
      planBody: planCalls.length ? planCalls[0].body : null,
      applyCount: applyCalls.length,
      digest: __read("gc-plan-digest"),
      applyDisabled: Boolean(__el("btn-gc-apply").disabled),
      dryRunDisabled: Boolean(__el("btn-gc-dry-run").disabled)
    };
    failPlugins = true;
    calls.length = 0;
    await window.__coopPluginsImportUI.reload("proj-fail");
    (__el("btn-gc-dry-run").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    const failPlans = calls.filter(c => c.url.indexOf("/api/v1/gc/plan") === 0);
    const failState = {
      dryRunDisabled: Boolean(__el("btn-gc-dry-run").disabled),
      applyDisabled: Boolean(__el("btn-gc-apply").disabled),
      toggleDisabled: Boolean(__el("btn-toggle-trellis-plugin").disabled),
      inspectDisabled: Boolean(__el("btn-inspect-project").disabled),
      importDisabled: Boolean(__el("btn-import-remote").disabled),
      noteHidden: Boolean(__el("plugins-viewer-note").hidden),
      planCount: failPlans.length,
      feedback: __read("gc-feedback")
    };
    console.log(JSON.stringify([{
      operatorState: operatorState, operatorAfter: operatorAfter, failState: failState
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_PLUGINS_ACCESS_SCENARIO = r"""
const CASES = __CASES__;
(async function () {
  try {
    const results = [];
    for (let i = 0; i < CASES.length; i++) {
      __clearEls();
      const payload = CASES[i];
      global.fetch = function () { return Promise.resolve(__jsonResponse(payload)); };
      await window.__coopPluginsImportUI.reload("proj-" + i);
      results.push({
        inspectDisabled: Boolean(__el("btn-inspect-project").disabled),
        toggleDisabled: Boolean(__el("btn-toggle-trellis-plugin").disabled),
        importDisabled: Boolean(__el("btn-import-remote").disabled),
        dryRunDisabled: Boolean(__el("btn-gc-dry-run").disabled),
        noteHidden: Boolean(__el("plugins-viewer-note").hidden)
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_PLUGINS_HEADER_SCENARIO = r"""
(async function () {
  try {
    __META = "meta-sess";
    __STORAGE = { synodx_device_token: "dev-1", coop_session_token: "stale-sess" };
    const seen = [];
    global.fetch = function (url, opts) {
      seen.push({ url: String(url), headers: (opts && opts.headers) || {} });
      return Promise.resolve(__jsonResponse({
        role: "owner", plugins: [], project_sha256: null, bootstrap_eval: null
      }));
    };
    await window.__coopPluginsImportUI.reload("proj-A");
    console.log(JSON.stringify([{ seen: seen }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_PLUGINS_PRIOR_GC_SCENARIO = r"""
const CASES = __CASES__;
(async function () {
  try {
    const results = [];
    for (let i = 0; i < CASES.length; i++) {
      __clearEls();
      const payload = CASES[i];
      global.fetch = function () { return Promise.resolve(__jsonResponse(payload)); };
      await window.__coopPluginsImportUI.reload("proj-" + i);
      results.push({
        prior: __read("cost-public-prior"),
        priorDetail: __read("cost-prior-detail"),
        priorClass: __el("cost-public-prior").className,
        detailClass: __el("cost-prior-detail").className,
        tokenSummary: __read("cost-token-summary"),
        costUsd: __read("cost-usd-value"),
        resumable: __read("gc-resumable-count"),
        candidates: __read("gc-candidate-count"),
        reclaimable: __read("gc-reclaimable-bytes"),
        metricsStatus: __read("gc-metrics-status")
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""


_SCHED_ASYNC_SWITCH_GUARD_SCENARIO = r"""
const APP_A = __APP_A__;
const APP_B = __APP_B__;
(async function () {
  try {
    const calls = [];
    const held = [];
    let holdA = false;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      const body = o.body ? JSON.parse(o.body) : null;
      calls.push({ url: u, method: o.method || "GET", body: body, pid: pid });
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(pid === "proj-B" ? APP_B : APP_A));
      }
      if (key === "/api/v1/config/apply") {
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-applied-a" }));
      }
      if (key === "/api/v1/intents") { return Promise.resolve(__jsonResponse({ ok: true })); }
      if (holdA && pid === "proj-A") {
        return new Promise(function (resolve) { held.push({ url: u, key: key, resolve: resolve }); });
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ project_id: pid, config_view: { project_sha256: "sha-" + pid } }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 3, dispatch_state: "active" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-a-edit";
    __el("sched-app-pool-models").value = "{}";
    holdA = true;
    const pMode = window.__coopSchedulerAppUI.sendProjectMode("paused");
    const pSave = window.__coopSchedulerAppUI.saveRouting();
    await new Promise(function (resolve) { setTimeout(resolve, 0); });
    const heldKeys = held.map(h => h.key);
    await window.__coopSchedulerAppUI.reload("proj-B");
    const bAfterReload = {
      poolValue: __el("sched-app-default-pool").value,
      modelsValue: __el("sched-app-pool-models").value,
      version: __read("sched-app-routing-version")
    };
    held.forEach(function (item) {
      if (item.key === "/api/v1/inbox") {
        item.resolve(__jsonResponse({ project_id: "proj-A", inbox_revision: 9, dispatch_state: "paused" }));
      } else {
        item.resolve(__jsonResponse({ project_id: "proj-A", config_view: { project_sha256: "sha-proj-A" } }));
      }
    });
    await Promise.all([pMode, pSave]);
    await new Promise(function (resolve) { setTimeout(resolve, 10); });
    const posts = calls.filter(c => c.method !== "GET");
    console.log(JSON.stringify([{
      heldKeys: heldKeys,
      postCount: posts.length,
      postUrls: posts.map(p => p.url),
      bAfterReload: bAfterReload,
      finalPool: __el("sched-app-default-pool").value,
      finalModels: __el("sched-app-pool-models").value,
      finalVersion: __read("sched-app-routing-version"),
      feedback: __read("sched-app-feedback")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_409_503_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    let applyCount = 0;
    let snapshotMode = "ok";
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 2, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        if (snapshotMode === "503") { return Promise.resolve(__jsonResponse({ error: "busy" }, 503)); }
        return Promise.resolve(__jsonResponse({ project_id: pid, config_view: { project_sha256: "sha-old" } }));
      }
      if (key === "/api/v1/config/apply") {
        applyCount += 1;
        return Promise.resolve(__jsonResponse({ error: "conflict" }, 409));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-x");
    __el("sched-app-default-pool").value = "pool-edit";
    __el("sched-app-pool-models").value = "{}";
    snapshotMode = "503";
    calls.length = 0;
    await window.__coopSchedulerAppUI.saveRouting();
    const after409 = {
      applyCount: applyCount,
      snapshotGets: calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length,
      poolInputDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsInputDisabled: Boolean(__el("sched-app-pool-models").disabled),
      modelsValue: __el("sched-app-pool-models").value,
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      version: __read("sched-app-routing-version"),
      feedback: __read("sched-app-feedback")
    };
    await window.__coopSchedulerAppUI.saveRouting();
    await new Promise(function (resolve) { setTimeout(resolve, 10); });
    console.log(JSON.stringify([{
      after409: after409,
      finalApplyCount: applyCount,
      finalSaveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      finalPoolDisabled: Boolean(__el("sched-app-default-pool").disabled)
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_CONSECUTIVE_SAVES_MIN_SHA_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    const applies = [];
    let applyCount = 0;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ error: "busy" }, 503));
      }
      if (key === "/api/v1/config/apply") {
        applyCount += 1;
        applies.push(o.body ? JSON.parse(o.body) : null);
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-applied-" + applyCount }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    window.__coopLastSnapshot = { project_id: "proj-s", config_view: { project_sha256: "sha-stale" } };
    await window.__coopSchedulerAppUI.reload("proj-s");
    const initialVersion = __read("sched-app-routing-version");
    calls.length = 0;
    __el("sched-app-default-pool").value = "pool-1";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const versionAfterFirst = __read("sched-app-routing-version");
    __el("sched-app-default-pool").value = "pool-2";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const versionAfterSecond = __read("sched-app-routing-version");
    console.log(JSON.stringify([{
      initialVersion: initialVersion,
      versionAfterFirst: versionAfterFirst,
      versionAfterSecond: versionAfterSecond,
      applyCount: applyCount,
      applyShas: applies.map(a => a.expected_sha256),
      snapshotGets: calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_SAME_PROJECT_RELOAD_FAIL_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    let failReload = false;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/scheduler/app") {
        if (failReload) { return Promise.resolve(__jsonResponse({ error: "boom" }, 500)); }
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ project_id: pid, config_view: { project_sha256: "sha-a" } }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 4, dispatch_state: "active" }));
      }
      if (key === "/api/v1/config/apply") {
        return Promise.resolve(__jsonResponse({ applied_sha256: "should-not-apply" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    const before = {
      poolValue: __el("sched-app-default-pool").value,
      version: __read("sched-app-routing-version"),
      inputDisabled: Boolean(__el("sched-app-default-pool").disabled)
    };
    failReload = true;
    calls.length = 0;
    await window.__coopSchedulerAppUI.reload("proj-A");
    const after = {
      poolValue: __el("sched-app-default-pool").value,
      modelsValue: __el("sched-app-pool-models").value,
      version: __read("sched-app-routing-version"),
      defaultPoolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      pauseDisabled: Boolean(__el("sched-app-pause-btn").disabled),
      resumeDisabled: Boolean(__el("sched-app-resume-btn").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      feedback: __read("sched-app-feedback")
    };
    (__el("sched-app-save-routing").listeners.click || []).forEach(function (fn) { fn(); });
    await window.__coopSchedulerAppUI.saveRouting();
    await new Promise(function (resolve) { setTimeout(resolve, 10); });
    const posts = calls.filter(c => c.method !== "GET");
    console.log(JSON.stringify([{
      before: before,
      after: after,
      postCount: posts.length,
      finalFeedback: __read("sched-app-feedback")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_MISMATCH_APP_PROJECT_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    let mismatch = false;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/scheduler/app") {
        const p = Object.assign({}, APP, { project_id: mismatch ? "proj-OTHER" : pid });
        return Promise.resolve(__jsonResponse(p));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ project_id: pid, config_view: { project_sha256: "sha-ok" } }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 2, dispatch_state: "active" }));
      }
      if (key === "/api/v1/intents") { return Promise.resolve(__jsonResponse({ ok: true })); }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-edited";
    mismatch = true;
    calls.length = 0;
    await window.__coopSchedulerAppUI.reload("proj-A");
    const state = {
      poolValue: __el("sched-app-default-pool").value,
      modelsValue: __el("sched-app-pool-models").value,
      version: __read("sched-app-routing-version"),
      defaultPoolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      pauseDisabled: Boolean(__el("sched-app-pause-btn").disabled),
      resumeDisabled: Boolean(__el("sched-app-resume-btn").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      feedback: __read("sched-app-feedback")
    };
    (__el("sched-app-save-routing").listeners.click || []).forEach(function (fn) { fn(); });
    await window.__coopSchedulerAppUI.saveRouting();
    await window.__coopSchedulerAppUI.sendProjectMode("paused");
    await new Promise(function (resolve) { setTimeout(resolve, 10); });
    const posts = calls.filter(c => c.method !== "GET");
    console.log(JSON.stringify([{
      state: state, postCount: posts.length, finalFeedback: __read("sched-app-feedback")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_SHELL_LOCK_UNTIL_EVENT_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      calls.push({ url: u, method: o.method || "GET", body: o.body ? JSON.parse(o.body) : null });
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ project_id: pid, config_view: { project_sha256: "sha-snapshot" } }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 6, dispatch_state: "active" }));
      }
      if (key === "/api/v1/intents") { return Promise.resolve(__jsonResponse({ ok: true })); }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    await window.__coopSchedulerAppUI.reload("proj-A");
    const locked = {
      poolValue: __el("sched-app-default-pool").value,
      defaultPoolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      pauseDisabled: Boolean(__el("sched-app-pause-btn").disabled),
      resumeDisabled: Boolean(__el("sched-app-resume-btn").disabled),
      version: __read("sched-app-routing-version"),
      snapshotGets: calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length
    };
    global.__emit("coop:snapshot-updated", {
      project_id: "proj-A", config_view: { project_sha256: "sha-event-bind" }
    });
    const unlocked = {
      defaultPoolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      pauseDisabled: Boolean(__el("sched-app-pause-btn").disabled),
      version: __read("sched-app-routing-version")
    };
    __el("sched-app-default-pool").value = "pool-event-save";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const applyCall = calls.filter(c => c.url.indexOf("/api/v1/config/apply") === 0)[0];
    console.log(JSON.stringify([{
      locked: locked,
      unlocked: unlocked,
      applySha: applyCall ? applyCall.body.expected_sha256 : null
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_NULL_DELETE_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const applies = [];
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({ project_id: pid, config_view: { project_sha256: "sha-1" } }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/config/apply") {
        applies.push(o.body ? JSON.parse(o.body) : null);
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-2" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-keep";
    const modelsProjection = __el("sched-app-pool-models").value;
    await window.__coopSchedulerAppUI.saveRouting();
    console.log(JSON.stringify([{
      applyCount: applies.length, payload: applies[0] || null,
      modelsProjection: modelsProjection
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_PLUGINS_INSPECT_AND_GC_ISOLATION_SCENARIO = r"""
(async function () {
  try {
    const calls = [];
    let heldPlanResolve = null;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const body = o.body ? JSON.parse(o.body) : null;
      const proj = (body && body.project_id) || ((u.match(/project=([^&]+)/) || [])[1] || "");
      calls.push({ url: u, method: o.method || "GET", body: body });
      if (key === "/api/v1/plugins") {
        if (proj === "proj-viewer") {
          return Promise.resolve(__jsonResponse({
            role: "viewer", redacted: true, viewer_redacted: true, plugins: [],
            project_sha256: null, bootstrap_eval: null
          }));
        }
        return Promise.resolve(__jsonResponse({
          role: "owner", plugins: [], project_sha256: "sha-" + proj, bootstrap_eval: null
        }));
      }
      if (key === "/api/v1/bootstrap/status") {
        return Promise.resolve(__jsonResponse({ bootstrap_eval: null }));
      }
      if (key === "/api/v1/projects/inspect") {
        return Promise.resolve(__jsonResponse({ ownership_conflict: false }));
      }
      if (key === "/api/v1/gc/plan") {
        if (proj === "proj-A") {
          return new Promise(function (resolve) { heldPlanResolve = resolve; });
        }
        return Promise.resolve(__jsonResponse({ plan_digest: "digest-b", candidates: [] }));
      }
      if (key === "/api/v1/gc/apply") {
        return Promise.resolve(__jsonResponse({ freed_bytes: 1 }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopPluginsImportUI.reload("proj-viewer");
    __el("inspect-project-path").value = "/tmp/demo";
    (__el("btn-inspect-project").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 10); });
    const inspectCalls = calls.filter(c => c.url.indexOf("/api/v1/projects/inspect") === 0);
    const inspectFeedback = __read("import-feedback");
    await window.__coopPluginsImportUI.reload("proj-A");
    calls.length = 0;
    (__el("btn-gc-dry-run").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 0); });
    const heldReady = typeof heldPlanResolve === "function";
    const applyDisabledWhilePending = Boolean(__el("btn-gc-apply").disabled);
    await window.__coopPluginsImportUI.reload("proj-B");
    const afterSwitch = {
      digest: __read("gc-plan-digest"),
      applyDisabled: Boolean(__el("btn-gc-apply").disabled)
    };
    if (heldReady) {
      heldPlanResolve(__jsonResponse({ plan_digest: "digest-a", candidates: [{ path: "old" }] }));
    }
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    (__el("btn-gc-apply").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 10); });
    const applyCalls = calls.filter(c => c.url.indexOf("/api/v1/gc/apply") === 0);
    console.log(JSON.stringify([{
      inspectCalls: inspectCalls.length,
      inspectFeedback: inspectFeedback,
      heldReady: heldReady,
      applyDisabledWhilePending: applyDisabledWhilePending,
      afterSwitch: afterSwitch,
      staleDigestText: __read("gc-plan-digest"),
      applyDisabledFinal: Boolean(__el("btn-gc-apply").disabled),
      applyCalls: applyCalls.length,
      gcFeedback: __read("gc-feedback")
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""


_SCHED_SNAPSHOT_EFFECTIVE_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    const applies = [];
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      const body = o.body ? JSON.parse(o.body) : null;
      calls.push({ url: u, method: o.method || "GET", body: body, pid: pid });
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        if (pid === "proj-B") {
          return Promise.resolve(__jsonResponse({
            project_id: pid,
            config_view: {
              project_sha256: "sha-event-m2",
              effective: {
                scheduler_routing: { default_preferred_pool: "pool-event-default" },
                pool_preferred_models: { "pool-event": ["m2-event"] }
              }
            }
          }));
        }
        return Promise.resolve(__jsonResponse({
          project_id: pid,
          config_view: {
            project_sha256: "sha-m2",
            effective: {
              scheduler_routing: { default_preferred_pool: "pool-snap-default" },
              pool_preferred_models: { "pool-snap": ["m2"] }
            }
          }
        }));
      }
      if (key === "/api/v1/config/apply") {
        applies.push(body);
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-applied-" + applies.length }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    const afterReload = {
      poolValue: __el("sched-app-default-pool").value,
      modelsValue: __el("sched-app-pool-models").value,
      poolDisplay: __read("sched-app-default-pool-display"),
      modelsDisplay: __read("sched-app-pool-models-display"),
      version: __read("sched-app-routing-version"),
      poolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    __el("sched-app-default-pool").value = "pool-edited";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    await window.__coopSchedulerAppUI.saveRouting();
    const applyA = applies[0] || null;
    window.__coopDashboardRender = function () {};
    await window.__coopSchedulerAppUI.reload("proj-B");
    const bLocked = {
      version: __read("sched-app-routing-version"),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    global.__emit("coop:snapshot-updated", {
      project_id: "proj-B",
      config_view: {
        project_sha256: "sha-event-m2",
        effective: {
          scheduler_routing: { default_preferred_pool: "pool-event-default" },
          pool_preferred_models: { "pool-event": ["m2-event"] }
        }
      }
    });
    const afterEvent = {
      poolValue: __el("sched-app-default-pool").value,
      modelsValue: __el("sched-app-pool-models").value,
      version: __read("sched-app-routing-version"),
      poolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    __el("sched-app-default-pool").value = "pool-event-edited";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    await window.__coopSchedulerAppUI.saveRouting();
    const applyB = applies[1] || null;
    console.log(JSON.stringify([{
      afterReload: afterReload,
      applyA: applyA,
      bLocked: bLocked,
      afterEvent: afterEvent,
      applyB: applyB
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_409_REFRESH_STALE_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    const applies = [];
    let snapshotMode = "503";
    let applyCount = 0;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      const body = o.body ? JSON.parse(o.body) : null;
      calls.push({ url: u, method: o.method || "GET", body: body, pid: pid });
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        if (snapshotMode === "503") { return Promise.resolve(__jsonResponse({ error: "busy" }, 503)); }
        return Promise.resolve(__jsonResponse({
          project_id: pid, config_view: { project_sha256: "sha-new-2" }
        }));
      }
      if (key === "/api/v1/config/apply") {
        applyCount += 1;
        applies.push(body);
        if (applyCount === 1) { return Promise.resolve(__jsonResponse({ error: "conflict" }, 409)); }
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-new-applied" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    window.__coopLastSnapshot = {
      project_id: "proj-r", config_view: { project_sha256: "sha-old" }
    };
    await window.__coopSchedulerAppUI.reload("proj-r");
    const initialVersion = __read("sched-app-routing-version");
    __el("sched-app-default-pool").value = "pool-r";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const snapGetsAfter409 = calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length;
    const after409 = {
      applyCount: applyCount,
      snapshotGets: snapGetsAfter409,
      version: __read("sched-app-routing-version"),
      poolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      feedback: __read("sched-app-feedback")
    };
    (__el("sched-app-refresh-btn").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    const afterRefresh503 = {
      snapshotGets: calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length,
      version: __read("sched-app-routing-version"),
      poolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    snapshotMode = "ok";
    (__el("sched-app-refresh-btn").listeners.click || []).forEach(function (fn) { fn(); });
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    const afterRefreshOk = {
      snapshotGets: calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length,
      version: __read("sched-app-routing-version"),
      poolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    __el("sched-app-default-pool").value = "pool-r-new";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const secondApply = applies[1] || null;
    console.log(JSON.stringify([{
      initialVersion: initialVersion,
      after409: after409,
      afterRefresh503: afterRefresh503,
      afterRefreshOk: afterRefreshOk,
      applyCount: applyCount,
      secondApplySha: secondApply ? secondApply.expected_sha256 : null
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SCHED_EARLY_SNAPSHOT_SCENARIO = r"""
const APP = __APP__;
(async function () {
  try {
    const calls = [];
    const applies = [];
    let heldAppResolve = null;
    let appCalls = 0;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const pid = (u.match(/project=([^&]+)/) || [])[1] || "";
      const body = o.body ? JSON.parse(o.body) : null;
      calls.push({ url: u, method: o.method || "GET", body: body, pid: pid });
      if (key === "/api/v1/scheduler/app") {
        appCalls += 1;
        if (appCalls === 1) {
          return new Promise(function (resolve) {
            heldAppResolve = function () {
              resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
            };
          });
        }
        return Promise.resolve(__jsonResponse(Object.assign({}, APP, { project_id: pid })));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({ project_id: pid, inbox_revision: 1, dispatch_state: "active" }));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({
          project_id: pid, config_view: { project_sha256: "sha-network" }
        }));
      }
      if (key === "/api/v1/config/apply") {
        applies.push(body);
        return Promise.resolve(__jsonResponse({ applied_sha256: "sha-after" }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    window.__coopDashboardRender = function () {};
    const pending = window.__coopSchedulerAppUI.reload("proj-A");
    global.__emit("coop:snapshot-updated", {
      project_id: "proj-A", config_view: { project_sha256: "sha-early" }
    });
    const beforeResolve = {
      version: __read("sched-app-routing-version"),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    if (heldAppResolve) { heldAppResolve(); }
    await pending;
    const afterReload = {
      poolValue: __el("sched-app-default-pool").value,
      modelsValue: __el("sched-app-pool-models").value,
      version: __read("sched-app-routing-version"),
      poolDisabled: Boolean(__el("sched-app-default-pool").disabled),
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      snapshotGets: calls.filter(c => c.url.indexOf("/api/v1/snapshot") === 0).length
    };
    __el("sched-app-default-pool").value = "pool-early";
    __el("sched-app-pool-models").value = "{}";
    await window.__coopSchedulerAppUI.saveRouting();
    const applyCall = applies[0] || null;
    console.log(JSON.stringify([{
      beforeResolve: beforeResolve,
      afterReload: afterReload,
      applySha: applyCall ? applyCall.expected_sha256 : null
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_PLUGINS_GC_APPLY_ISOLATION_SCENARIO = r"""
(async function () {
  try {
    const calls = [];
    let pendingApply = null;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const body = o.body ? JSON.parse(o.body) : null;
      const proj = (body && body.project_id) || ((u.match(/project=([^&]+)/) || [])[1] || "");
      calls.push({ url: u, method: o.method || "GET", body: body, proj: proj });
      if (key === "/api/v1/plugins") {
        return Promise.resolve(__jsonResponse({
          role: "owner", plugins: [], project_sha256: "sha-" + proj, bootstrap_eval: null
        }));
      }
      if (key === "/api/v1/bootstrap/status") {
        return Promise.resolve(__jsonResponse({ bootstrap_eval: null }));
      }
      if (key === "/api/v1/gc/plan") {
        return Promise.resolve(__jsonResponse({
          plan_digest: "digest-a", candidates: [{ path: "cand-a", bytes: 10 }]
        }));
      }
      if (key === "/api/v1/gc/apply") {
        return new Promise(function (resolve, reject) {
          pendingApply = { resolve: resolve, reject: reject };
        });
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const results = [];
    const modes = ["success", "http_error", "reject"];
    for (let i = 0; i < modes.length; i++) {
      const mode = modes[i];
      await window.__coopPluginsImportUI.reload("proj-A");
      (__el("btn-gc-dry-run").listeners.click || []).forEach(function (fn) { fn(); });
      await new Promise(function (resolve) { setTimeout(resolve, 10); });
      const ready = !__el("btn-gc-apply").disabled;
      (__el("btn-gc-apply").listeners.click || []).forEach(function (fn) { fn(); });
      await new Promise(function (resolve) { setTimeout(resolve, 0); });
      const heldReady = Boolean(pendingApply);
      const held = pendingApply;
      pendingApply = null;
      const projB = "proj-B-" + i;
      await window.__coopPluginsImportUI.reload(projB);
      const pluginUrlMatches = function (c) {
        return c.url.indexOf("/api/v1/plugins") === 0 && c.url.indexOf(projB) !== -1;
      };
      const beforeGets = calls.filter(pluginUrlMatches).length;
      const bCleanBefore = {
        digest: __read("gc-plan-digest"),
        candidates: __el("gc-plan-candidates").innerHTML,
        feedback: __read("gc-feedback"),
        applyDisabled: Boolean(__el("btn-gc-apply").disabled)
      };
      if (held) {
        if (mode === "reject") {
          held.reject(new Error("boom"));
        } else if (mode === "http_error") {
          held.resolve(__jsonResponse({ error: "apply-failed" }, 500));
        } else {
          held.resolve(__jsonResponse({ freed_bytes: 1 }));
        }
      }
      await new Promise(function (resolve) { setTimeout(resolve, 30); });
      const afterGets = calls.filter(pluginUrlMatches).length;
      results.push({
        mode: mode,
        ready: ready,
        heldReady: heldReady,
        bCleanBefore: bCleanBefore,
        after: {
          digest: __read("gc-plan-digest"),
          candidates: __el("gc-plan-candidates").innerHTML,
          feedback: __read("gc-feedback"),
          applyDisabled: Boolean(__el("btn-gc-apply").disabled)
        },
        pluginGetsDelta: afterGets - beforeGets
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_AX1_GC_AUTH_SCENARIO = r"""
(async function () {
  const assert = require("node:assert/strict");
  let failure = "", status = 401;
  const click = id => (__el(id).listeners.click || []).forEach(fn => fn());
  const settle = () => new Promise(resolve => setTimeout(resolve, 15));
  global.fetch = (url, opts) => {
    const path = String(url).split("?")[0];
    if (path === "/api/v1/plugins") return Promise.resolve(__jsonResponse(
      failure === "plugins" ? {} : {role:"owner", plugins:[], project_sha256:"sha",
        gc_health:{resumable_count:1, gc_candidate_count:1, reclaimable_bytes:10,
                   metrics_status:"OWNER-METRICS-STATUS", resumable_items:[{path:"OWNER-OLD-PATH"}]}},
      failure === "plugins" ? status : 200));
    if (path === "/api/v1/gc/plan") return Promise.resolve(__jsonResponse(
      {plan_digest:"OWNER-DIGEST", candidates:[{path:"OWNER-CANDIDATE"}]},
      failure === "plan" ? status : 200));
    if (path === "/api/v1/gc/apply") return Promise.resolve(__jsonResponse({},
      failure === "apply" ? status : 200));
    return Promise.resolve(__jsonResponse({}));
  };
  async function seed() {
    failure = ""; await window.__coopPluginsImportUI.reload("proj-A");
    assert.equal(__read("gc-resumable-count"), "1");
    assert.equal(__read("gc-candidate-count"), "1");
    assert.equal(__read("gc-reclaimable-bytes"), "10 B");
    assert.equal(__read("gc-metrics-status"), "OWNER-METRICS-STATUS");
    assert.match(__el("gc-resumable-list").innerHTML, /OWNER-OLD-PATH/);
    click("btn-gc-dry-run"); await settle();
    assert.equal(__read("gc-plan-digest"), "OWNER-DIGEST");
    assert.match(__el("gc-plan-candidates").innerHTML, /OWNER-CANDIDATE/);
    __el("gc-feedback").textContent = "OWNER-FEEDBACK";
    assert.equal(__read("gc-feedback"), "OWNER-FEEDBACK");
  }
  function checkClean() {
    for (const id of ["gc-resumable-count", "gc-candidate-count", "gc-reclaimable-bytes"])
      assert.equal(__read(id), "unknown", id);
    const note = __read("gc-metrics-status");
    if (failure === "plugins") assert.match(note, /unknown/);
    else if (failure) assert.match(note, new RegExp("HTTP " + status));
    else assert.ok(note.length > 5 && !note.includes("OWNER"), note);
    assert.equal(__el("gc-resumable-list").innerHTML,
      '<div class="coop-b4a-note">' + note + '</div>');
    assert.equal(__read("gc-plan-digest"), "none");
    assert.equal(__el("gc-plan-candidates").innerHTML, "");
    const feedback = __read("gc-feedback");
    if (failure === "plan" || failure === "apply") assert.match(feedback, /viewer/);
    else assert.equal(feedback, "");
  }
  for (const code of [500, 401, 403]) {
    await seed(); failure = "plugins"; status = code;
    await window.__coopPluginsImportUI.reload("proj-A"); checkClean();
  }
  for (const code of [401, 403]) for (const stage of ["plan", "apply"]) {
    await seed(); failure = stage; status = code;
    click(stage === "plan" ? "btn-gc-dry-run" : "btn-gc-apply"); await settle(); checkClean();
  }
  for (const event of ["coop:logout", "coop:auth-changed", "coop:paired"]) {
    await seed(); global.__emit(event, {}); checkClean();
  }
  console.log(JSON.stringify([{ok:true}]));
})().catch(err => { console.error(err.stack || String(err)); process.exit(1); });
"""

def _event_prelude() -> str:
    return (
        "global.__listeners = {}; "
        "global.addEventListener = function (type, fn) { "
        "(global.__listeners[type] = global.__listeners[type] || []).push(fn); }; "
        "global.__emit = function (type, detail) { "
        "(global.__listeners[type] || []).forEach(function (fn) { fn({ detail: detail }); }); };"
    )


def _event_dispatch_prelude() -> str:
    return (
        "global.__listeners = {}; "
        "global.addEventListener = function (type, fn) { "
        "(global.__listeners[type] = global.__listeners[type] || []).push(fn); }; "
        "global.__emit = function (type, detail) { "
        "(global.__listeners[type] || []).slice().forEach(function (fn) { fn({ detail: detail }); }); }; "
        "global.__dispatched = []; "
        "global.CustomEvent = function (type, opts) { this.type = type; this.detail = opts && opts.detail; }; "
        "global.dispatchEvent = function (ev) { "
        "global.__dispatched.push({ type: ev.type, detail: ev.detail }); global.__emit(ev.type, ev.detail); }; "
        "__el('project-switcher').value = 'proj-A';"
    )


_STATUS_EVENT_SCENARIO = r"""
const APP = __APP__;
const SNAP = __SNAP__;
const INBOX = __INBOX__;
(async function () {
  try {
    __META = "sess-meta"; __STORAGE = {};
    const byPath = {
      "/api/v1/scheduler/app": APP, "/api/v1/snapshot": SNAP, "/api/v1/inbox": INBOX
    };
    global.fetch = function (url) {
      return Promise.resolve(__jsonResponse(byPath[String(url).split("?")[0]] || {}));
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    console.log(JSON.stringify(global.__dispatched.filter(function (e) {
      return e.type === "coop:scheduler-status-updated";
    })));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""

_CONFIG_APPLIED_SYNC_SCENARIO = r"""
const APP = __APP__;
const SNAP = __SNAP__;
const INBOX = __INBOX__;
const ROUTING = __ROUTING__;
const APPLY = __APPLY__;
(async function () {
  try {
    __META = "sess-meta"; __STORAGE = {};
    const calls = [];
    global.__SNAP_POOL = "pool-old";
    global.__ROUTING_POOL = "pool-from-routing";
    const byPath = {
      "/api/v1/scheduler/app": APP, "/api/v1/inbox": INBOX, "/api/v1/config/apply": APPLY
    };
    global.fetch = function (url, opts) {
      const key = String(url).split("?")[0];
      calls.push(key);
      if (key === "/api/v1/snapshot") {
        const s = JSON.parse(JSON.stringify(SNAP));
        s.config_view.effective.scheduler_routing.default_preferred_pool = global.__SNAP_POOL;
        return Promise.resolve(__jsonResponse(s));
      }
      if (key === "/api/v1/scheduler/routing") {
        const r = JSON.parse(JSON.stringify(ROUTING));
        r.scheduler_routing.default_preferred_pool = global.__ROUTING_POOL;
        return Promise.resolve(__jsonResponse(r));
      }
      return Promise.resolve(__jsonResponse(byPath[key] || {}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) return true;
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      return false;
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    const initial = __read("sched-app-default-pool-display");
    global.__SNAP_POOL = "pool-from-routing";
    global.__emit("coop:config-applied", { project_id: "proj-A", source: "sched-routing-card", applied_sha256: "sha-a-2" });
    const appSynced = await waitFor(() => __read("sched-app-default-pool-display") === "pool-from-routing");
    const appInput = __el("sched-app-default-pool").value;
    const appGetsA = calls.filter((c) => c === "/api/v1/scheduler/app").length;
    global.__emit("coop:config-applied", { project_id: "proj-B", source: "sched-routing-card", applied_sha256: "sha-b-2" });
    await new Promise((resolve) => setTimeout(resolve, 30));
    const appGetsB = calls.filter((c) => c === "/api/v1/scheduler/app").length;
    global.__ROUTING_POOL = "pool-from-app";
    __el("sched-app-default-pool").value = "pool-from-app";
    (__el("sched-app-default-pool").listeners.input || []).forEach((fn) => fn());
    await window.__coopSchedulerAppUI.saveRouting();
    const routingSynced = await waitFor(() => __el("sched-default-pool").value === "pool-from-app");
    const broadcast = global.__dispatched.filter((e) => e.type === "coop:config-applied");
    const routingGetsA = calls.filter((c) => c === "/api/v1/scheduler/routing").length;
    global.__emit("coop:config-applied", { project_id: "proj-B", source: "scheduler-app-control-card", applied_sha256: "sha-b-3" });
    await new Promise((resolve) => setTimeout(resolve, 30));
    const routingGetsB = calls.filter((c) => c === "/api/v1/scheduler/routing").length;
    console.log(JSON.stringify([{
      initial: initial, appSynced: appSynced, appInput: appInput,
      appGetsA: appGetsA, appGetsB: appGetsB,
      routingSynced: routingSynced, routingPool: __el("sched-default-pool").value,
      broadcast: broadcast, routingGetsA: routingGetsA, routingGetsB: routingGetsB
    }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""


_SCHED_PRESERVE_DRAFTS_SCENARIO = r"""
const INITIAL_APP = __APP__;
const DRAFT = __DRAFT__;
const SERVER = {
  pool: "pool-old",
  models: { "pool-old": ["m-old"] },
  sha: "sha-1"
};
(async function () {
  try {
    const applyBodies = [];
    let applyStatus = null;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const body = o.body ? JSON.parse(o.body) : null;
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, INITIAL_APP, {
          effective_routing: {
            default_preferred_pool: SERVER.pool,
            pool_preferred_models: SERVER.models
          }
        })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A",
          config_view: {
            project_sha256: SERVER.sha,
            effective: {
              scheduler_routing: { default_preferred_pool: SERVER.pool },
              pool_preferred_models: SERVER.models
            }
          }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", inbox_revision: 1, dispatch_state: "active"
        }));
      }
      if (key === "/api/v1/config/apply") {
        applyBodies.push(body);
        if (!body || body.expected_sha256 !== SERVER.sha) {
          applyStatus = 409;
          return Promise.resolve(__jsonResponse({ error: "conflict" }, 409));
        }
        SERVER.sha = "sha-applied-3";
        if (body.patch && body.patch.pool_preferred_models) {
          const merged = Object.assign({}, SERVER.models);
          Object.keys(body.patch.pool_preferred_models).forEach(function (k) {
            const v = body.patch.pool_preferred_models[k];
            if (v === null) { delete merged[k]; } else { merged[k] = v; }
          });
          SERVER.models = merged;
        }
        const routing = body.patch && body.patch.scheduler_routing;
        if (routing && routing.default_preferred_pool) {
          SERVER.pool = routing.default_preferred_pool;
        }
        applyStatus = 200;
        return Promise.resolve(__jsonResponse({ applied_sha256: SERVER.sha }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) { return true; }
        await new Promise(function (resolve) { setTimeout(resolve, 10); });
      }
      return false;
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    if (DRAFT.field === "models") {
      __el("sched-app-pool-models").value = JSON.stringify(DRAFT.value);
      (__el("sched-app-pool-models").listeners.input || []).forEach(function (fn) { fn(); });
    } else {
      __el("sched-app-default-pool").value = DRAFT.value;
      (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    }
    SERVER.pool = DRAFT.serverPool;
    SERVER.models = DRAFT.serverModels;
    SERVER.sha = DRAFT.nextSha;
    global.__emit("coop:config-applied", {
      project_id: "proj-A", source: "sched-routing-card", applied_sha256: DRAFT.nextSha
    });
    const synced = await waitFor(function () {
      return __read("sched-app-routing-version") === DRAFT.nextSha;
    });
    const afterSync = {
      synced: synced,
      poolDisplay: __read("sched-app-default-pool-display"),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value,
      modelsDisplay: __read("sched-app-pool-models-display"),
      version: __read("sched-app-routing-version"),
      feedback: __read("sched-app-feedback"),
      feedbackClass: __el("sched-app-feedback").className,
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    let afterSave = null;
    if (DRAFT.save) {
      await window.__coopSchedulerAppUI.saveRouting();
      afterSave = {
        applyCount: applyBodies.length,
        applyBodies: applyBodies,
        applyStatus: applyStatus,
        feedback: __read("sched-app-feedback"),
        version: __read("sched-app-routing-version")
      };
    }
    console.log(JSON.stringify([{ afterSync: afterSync, afterSave: afterSave }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""


_SCHED_FAILURE_RECOVERY_SCENARIO = r"""
const INITIAL_APP = __APP__;
const FAIL_MODE = __FAIL_MODE__;
const RECOVERY_MODE = __RECOVERY_MODE__;
const SERVER = { pool: "pool-old", models: { "pool-old": ["m-old"] }, sha: "sha-1" };
(async function () {
  try {
    const applyBodies = [];
    let applyStatus = null;
    let failExternal = false;
    let postCount = 0;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const method = o.method || "GET";
      if (method !== "GET") { postCount += 1; }
      const body = o.body ? JSON.parse(o.body) : null;
      if (key === "/api/v1/scheduler/app") {
        if (failExternal) {
          if (FAIL_MODE === "network") { return Promise.reject(new Error("network down")); }
          return Promise.resolve(__jsonResponse({ error: "unavailable" }, 503));
        }
        return Promise.resolve(__jsonResponse(Object.assign({}, INITIAL_APP, {
          effective_routing: {
            default_preferred_pool: SERVER.pool,
            pool_preferred_models: SERVER.models
          }
        })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A",
          config_view: {
            project_sha256: SERVER.sha,
            effective: {
              scheduler_routing: { default_preferred_pool: SERVER.pool },
              pool_preferred_models: SERVER.models
            }
          }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", inbox_revision: 1, dispatch_state: "active"
        }));
      }
      if (key === "/api/v1/config/apply") {
        applyBodies.push(body);
        if (!body || body.expected_sha256 !== SERVER.sha) {
          applyStatus = 409;
          return Promise.resolve(__jsonResponse({ error: "conflict" }, 409));
        }
        SERVER.sha = "sha-applied-3";
        if (body.patch && body.patch.pool_preferred_models) {
          const merged = Object.assign({}, SERVER.models);
          Object.keys(body.patch.pool_preferred_models).forEach(function (k) {
            const v = body.patch.pool_preferred_models[k];
            if (v === null) { delete merged[k]; } else { merged[k] = v; }
          });
          SERVER.models = merged;
        }
        applyStatus = 200;
        return Promise.resolve(__jsonResponse({ applied_sha256: SERVER.sha }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) { return true; }
        await new Promise(function (resolve) { setTimeout(resolve, 10); });
      }
      return false;
    };
    __el("project-switcher").value = "proj-A";
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-draft";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    failExternal = true;
    SERVER.pool = "pool-new"; SERVER.models = { "pool-new": ["m-new"] }; SERVER.sha = "sha-2";
    global.__emit("coop:config-applied", {
      project_id: "proj-A", source: "sched-routing-card", applied_sha256: "sha-2"
    });
    const failed = await waitFor(function () {
      return /加载失败|加载异常/.test(__read("sched-app-feedback")) &&
        Boolean(__el("sched-app-save-routing").disabled);
    });
    const failureFeedback = __read("sched-app-feedback");
    await window.__coopSchedulerAppUI.saveRouting();
    const locked = {
      failed: failed,
      failureFeedback: failureFeedback,
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      pauseDisabled: Boolean(__el("sched-app-pause-btn").disabled),
      resumeDisabled: Boolean(__el("sched-app-resume-btn").disabled),
      poolInput: __el("sched-app-default-pool").value,
      modelsDisabled: Boolean(__el("sched-app-pool-models").disabled),
      modelsInput: __el("sched-app-pool-models").value,
      lockedFeedback: __read("sched-app-feedback"),
      postCount: postCount
    };
    failExternal = false;
    if (RECOVERY_MODE === "refresh") {
      (__el("sched-app-refresh-btn").listeners.click || []).forEach(function (fn) { fn(); });
    } else {
      global.__emit("coop:config-applied", {
        project_id: "proj-A", source: "sched-routing-card", applied_sha256: "sha-2"
      });
    }
    const recovered = await waitFor(function () {
      return __read("sched-app-routing-version") === "sha-2" &&
        !__el("sched-app-save-routing").disabled;
    });
    const afterRecovery = {
      recovered: recovered,
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      pauseDisabled: Boolean(__el("sched-app-pause-btn").disabled),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value,
      modelsDisplay: __read("sched-app-pool-models-display"),
      version: __read("sched-app-routing-version"),
      feedback: __read("sched-app-feedback")
    };
    await window.__coopSchedulerAppUI.saveRouting();
    const afterSave = {
      applyCount: applyBodies.length,
      applyBodies: applyBodies,
      applyStatus: applyStatus,
      feedback: __read("sched-app-feedback"),
      serverModels: SERVER.models
    };
    console.log(JSON.stringify([{
      locked: locked, afterRecovery: afterRecovery, afterSave: afterSave
    }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""


_SCHED_PER_KEY_DELTA_SCENARIO = r"""
const INITIAL_APP = __APP__;
const RECOVERY_MODE = __RECOVERY_MODE__;
const SERVER = { pool: "pool-old", models: { "pool-old": ["m-old"] }, sha: "sha-1" };
(async function () {
  try {
    const applyBodies = [];
    let applyStatus = null;
    let failExternal = false;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const body = o.body ? JSON.parse(o.body) : null;
      if (key === "/api/v1/scheduler/app") {
        if (failExternal) {
          return Promise.resolve(__jsonResponse({ error: "unavailable" }, 503));
        }
        return Promise.resolve(__jsonResponse(Object.assign({}, INITIAL_APP, {
          effective_routing: {
            default_preferred_pool: SERVER.pool,
            pool_preferred_models: SERVER.models
          }
        })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A",
          config_view: {
            project_sha256: SERVER.sha,
            effective: {
              scheduler_routing: { default_preferred_pool: SERVER.pool },
              pool_preferred_models: SERVER.models
            }
          }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", inbox_revision: 1, dispatch_state: "active"
        }));
      }
      if (key === "/api/v1/config/apply") {
        applyBodies.push(body);
        if (!body || body.expected_sha256 !== SERVER.sha) {
          applyStatus = 409;
          return Promise.resolve(__jsonResponse({ error: "conflict" }, 409));
        }
        SERVER.sha = "sha-applied-3";
        if (body.patch && body.patch.pool_preferred_models) {
          const merged = Object.assign({}, SERVER.models);
          Object.keys(body.patch.pool_preferred_models).forEach(function (k) {
            const v = body.patch.pool_preferred_models[k];
            if (v === null) { delete merged[k]; } else { merged[k] = v; }
          });
          SERVER.models = merged;
        }
        applyStatus = 200;
        return Promise.resolve(__jsonResponse({ applied_sha256: SERVER.sha }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) { return true; }
        await new Promise(function (resolve) { setTimeout(resolve, 10); });
      }
      return false;
    };
    __el("project-switcher").value = "proj-A";
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-draft";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    failExternal = true;
    SERVER.pool = "pool-server-new";
    SERVER.models = { "pool-old": ["m-updated"] };
    SERVER.sha = "sha-2";
    global.__emit("coop:config-applied", {
      project_id: "proj-A", source: "sched-routing-card", applied_sha256: "sha-2"
    });
    const failed = await waitFor(function () {
      return /加载失败/.test(__read("sched-app-feedback")) &&
        Boolean(__el("sched-app-save-routing").disabled);
    });
    const locked = {
      failed: failed,
      version: __read("sched-app-routing-version"),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value
    };
    failExternal = false;
    if (RECOVERY_MODE === "refresh") {
      (__el("sched-app-refresh-btn").listeners.click || []).forEach(function (fn) { fn(); });
    } else {
      global.__emit("coop:config-applied", {
        project_id: "proj-A", source: "sched-routing-card", applied_sha256: "sha-2"
      });
    }
    const recovered = await waitFor(function () {
      return __read("sched-app-routing-version") === "sha-2" &&
        !__el("sched-app-save-routing").disabled;
    });
    const afterRecovery = {
      recovered: recovered,
      version: __read("sched-app-routing-version"),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value,
      modelsDisplay: __read("sched-app-pool-models-display"),
      feedback: __read("sched-app-feedback"),
      feedbackClass: __el("sched-app-feedback").className
    };
    await window.__coopSchedulerAppUI.saveRouting();
    const afterSave = {
      applyCount: applyBodies.length,
      applyBodies: applyBodies,
      applyStatus: applyStatus,
      serverModels: SERVER.models,
      feedback: __read("sched-app-feedback")
    };
    console.log(JSON.stringify([{
      locked: locked, afterRecovery: afterRecovery, afterSave: afterSave
    }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""


_SCHED_RECOVERY_NO_DRIFT_FEEDBACK_SCENARIO = r"""
const INITIAL_APP = __APP__;
(async function () {
  try {
    let failApp = false;
    const MODELS = { "pool-old": ["m-old"] };
    global.fetch = function (url, opts) {
      const u = String(url), key = u.split("?")[0];
      if (key === "/api/v1/scheduler/app") {
        if (failApp) {
          return Promise.resolve(__jsonResponse({ error: "unavailable" }, 503));
        }
        return Promise.resolve(__jsonResponse(Object.assign({}, INITIAL_APP, {
          effective_routing: {
            default_preferred_pool: "pool-old",
            pool_preferred_models: MODELS
          }
        })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A",
          config_view: {
            project_sha256: "sha-1",
            effective: {
              scheduler_routing: { default_preferred_pool: "pool-old" },
              pool_preferred_models: MODELS
            }
          }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", inbox_revision: 1, dispatch_state: "active"
        }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) { return true; }
        await new Promise(function (resolve) { setTimeout(resolve, 10); });
      }
      return false;
    };
    __el("project-switcher").value = "proj-A";
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-old";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    failApp = true;
    global.__emit("coop:config-applied", {
      project_id: "proj-A", source: "sched-routing-card", applied_sha256: "sha-1"
    });
    const failed = await waitFor(function () {
      return /加载失败/.test(__read("sched-app-feedback")) &&
        Boolean(__el("sched-app-save-routing").disabled);
    });
    const locked = {
      failed: failed,
      version: __read("sched-app-routing-version"),
      feedback: __read("sched-app-feedback")
    };
    failApp = false;
    (__el("sched-app-refresh-btn").listeners.click || []).forEach(function (fn) { fn(); });
    const recovered = await waitFor(function () {
      return __read("sched-app-routing-version") === "sha-1" &&
        !__el("sched-app-save-routing").disabled;
    });
    const afterRecovery = {
      recovered: recovered,
      version: __read("sched-app-routing-version"),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value,
      feedback: __read("sched-app-feedback"),
      feedbackClass: __el("sched-app-feedback").className
    };
    console.log(JSON.stringify([{ locked: locked, afterRecovery: afterRecovery }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""


def _config_applied_dispatch_prelude() -> str:
    return (
        "global.__listeners = {}; "
        "global.addEventListener = function (type, fn) { "
        "(global.__listeners[type] = global.__listeners[type] || []).push(fn); }; "
        "global.__dispatched = []; "
        "global.CustomEvent = function (type, opts) { this.type = type; this.detail = opts && opts.detail; }; "
        "global.dispatchEvent = function (ev) { "
        "global.__dispatched.push({ type: ev.type, detail: ev.detail === undefined ? null : ev.detail }); "
        "(global.__listeners[ev.type] || []).slice().forEach(function (fn) { fn(ev); }); }; "
        "__el('project-switcher').value = 'proj-A';"
    )


_CC_AND_BARE_EVENT_SCENARIO = r"""
const INITIAL_APP = __APP__;
const DRAFT = __DRAFT__;
const CC_DISPATCH = __CC_DISPATCH__;
const SERVER = { pool: "pool-old", models: { "pool-old": ["m-old"] }, sha: "sha-1" };
(async function () {
  try {
    const applyBodies = [];
    let applyStatus = null;
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const body = o.body ? JSON.parse(o.body) : null;
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, INITIAL_APP, {
          effective_routing: {
            default_preferred_pool: SERVER.pool,
            pool_preferred_models: SERVER.models
          }
        })));
      }
      if (key === "/api/v1/snapshot") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A",
          config_view: {
            project_sha256: SERVER.sha,
            effective: {
              scheduler_routing: { default_preferred_pool: SERVER.pool },
              pool_preferred_models: SERVER.models
            }
          }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", inbox_revision: 1, dispatch_state: "active"
        }));
      }
      if (key === "/api/v1/config/apply") {
        applyBodies.push(body);
        if (!body || body.expected_sha256 !== SERVER.sha) {
          applyStatus = 409;
          return Promise.resolve(__jsonResponse({ error: "conflict" }, 409));
        }
        SERVER.sha = "sha-applied-4";
        if (body.patch && body.patch.pool_preferred_models) {
          const merged = Object.assign({}, SERVER.models);
          Object.keys(body.patch.pool_preferred_models).forEach(function (k) {
            const v = body.patch.pool_preferred_models[k];
            if (v === null) { delete merged[k]; } else { merged[k] = v; }
          });
          SERVER.models = merged;
        }
        applyStatus = 200;
        return Promise.resolve(__jsonResponse({ applied_sha256: SERVER.sha }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) { return true; }
        await new Promise(function (resolve) { setTimeout(resolve, 10); });
      }
      return false;
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = DRAFT;
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    SERVER.pool = "pool-cc"; SERVER.models = { "pool-cc": ["m-cc"] }; SERVER.sha = "sha-cc-2";
    const emitControlCenter = new Function("project", "result", CC_DISPATCH);
    emitControlCenter("proj-A", { applied_sha256: "sha-cc-2" });
    const syncedControlCenter = await waitFor(function () {
      return __read("sched-app-routing-version") === "sha-cc-2";
    });
    SERVER.pool = "pool-bare"; SERVER.models = { "pool-bare": ["m-bare"] }; SERVER.sha = "sha-bare-3";
    window.dispatchEvent(new CustomEvent("coop:config-applied"));
    const syncedBare = await waitFor(function () {
      return __read("sched-app-routing-version") === "sha-bare-3";
    });
    const afterSync = {
      syncedControlCenter: syncedControlCenter,
      syncedBare: syncedBare,
      poolDisplay: __read("sched-app-default-pool-display"),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value,
      modelsDisplay: __read("sched-app-pool-models-display"),
      version: __read("sched-app-routing-version"),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    await window.__coopSchedulerAppUI.saveRouting();
    const afterSave = {
      applyCount: applyBodies.length,
      applyBodies: applyBodies,
      applyStatus: applyStatus,
      feedback: __read("sched-app-feedback"),
      version: __read("sched-app-routing-version")
    };
    const events = global.__dispatched.filter(function (e) {
      return e.type === "coop:config-applied";
    });
    console.log(JSON.stringify([{ events: events, afterSync: afterSync, afterSave: afterSave }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""


_SCHED_PARTIAL_SNAPSHOT_503_RECOVERY_SCENARIO = r"""
const INITIAL_APP = __APP__;
(async function () {
  try {
    const applyBodies = [];
    let applyStatus = null;
    let snapshotMode = "ok";
    let serverPool = "pool-old";
    let serverModels = {};
    let serverSha = "sha-1";
    global.fetch = function (url, opts) {
      const u = String(url), o = opts || {}, key = u.split("?")[0];
      const body = o.body ? JSON.parse(o.body) : null;
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, INITIAL_APP, {
          effective_routing: {
            default_preferred_pool: serverPool,
            pool_preferred_models: serverModels
          }
        })));
      }
      if (key === "/api/v1/snapshot") {
        if (snapshotMode === "503") {
          return Promise.resolve(__jsonResponse({ error: "busy" }, 503));
        }
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A",
          config_view: {
            project_sha256: serverSha,
            effective: {
              scheduler_routing: { default_preferred_pool: serverPool },
              pool_preferred_models: serverModels
            }
          }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", inbox_revision: 1, dispatch_state: "active"
        }));
      }
      if (key === "/api/v1/config/apply") {
        applyBodies.push(body);
        if (!body || body.expected_sha256 !== serverSha) {
          applyStatus = 409;
          return Promise.resolve(__jsonResponse({ error: "conflict" }, 409));
        }
        serverSha = "sha-applied";
        if (body.patch && body.patch.pool_preferred_models) {
          const merged = Object.assign({}, serverModels);
          Object.keys(body.patch.pool_preferred_models).forEach(function (k) {
            const v = body.patch.pool_preferred_models[k];
            if (v === null) { delete merged[k]; } else { merged[k] = v; }
          });
          serverModels = merged;
        }
        applyStatus = 200;
        return Promise.resolve(__jsonResponse({ applied_sha256: serverSha }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) { return true; }
        await new Promise(function (resolve) { setTimeout(resolve, 10); });
      }
      return false;
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    __el("sched-app-default-pool").value = "pool-draft";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    snapshotMode = "503";
    serverPool = "pool-server-new";
    serverModels = { "pool-old": ["m-updated"], "pool-new": ["m-new"] };
    serverSha = "sha-2";
    window.dispatchEvent(new CustomEvent("coop:config-applied", { detail: {} }));
    const failed = await waitFor(function () {
      return /快照同步失败/.test(__read("sched-app-feedback")) &&
        Boolean(__el("sched-app-save-routing").disabled);
    });
    const locked = {
      failed: failed,
      version: __read("sched-app-routing-version"),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      feedback: __read("sched-app-feedback"),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value
    };
    snapshotMode = "ok";
    (__el("sched-app-refresh-btn").listeners.click || []).forEach(function (fn) { fn(); });
    const recovered = await waitFor(function () {
      return __read("sched-app-routing-version") === "sha-2" &&
        !__el("sched-app-save-routing").disabled;
    });
    const afterRecovery = {
      recovered: recovered,
      version: __read("sched-app-routing-version"),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value,
      modelsDisplay: __read("sched-app-pool-models-display"),
      feedback: __read("sched-app-feedback"),
      feedbackClass: __el("sched-app-feedback").className
    };
    await window.__coopSchedulerAppUI.saveRouting();
    const afterSave = {
      applyCount: applyBodies.length,
      applyBodies: applyBodies,
      applyStatus: applyStatus,
      serverModels: serverModels,
      feedback: __read("sched-app-feedback")
    };
    console.log(JSON.stringify([{
      locked: locked, afterRecovery: afterRecovery, afterSave: afterSave
    }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""

_SCHED_SHELL_STALE_SHA_503_SCENARIO = r"""
const INITIAL_APP = __APP__;
(async function () {
  try {
    let snapshotMode = "ok";
    global.fetch = function (url, opts) {
      const u = String(url), key = u.split("?")[0];
      if (key === "/api/v1/scheduler/app") {
        return Promise.resolve(__jsonResponse(Object.assign({}, INITIAL_APP, {
          effective_routing: {
            default_preferred_pool: "pool-old",
            pool_preferred_models: {}
          }
        })));
      }
      if (key === "/api/v1/snapshot") {
        if (snapshotMode === "503") {
          return Promise.resolve(__jsonResponse({ error: "busy" }, 503));
        }
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A",
          config_view: { project_sha256: "sha-9" }
        }));
      }
      if (key === "/api/v1/inbox") {
        return Promise.resolve(__jsonResponse({
          project_id: "proj-A", inbox_revision: 1, dispatch_state: "active"
        }));
      }
      return Promise.resolve(__jsonResponse({}));
    };
    const waitFor = async (fn) => {
      for (let i = 0; i < 100; i += 1) {
        if (fn()) { return true; }
        await new Promise(function (resolve) { setTimeout(resolve, 10); });
      }
      return false;
    };
    window.__coopDashboardRender = function () {};
    window.__coopLastSnapshot = {
      project_id: "proj-A",
      config_view: {
        project_sha256: "sha-1",
        effective: {
          scheduler_routing: { default_preferred_pool: "pool-old" },
          pool_preferred_models: {}
        }
      }
    };
    await window.__coopSchedulerAppUI.reload("proj-A");
    const initial = {
      version: __read("sched-app-routing-version"),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled)
    };
    __el("sched-app-default-pool").value = "pool-draft";
    (__el("sched-app-default-pool").listeners.input || []).forEach(function (fn) { fn(); });
    snapshotMode = "503";
    window.dispatchEvent(new CustomEvent("coop:config-applied", { detail: {} }));
    const failed = await waitFor(function () {
      return /快照同步失败/.test(__read("sched-app-feedback")) &&
        __read("sched-app-routing-version") === "none" &&
        Boolean(__el("sched-app-save-routing").disabled);
    });
    console.log(JSON.stringify([{
      initial: initial,
      failed: failed,
      version: __read("sched-app-routing-version"),
      saveDisabled: Boolean(__el("sched-app-save-routing").disabled),
      feedback: __read("sched-app-feedback"),
      poolInput: __el("sched-app-default-pool").value,
      modelsInput: __el("sched-app-pool-models").value
    }]));
  } catch (err) { console.error(err.stack || String(err)); process.exit(1); }
})();
"""


def _iter_functions(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _imported_roots(tree: ast.AST) -> list[str]:
    roots: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.extend(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                roots.append("<relative>")
            elif node.module:
                roots.append(node.module.split(".")[0])
    return roots


def _run_node_json(module_js: str, scenario: str, prelude: str = "") -> list[dict]:
    script = _NODE_HARNESS + "\n" + prelude + "\n" + module_js + "\n" + scenario
    with tempfile.TemporaryDirectory() as tmp:
        runner = Path(tmp) / "runner.js"
        runner.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [_NODE, str(runner)], capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
    if proc.returncode != 0:
        raise AssertionError(f"node failed ({proc.returncode}): {proc.stderr}")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError(f"node produced no output: {proc.stderr}")
    return json.loads(lines[-1])


def _undefined_vars(text: str) -> set[str]:
    return {name for name in re.findall(r"var\((--[a-zA-Z0-9-]+)", text) if name not in _ALLOWED_VARS}


class TestDashboardSchedulerAppUI(unittest.TestCase):
    """Verify Scheduler App Control card HTML and client JS contracts."""

    def test_html_contains_four_authoritative_sections_and_controls(self) -> None:
        html = render_scheduler_app_card_html()
        for marker in (
            "#scheduler-app-control-card", "scheduler-app-control-card",
            "sched-app-hub-status", "sched-app-routing-truth",
            "sched-app-lease-truth", "sched-app-binding-truth",
            "sched-app-pause-btn", "sched-app-resume-btn", "sched-app-refresh-btn",
            "sched-app-save-routing", "UnifiedSchedulerHub",
            "default_preferred_pool", "pool_preferred_models",
            'role_model_bindings["SCHEDULER"]', "仅配置保存 · 运行时未接入",
        ):
            self.assertIn(marker, html)

    def test_html_pool_models_is_readonly_projection_with_jump_to_pools(self) -> None:
        html = render_scheduler_app_card_html()
        tag_match = re.search(r'<textarea[^>]*id="sched-app-pool-models"[^>]*>', html)
        self.assertIsNotNone(tag_match)
        textarea_tag = tag_match.group(0)
        self.assertIn("readonly", textarea_tag)
        self.assertIn('aria-readonly="true"', textarea_tag)
        jump_match = re.search(r'<button[^>]*id="sched-app-jump-pools"[^>]*>', html)
        self.assertIsNotNone(jump_match)
        self.assertIn('data-settings-jump-target="cfg-models"', jump_match.group(0))
        self.assertIn("只读投影", html)
        self.assertIn("模型源池与能力", html)
        js = get_scheduler_app_client_js()
        self.assertNotIn('byId("sched-app-pool-models").addEventListener("input"', js)
        self.assertIn("scheduler_routing: { default_preferred_pool: defaultPool || null }", js)
        self.assertNotIn("patch.pool_preferred_models", js)

    def test_html_lists_all_seven_lease_states_and_modes(self) -> None:
        html = render_scheduler_app_card_html()
        for state in (
            "disabled", "unsupported", "unknown", "active_verified",
            "expired", "released", "epoch_diverged_stale",
        ):
            self.assertIn(state, html)
        for mode in ("active", "paused", "observe"):
            self.assertIn(mode, html)

    def test_js_contract_endpoints_and_safety_guards(self) -> None:
        js = get_scheduler_app_client_js()
        for marker in (
            "window.__coopSchedulerAppUI", "reload", "AbortController", "reqSeq",
            "function esc(", "function isViewerMode(", "viewer_redacted",
            "/api/v1/scheduler/app", "/api/v1/snapshot", "/api/v1/inbox",
            "/api/v1/intents", "/api/v1/config/apply", "set_dispatch_control",
            "expected_revision", "expected_sha256", "applied_sha256",
            "dashboard-owner", "sched-app-dispatch-state", "dispatch_state",
            "仅配置保存 · 运行时未接入", "viewer", "redacted",
            "meta[name=\"coop-session-token\"]", "__coopCore", "core.authHeaders",
            "synodx_device_token", "localStorage", "sessionStorage",
        ):
            self.assertIn(marker, js)
        for old_path in (
            "/api/v1/scheduler/routing", "/api/v1/scheduler/project-mode",
            "/api/v1/projects/pause", "/api/v1/projects/resume",
        ):
            self.assertNotIn(old_path, js)
        for state in (
            "disabled", "unsupported", "unknown", "active_verified",
            "expired", "released", "epoch_diverged_stale",
        ):
            self.assertIn(state, js)

    def test_js_byid_references_exist_in_html(self) -> None:
        html = render_scheduler_app_card_html()
        js = get_scheduler_app_client_js()
        html_ids = set(re.findall(r'id="([^"]+)"', html))
        js_ids = set(re.findall(r'byId\("([^"]+)"\)', js))
        self.assertTrue(js_ids)
        self.assertEqual(sorted(js_ids - html_ids), [])
        self.assertTrue(js.lstrip().startswith("(function ()"))
        self.assertTrue(js.rstrip().endswith("})();"))

    def test_scheduler_css_uses_standard_theme_tokens_only(self) -> None:
        html = render_scheduler_app_card_html()
        js = get_scheduler_app_client_js()
        self.assertNotIn("--coop-", html)
        self.assertNotIn("--coop-", js)
        self.assertEqual(_undefined_vars(html), set())
        self.assertNotRegex(html, r"#[0-9a-fA-F]{3,6}\b")

    @unittest.skipUnless(_NODE, "node runtime is required for event regression tests")
    def test_node_scheduler_status_event_fallbacks_and_real_values(self) -> None:
        fallback = (
            _STATUS_EVENT_SCENARIO
            .replace("__APP__", json.dumps({"project_id": "proj-A", "viewer_redacted": False}))
            .replace("__SNAP__", json.dumps({"config_view": {"project_sha256": "sha-a"}}))
            .replace("__INBOX__", json.dumps({"project_id": "proj-A"}))
        )
        events = _run_node_json(get_scheduler_app_client_js(), fallback, _event_dispatch_prelude())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["detail"], {
            "project_id": "proj-A", "project_mode": "unknown",
            "dispatch_state": "unknown", "hub_running": False,
        })
        real = (
            _STATUS_EVENT_SCENARIO
            .replace("__APP__", json.dumps(_REAL_SCHED_APP))
            .replace("__SNAP__", json.dumps(_REAL_SCHED_SNAP))
            .replace("__INBOX__", json.dumps(_REAL_SCHED_INBOX))
        )
        events = _run_node_json(get_scheduler_app_client_js(), real, _event_dispatch_prelude())
        self.assertEqual(events[0]["detail"], {
            "project_id": "proj-A", "project_mode": "active",
            "dispatch_state": "paused", "hub_running": True,
        })

    @unittest.skipUnless(_NODE, "node runtime is required for sync regression tests")
    def test_node_config_applied_bidirectional_sync_and_project_isolation(self) -> None:
        from synodx.dashboard_scheduler_routing_ui import get_scheduler_routing_client_js
        app = {"project_id": "proj-A", "viewer_redacted": False,
               "scheduler_hub": {"running": True, "project_mode": "active"},
               "effective_routing": {"default_preferred_pool": "pool-old"}}
        snap = {"project_id": "proj-A", "config_view": {
            "project_sha256": "sha-a-1",
            "effective": {"scheduler_routing": {"default_preferred_pool": "pool-old"}}}}
        routing = {
            "ok": True, "project_id": "proj-A", "project_sha256": "a" * 64,
            "scheduler_routing": {"default_route": "direct_turn",
                                  "default_preferred_pool": "pool-from-routing",
                                  "allow_auto_failover": False, "max_concurrent_projects": 2},
            "executor_inspection": {"executors": []},
        }
        scenario = (
            _CONFIG_APPLIED_SYNC_SCENARIO
            .replace("__APP__", json.dumps(app))
            .replace("__SNAP__", json.dumps(snap))
            .replace("__INBOX__", json.dumps({"project_id": "proj-A", "inbox_revision": 3, "dispatch_state": "active"}))
            .replace("__ROUTING__", json.dumps(routing))
            .replace("__APPLY__", json.dumps({"applied": True, "applied_sha256": "sha-a-3"}))
        )
        js = get_scheduler_app_client_js() + "\n" + get_scheduler_routing_client_js()
        result = _run_node_json(js, scenario, _event_dispatch_prelude())[0]
        self.assertEqual(result["initial"], "pool-old")
        self.assertTrue(result["appSynced"])
        self.assertEqual(result["appInput"], "pool-from-routing")
        self.assertEqual(result["appGetsA"], result["appGetsB"])
        self.assertTrue(result["routingSynced"])
        self.assertEqual(result["routingPool"], "pool-from-app")
        self.assertEqual(len(result["broadcast"]), 1)
        self.assertEqual(result["broadcast"][0]["detail"], {
            "project_id": "proj-A", "source": "scheduler-app-control-card",
            "applied_sha256": "sha-a-3",
        })
        self.assertEqual(result["routingGetsA"], result["routingGetsB"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_real_scheduler_dto_rendering_and_meta_auth(self) -> None:
        scenario = (
            _SCHED_DTO_SCENARIO
            .replace("__APP__", json.dumps(_REAL_SCHED_APP))
            .replace("__SNAP__", json.dumps(_REAL_SCHED_SNAP))
            .replace("__INBOX__", json.dumps(_REAL_SCHED_INBOX))
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["hubRunning"], "running")
        self.assertEqual(res["projectMode"], "active")
        self.assertEqual(res["activeTurn"], "turn-9")
        self.assertEqual(res["queued"], "2")
        self.assertEqual(res["inflight"], "3")
        self.assertEqual(res["dispatch"], "paused")
        self.assertEqual(res["defaultPool"], "pool-x")
        self.assertEqual(json.loads(res["poolModels"]), {"pool-a": ["m1"]})
        self.assertEqual(json.loads(res["poolModelsProjection"]), {"pool-a": ["m1"]})
        self.assertEqual(res["routingVersion"], "sha-1")
        self.assertEqual(res["lease"], "active_verified")
        self.assertEqual(res["ready"], "2")
        self.assertEqual(res["blocked"], "1")
        for token in ("pool-a", "model-a", "pool_gate_allowed=true", "command_ready=true"):
            self.assertIn(token, res["executors"])
        self.assertEqual(json.loads(res["binding"]), {"pool": "pool-a"})
        self.assertEqual(len(res["calls"]), 3)
        for call in res["calls"]:
            self.assertIn("project=proj-A&project_id=proj-A", call["url"])
            self.assertNotIn("proj-B", call["url"])
            self.assertEqual(call["headers"].get("X-Synodx-Session-Token"), "sess-meta")
            self.assertEqual(call["headers"].get("Authorization"), "Bearer dev-tok")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_viewer_redacted_and_unknown_permissions_default_readonly(self) -> None:
        cases = [
            {
                "viewer_redacted": True, "project_id": "proj-A",
                "scheduler_hub": {"running": True, "project_mode": "active"},
                "effective_routing": {"default_preferred_pool": "pool-viewer"},
            },
            {
                "scheduler_hub": {"running": True, "project_mode": "active"},
                "effective_routing": {"default_preferred_pool": "pool-unknown"},
            },
        ]
        scenario = _SCHED_VIEWER_SCENARIO.replace("__CASES__", json.dumps(cases))
        results = _run_node_json(get_scheduler_app_client_js(), scenario)
        self.assertEqual(len(results), 2)
        for res in results:
            self.assertTrue(all(res["disabled"]), res)
            self.assertEqual(res["newWrites"], 0, res)
            self.assertFalse(res["viewerNoteHidden"])
            self.assertIn("viewer", res["feedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_multi_project_write_isolation_and_default_pool_only_patch(self) -> None:
        app_a = dict(_REAL_SCHED_APP)
        app_a["effective_routing"] = {
            "default_preferred_pool": "pool-x",
            "pool_preferred_models": {"pool-a": ["m1"], "pool-b": ["m2"]},
        }
        app_b = dict(_REAL_SCHED_APP)
        app_b["project_id"] = "proj-B"
        app_b["effective_routing"] = {
            "default_preferred_pool": "pool-b",
            "pool_preferred_models": {"pool-b": ["mb"]},
        }
        snaps = {
            "proj-A": {"project_id": "proj-A", "config_view": {"project_sha256": "sha-a-1"}},
            "proj-B": {"project_id": "proj-B", "config_view": {"project_sha256": "sha-b-1"}},
        }
        scenario = (
            _SCHED_MULTI_PROJECT_SCENARIO
            .replace("__APPS__", json.dumps({"proj-A": app_a, "proj-B": app_b}))
            .replace("__SNAPS__", json.dumps(snaps))
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["refusedWrites"], [])
        self.assertIn("拒绝", res["refusedFeedback"])
        self.assertEqual(res["loadedPool"], "pool-b")
        self.assertEqual(json.loads(res["modelsProjection"]), {"pool-b": ["mb"]})
        writes = res["writes"]
        self.assertTrue(writes)
        for write in writes:
            self.assertIn("project=proj-B&project_id=proj-B", write["url"])
            self.assertNotIn("proj-A", write["url"])
            self.assertEqual(write["body"]["project_id"], "proj-B")
            self.assertEqual(write["body"]["project"], "proj-B")
        intents = [w for w in writes if w["url"].startswith("/api/v1/intents")]
        self.assertEqual(len(intents), 2)
        self.assertEqual([w["body"]["payload"]["action"] for w in intents], ["pause", "resume"])
        for intent in intents:
            self.assertEqual(intent["body"]["intent_type"], "set_dispatch_control")
            self.assertEqual(intent["body"]["expected_revision"], 5)
            self.assertEqual(intent["body"]["actor_id"], "dashboard-owner")
            self.assertTrue(intent["body"]["idempotency_key"])
        applies = [w for w in writes if w["url"].startswith("/api/v1/config/apply")]
        self.assertEqual(len(applies), 1)
        self.assertEqual(applies[0]["body"]["expected_sha256"], "sha-b-1")
        apply = applies[0]
        self.assertEqual(apply["body"]["target_scope"], "project")
        self.assertEqual(apply["body"]["patch"], {
            "scheduler_routing": {"default_preferred_pool": "pool-b2"}
        })
        self.assertNotIn("pool_preferred_models", apply["body"]["patch"])
        for get_call in res["inboxGets"]:
            self.assertIn("project=proj-B&project_id=proj-B", get_call["url"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_write_feedback_preserved_across_post_write_reload(self) -> None:
        scenario = _SCHED_FEEDBACK_SCENARIO.replace("__APP__", json.dumps(_REAL_SCHED_APP))
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertIn("生效选路已通过 CAS 保存", res["successFeedback"])
        self.assertIn("CAS 版本冲突", res["conflictFeedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_req_seq_drops_out_of_order_responses(self) -> None:
        res = _run_node_json(get_scheduler_app_client_js(), _SCHED_REQSEQ_SCENARIO)[0]
        self.assertEqual(res["afterB"]["turn"], "turn-proj-B")
        self.assertEqual(res["final"]["turn"], "turn-proj-B")
        self.assertEqual(res["final"]["version"], "sha-proj-B")
        self.assertEqual(res["final"]["dispatch"], "dispatch-proj-B")
        self.assertNotIn("proj-A", res["final"]["turn"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_scheduler_prefers_coop_core_auth_headers(self) -> None:
        prelude = (
            "global.__coopCore = { authHeaders: function (opts) { "
            "return { Accept: 'application/json', 'X-Core-Probe': opts && opts.json ? 'json' : 'get' }; } };"
        )
        res = _run_node_json(get_scheduler_app_client_js(), _SCHED_CORE_SCENARIO, prelude)[0]
        self.assertEqual(res["headers"].get("X-Core-Probe"), "get")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_full_page_shell_reload_avoids_snapshot_fetch_and_keeps_cas_sha(self) -> None:
        prelude = (
            "global.__listeners = {}; "
            "global.addEventListener = function (type, fn) { "
            "(global.__listeners[type] = global.__listeners[type] || []).push(fn); }; "
            "global.__emit = function (type, detail) { "
            "(global.__listeners[type] || []).forEach(function (fn) { fn({ detail: detail }); }); };"
        )
        scenario = _SCHED_SHELL_SCENARIO.replace("__APP__", json.dumps(_REAL_SCHED_APP))
        res = _run_node_json(get_scheduler_app_client_js(), scenario, prelude)[0]
        self.assertEqual(res["reloadASnapshots"], 0)
        self.assertEqual(res["snapshotsThroughSaveA"], 1)
        self.assertEqual(res["versionAfterEvent"], "sha-event")
        self.assertEqual(res["applyASha"], "sha-event")
        self.assertEqual(res["reloadBSnapshots"], 0)
        self.assertEqual(res["lazySnapshotCount"], 1)
        self.assertEqual(res["postSaveBSnapshotCount"], 2)
        self.assertEqual(res["applyBSha"], "sha-lazy")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_switch_to_failing_project_clears_form_and_blocks_writes(self) -> None:
        scenario = _SCHED_SWITCH_FAIL_SCENARIO.replace("__APP__", json.dumps(_REAL_SCHED_APP))
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["poolValue"], "")
        self.assertEqual(res["modelsValue"], "")
        self.assertEqual(res["version"], "none")
        self.assertTrue(res["pauseDisabled"])
        self.assertTrue(res["resumeDisabled"])
        self.assertTrue(res["saveDisabled"])
        self.assertEqual(res["postCount"], 0)
        self.assertIn("viewer", res["feedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_lazy_snapshot_503_aborts_cas_save(self) -> None:
        scenario = _SCHED_LAZY_SNAPSHOT_503_SCENARIO.replace("__APP__", json.dumps(_REAL_SCHED_APP))
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["snapCount"], 1)
        self.assertEqual(res["applyCount"], 0)
        self.assertEqual(res["applyBodies"], [])
        self.assertIn("获取最新配置版本失败 (HTTP 503)", res["feedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_shell_409_force_snapshot_reload_and_retry_new_sha(self) -> None:
        scenario = _SCHED_SHELL_409_FORCE_SNAPSHOT_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["reloadSnapCount"], 0)
        self.assertEqual(res["firstApplySha"], "sha-old-1")
        self.assertEqual(res["snapshotGets"], 2)
        self.assertEqual(res["versionAfter409"], "sha-new-2")
        self.assertEqual(res["secondApplySha"], "sha-new-2")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_dirty_form_ignores_background_snapshot_sha_update(self) -> None:
        prelude = (
            "global.__listeners = {}; "
            "global.addEventListener = function (type, fn) { "
            "(global.__listeners[type] = global.__listeners[type] || []).push(fn); }; "
            "global.__emit = function (type, detail) { "
            "(global.__listeners[type] || []).forEach(function (fn) { fn({ detail: detail }); }); };"
        )
        scenario = _SCHED_DIRTY_EVENT_SCENARIO.replace("__APP__", json.dumps(_REAL_SCHED_APP))
        res = _run_node_json(get_scheduler_app_client_js(), scenario, prelude)[0]
        self.assertEqual(res["versionAfterEvent"], "sha-1")
        self.assertEqual(res["applySha"], "sha-1")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_async_project_switch_discards_inflight_preflight_writes(self) -> None:
        app_a = dict(_REAL_SCHED_APP)
        app_a["effective_routing"] = {
            "default_preferred_pool": "pool-a",
            "pool_preferred_models": {"pool-a": ["ma"]},
        }
        app_b = dict(_REAL_SCHED_APP)
        app_b["project_id"] = "proj-B"
        app_b["effective_routing"] = {
            "default_preferred_pool": "pool-b",
            "pool_preferred_models": {"pool-b": ["mb"]},
        }
        scenario = (
            _SCHED_ASYNC_SWITCH_GUARD_SCENARIO
            .replace("__APP_A__", json.dumps(app_a))
            .replace("__APP_B__", json.dumps(app_b))
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertIn("/api/v1/inbox", res["heldKeys"])
        self.assertIn("/api/v1/snapshot", res["heldKeys"])
        self.assertEqual(res["postCount"], 0, res["postUrls"])
        self.assertEqual(res["bAfterReload"]["poolValue"], "pool-b")
        self.assertEqual(res["bAfterReload"]["version"], "none")
        self.assertEqual(res["finalPool"], "pool-b")
        self.assertEqual(json.loads(res["finalModels"]), {"pool-b": ["mb"]})
        self.assertEqual(res["finalVersion"], "none")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_409_then_503_leaves_routing_locked_without_stale_retry(self) -> None:
        scenario = _SCHED_409_503_SCENARIO.replace("__APP__", json.dumps(_REAL_SCHED_APP))
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        after = res["after409"]
        self.assertEqual(after["applyCount"], 1)
        self.assertGreaterEqual(after["snapshotGets"], 1)
        self.assertTrue(after["poolInputDisabled"])
        self.assertFalse(after["modelsInputDisabled"])
        self.assertEqual(json.loads(after["modelsValue"]), {"pool-a": ["m1"]})
        self.assertTrue(after["saveDisabled"])
        self.assertEqual(after["version"], "none")
        self.assertIn("CAS 版本冲突", after["feedback"])
        self.assertEqual(res["finalApplyCount"], 1)
        self.assertTrue(res["finalSaveDisabled"])
        self.assertTrue(res["finalPoolDisabled"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_consecutive_saves_use_applied_sha_not_stale_last_snapshot(self) -> None:
        scenario = _SCHED_CONSECUTIVE_SAVES_MIN_SHA_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["initialVersion"], "sha-stale")
        self.assertEqual(res["versionAfterFirst"], "sha-applied-1")
        self.assertEqual(res["versionAfterSecond"], "sha-applied-2")
        self.assertEqual(res["applyCount"], 2)
        self.assertEqual(res["applyShas"], ["sha-stale", "sha-applied-1"])
        self.assertEqual(res["snapshotGets"], 2)

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_same_project_reload_failure_clears_form_and_disables_controls(self) -> None:
        scenario = _SCHED_SAME_PROJECT_RELOAD_FAIL_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["before"]["poolValue"], "pool-x")
        self.assertEqual(res["before"]["version"], "sha-a")
        self.assertFalse(res["before"]["inputDisabled"])
        after = res["after"]
        self.assertEqual(after["poolValue"], "")
        self.assertEqual(after["modelsValue"], "")
        self.assertEqual(after["version"], "none")
        for key in ("defaultPoolDisabled", "pauseDisabled",
                    "resumeDisabled", "saveDisabled"):
            self.assertTrue(after[key], key)
        self.assertFalse(after["modelsDisabled"])
        self.assertIn("加载失败 (HTTP 500)", after["feedback"])
        self.assertEqual(res["postCount"], 0)
        self.assertIn("viewer", res["finalFeedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_mismatched_app_project_id_rejected_fail_closed(self) -> None:
        scenario = _SCHED_MISMATCH_APP_PROJECT_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        state = res["state"]
        self.assertEqual(state["poolValue"], "")
        self.assertEqual(state["modelsValue"], "")
        self.assertEqual(state["version"], "none")
        for key in ("defaultPoolDisabled", "pauseDisabled",
                    "resumeDisabled", "saveDisabled"):
            self.assertTrue(state[key], key)
        self.assertFalse(state["modelsDisabled"])
        self.assertIn("调度响应 project_id 与当前选中项目不一致，已拒绝解锁。", state["feedback"])
        self.assertEqual(res["postCount"], 0)

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_full_page_shell_locks_routing_until_snapshot_event(self) -> None:
        scenario = _SCHED_SHELL_LOCK_UNTIL_EVENT_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario, _event_prelude())[0]
        locked = res["locked"]
        self.assertEqual(locked["poolValue"], "pool-x")
        self.assertEqual(locked["version"], "none")
        self.assertEqual(locked["snapshotGets"], 0)
        self.assertTrue(locked["defaultPoolDisabled"])
        self.assertFalse(locked["modelsDisabled"])
        self.assertTrue(locked["saveDisabled"])
        self.assertFalse(locked["pauseDisabled"])
        self.assertFalse(locked["resumeDisabled"])
        unlocked = res["unlocked"]
        self.assertFalse(unlocked["defaultPoolDisabled"])
        self.assertFalse(unlocked["modelsDisabled"])
        self.assertFalse(unlocked["saveDisabled"])
        self.assertFalse(unlocked["pauseDisabled"])
        self.assertEqual(unlocked["version"], "sha-event-bind")
        self.assertEqual(res["applySha"], "sha-event-bind")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_snapshot_effective_routing_syncs_readonly_models_and_sha_atomically(self) -> None:
        scenario = _SCHED_SNAPSHOT_EFFECTIVE_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario, _event_prelude())[0]
        after = res["afterReload"]
        self.assertEqual(after["poolValue"], "pool-snap-default")
        self.assertEqual(json.loads(after["modelsValue"]), {"pool-snap": ["m2"]})
        self.assertEqual(after["poolDisplay"], "pool-snap-default")
        self.assertEqual(json.loads(after["modelsDisplay"]), {"pool-snap": ["m2"]})
        self.assertEqual(after["version"], "sha-m2")
        self.assertFalse(after["poolDisabled"])
        self.assertFalse(after["saveDisabled"])
        apply_a = res["applyA"]
        self.assertEqual(apply_a["expected_sha256"], "sha-m2")
        self.assertEqual(apply_a["patch"], {
            "scheduler_routing": {"default_preferred_pool": "pool-edited"}
        })
        self.assertNotIn("pool_preferred_models", apply_a["patch"])
        self.assertEqual(res["bLocked"]["version"], "none")
        self.assertTrue(res["bLocked"]["saveDisabled"])
        after_event = res["afterEvent"]
        self.assertEqual(after_event["poolValue"], "pool-event-default")
        self.assertEqual(json.loads(after_event["modelsValue"]), {"pool-event": ["m2-event"]})
        self.assertEqual(after_event["version"], "sha-event-m2")
        self.assertFalse(after_event["poolDisabled"])
        self.assertFalse(after_event["saveDisabled"])
        apply_b = res["applyB"]
        self.assertEqual(apply_b["expected_sha256"], "sha-event-m2")
        self.assertEqual(apply_b["patch"], {
            "scheduler_routing": {"default_preferred_pool": "pool-event-edited"}
        })
        self.assertNotIn("pool_preferred_models", apply_b["patch"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_409_then_503_refresh_rejects_stale_cached_sha(self) -> None:
        scenario = _SCHED_409_REFRESH_STALE_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["initialVersion"], "sha-old")
        after409 = res["after409"]
        self.assertEqual(after409["applyCount"], 1)
        self.assertEqual(after409["version"], "none")
        self.assertTrue(after409["poolDisabled"])
        self.assertFalse(after409["modelsDisabled"])
        self.assertTrue(after409["saveDisabled"])
        self.assertIn("CAS 版本冲突", after409["feedback"])
        refresh503 = res["afterRefresh503"]
        self.assertGreater(refresh503["snapshotGets"], after409["snapshotGets"])
        self.assertEqual(refresh503["version"], "none")
        self.assertTrue(refresh503["poolDisabled"])
        self.assertTrue(refresh503["saveDisabled"])
        refresh_ok = res["afterRefreshOk"]
        self.assertGreater(refresh_ok["snapshotGets"], refresh503["snapshotGets"])
        self.assertEqual(refresh_ok["version"], "sha-new-2")
        self.assertFalse(refresh_ok["poolDisabled"])
        self.assertFalse(refresh_ok["modelsDisabled"])
        self.assertFalse(refresh_ok["saveDisabled"])
        self.assertEqual(res["applyCount"], 2)
        self.assertEqual(res["secondApplySha"], "sha-new-2")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_early_snapshot_event_buffered_and_consumed_on_reload(self) -> None:
        scenario = _SCHED_EARLY_SNAPSHOT_SCENARIO.replace(
            "__APP__", json.dumps(_REAL_SCHED_APP)
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario, _event_prelude())[0]
        self.assertEqual(res["beforeResolve"]["version"], "none")
        self.assertTrue(res["beforeResolve"]["saveDisabled"])
        after = res["afterReload"]
        self.assertEqual(after["poolValue"], "pool-x")
        self.assertEqual(json.loads(after["modelsValue"]), {"pool-a": ["m1"]})
        self.assertEqual(after["version"], "sha-early")
        self.assertFalse(after["poolDisabled"])
        self.assertFalse(after["modelsDisabled"])
        self.assertFalse(after["saveDisabled"])
        self.assertEqual(after["snapshotGets"], 0)
        self.assertEqual(res["applySha"], "sha-early")

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_external_sync_refreshes_readonly_models_projection_and_sha(self) -> None:
        app = dict(_REAL_SCHED_APP)
        draft = {
            "field": "models",
            "value": {"pool-draft": ["m-draft"]},
            "serverPool": "pool-new",
            "serverModels": {"pool-new": ["m-new"]},
            "nextSha": "sha-2",
            "save": True,
        }
        scenario = (
            _SCHED_PRESERVE_DRAFTS_SCENARIO
            .replace("__APP__", json.dumps(app))
            .replace("__DRAFT__", json.dumps(draft))
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario, _event_prelude())[0]
        synced = res["afterSync"]
        self.assertTrue(synced["synced"], synced)
        self.assertEqual(synced["poolDisplay"], "pool-new")
        self.assertEqual(synced["poolInput"], "pool-new")
        self.assertEqual(json.loads(synced["modelsInput"]), {"pool-new": ["m-new"]})
        self.assertEqual(json.loads(synced["modelsDisplay"]), {"pool-new": ["m-new"]})
        self.assertEqual(synced["version"], "sha-2")
        self.assertFalse(synced["saveDisabled"])
        saved = res["afterSave"]
        self.assertEqual(saved["applyCount"], 1)
        self.assertEqual(saved["applyStatus"], 200)
        self.assertEqual(saved["applyBodies"][0]["expected_sha256"], "sha-2")
        self.assertEqual(saved["applyBodies"][0]["patch"], {
            "scheduler_routing": {"default_preferred_pool": "pool-new"}
        })
        self.assertNotIn("pool_preferred_models", saved["applyBodies"][0]["patch"])
        self.assertIn("CAS 保存", saved["feedback"])
        self.assertNotIn("CAS 版本冲突", saved["feedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_control_center_structured_event_and_bare_event_preserve_draft_without_cas_conflict(self) -> None:
        cc_js = get_control_center_client_js()
        match = re.search(
            r'window\.dispatchEvent\(new CustomEvent\("coop:config-applied", \{detail: \{[^}]*\}\}\)\);',
            cc_js,
        )
        self.assertIsNotNone(match)
        dispatch = match.group(0)
        self.assertIn("project_id: project", dispatch)
        self.assertIn('source: "control-center-ui"', dispatch)
        self.assertIn("applied_sha256: result.applied_sha256 || null", dispatch)
        draft = "pool-user-draft"
        scenario = (
            _CC_AND_BARE_EVENT_SCENARIO
            .replace("__APP__", json.dumps(dict(_REAL_SCHED_APP)))
            .replace("__DRAFT__", json.dumps(draft))
            .replace("__CC_DISPATCH__", json.dumps(dispatch))
        )
        res = _run_node_json(
            get_scheduler_app_client_js(), scenario, _config_applied_dispatch_prelude()
        )[0]
        self.assertEqual(res["events"][0], {
            "type": "coop:config-applied",
            "detail": {
                "project_id": "proj-A",
                "source": "control-center-ui",
                "applied_sha256": "sha-cc-2",
            },
        })
        self.assertIsNone(res["events"][1]["detail"])
        synced = res["afterSync"]
        self.assertTrue(synced["syncedControlCenter"], synced)
        self.assertTrue(synced["syncedBare"], synced)
        self.assertEqual(synced["poolDisplay"], "pool-bare")
        self.assertEqual(synced["poolInput"], draft)
        self.assertEqual(json.loads(synced["modelsInput"]), {"pool-bare": ["m-bare"]})
        self.assertEqual(json.loads(synced["modelsDisplay"]), {"pool-bare": ["m-bare"]})
        self.assertEqual(synced["version"], "sha-bare-3")
        self.assertFalse(synced["saveDisabled"])
        saved = res["afterSave"]
        self.assertEqual(saved["applyCount"], 1)
        self.assertEqual(saved["applyStatus"], 200)
        self.assertEqual(saved["applyBodies"][0]["expected_sha256"], "sha-bare-3")
        self.assertEqual(saved["applyBodies"][0]["patch"], {
            "scheduler_routing": {"default_preferred_pool": draft}
        })
        self.assertNotIn("pool_preferred_models", saved["applyBodies"][0]["patch"])
        self.assertIn("CAS 保存", saved["feedback"])
        self.assertNotIn("CAS 版本冲突", saved["feedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_external_sync_preserves_pool_draft_and_warns_conflict(self) -> None:
        app = dict(_REAL_SCHED_APP)
        draft = {
            "field": "pool",
            "value": "pool-user-draft",
            "serverPool": "pool-server-new",
            "serverModels": {"pool-new": ["m-new"]},
            "nextSha": "sha-2",
            "save": False,
        }
        scenario = (
            _SCHED_PRESERVE_DRAFTS_SCENARIO
            .replace("__APP__", json.dumps(app))
            .replace("__DRAFT__", json.dumps(draft))
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario, _event_prelude())[0]
        synced = res["afterSync"]
        self.assertTrue(synced["synced"], synced)
        self.assertEqual(synced["poolInput"], "pool-user-draft")
        self.assertEqual(synced["poolDisplay"], "pool-server-new")
        self.assertEqual(json.loads(synced["modelsInput"]), {"pool-new": ["m-new"]})
        self.assertEqual(synced["version"], "sha-2")
        self.assertIn("检测到外部已更新默认偏好源池", synced["feedback"])
        self.assertIn("pool-server-new", synced["feedback"])
        self.assertIn("已保留你的草稿", synced["feedback"])
        self.assertIn("sched-feedback-err", synced["feedbackClass"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_external_sync_failure_preserves_pool_draft_and_recovery_syncs_models(self) -> None:
        app = dict(_REAL_SCHED_APP)
        for fail_mode in ("http503", "network"):
            for recovery_mode in ("refresh", "event"):
                with self.subTest(fail_mode=fail_mode, recovery_mode=recovery_mode):
                    scenario = (
                        _SCHED_FAILURE_RECOVERY_SCENARIO
                        .replace("__APP__", json.dumps(app))
                        .replace("__FAIL_MODE__", json.dumps(fail_mode))
                        .replace("__RECOVERY_MODE__", json.dumps(recovery_mode))
                    )
                    res = _run_node_json(
                        get_scheduler_app_client_js(), scenario, _event_prelude()
                    )[0]
                    locked = res["locked"]
                    self.assertTrue(locked["failed"], locked)
                    self.assertTrue(locked["saveDisabled"])
                    self.assertTrue(locked["pauseDisabled"])
                    self.assertTrue(locked["resumeDisabled"])
                    self.assertFalse(locked["modelsDisabled"])
                    self.assertEqual(locked["poolInput"], "pool-draft")
                    self.assertEqual(locked["postCount"], 0)
                    self.assertIn("viewer", locked["lockedFeedback"])
                    recovered = res["afterRecovery"]
                    self.assertTrue(recovered["recovered"], recovered)
                    self.assertFalse(recovered["saveDisabled"])
                    self.assertFalse(recovered["pauseDisabled"])
                    self.assertEqual(recovered["poolInput"], "pool-draft")
                    self.assertEqual(
                        json.loads(recovered["modelsInput"]), {"pool-new": ["m-new"]}
                    )
                    self.assertEqual(
                        json.loads(recovered["modelsDisplay"]), {"pool-new": ["m-new"]}
                    )
                    self.assertEqual(recovered["version"], "sha-2")
                    self.assertIn("检测到外部已更新默认偏好源池", recovered["feedback"])
                    self.assertIn("已保留你的草稿", recovered["feedback"])
                    saved = res["afterSave"]
                    self.assertEqual(saved["applyCount"], 1)
                    self.assertEqual(saved["applyStatus"], 200)
                    self.assertEqual(
                        saved["applyBodies"][0]["expected_sha256"], "sha-2"
                    )
                    self.assertEqual(saved["applyBodies"][0]["patch"], {
                        "scheduler_routing": {"default_preferred_pool": "pool-draft"}
                    })
                    self.assertNotIn(
                        "pool_preferred_models", saved["applyBodies"][0]["patch"]
                    )
                    self.assertEqual(saved["serverModels"], {"pool-new": ["m-new"]})
                    self.assertIn("CAS 保存", saved["feedback"])
                    self.assertNotIn("CAS 版本冲突", saved["feedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_save_routing_patches_only_default_preferred_pool(self) -> None:
        app = dict(_REAL_SCHED_APP)
        app["effective_routing"] = {
            "default_preferred_pool": "pool-x",
            "pool_preferred_models": {"pool-old": ["m-old"], "pool-keep": ["m-keep"]},
        }
        scenario = _SCHED_NULL_DELETE_SCENARIO.replace("__APP__", json.dumps(app))
        res = _run_node_json(get_scheduler_app_client_js(), scenario)[0]
        self.assertEqual(res["applyCount"], 1)
        self.assertEqual(res["payload"]["patch"], {
            "scheduler_routing": {"default_preferred_pool": "pool-keep"}
        })
        self.assertNotIn("pool_preferred_models", res["payload"]["patch"])
        self.assertEqual(
            json.loads(res["modelsProjection"]),
            {"pool-old": ["m-old"], "pool-keep": ["m-keep"]},
        )

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_external_pool_update_syncs_readonly_projection_and_keeps_pool_draft(self) -> None:
        app = dict(_REAL_SCHED_APP)
        for recovery_mode in ("refresh", "event"):
            with self.subTest(recovery_mode=recovery_mode):
                scenario = (
                    _SCHED_PER_KEY_DELTA_SCENARIO
                    .replace("__APP__", json.dumps(app))
                    .replace("__RECOVERY_MODE__", json.dumps(recovery_mode))
                )
                res = _run_node_json(
                    get_scheduler_app_client_js(), scenario, _event_prelude()
                )[0]
                locked = res["locked"]
                self.assertTrue(locked["failed"], locked)
                self.assertEqual(locked["version"], "none")
                self.assertEqual(locked["poolInput"], "pool-draft")
                self.assertEqual(
                    json.loads(locked["modelsInput"]), {"pool-old": ["m-old"]}
                )
                recovered = res["afterRecovery"]
                self.assertTrue(recovered["recovered"], recovered)
                self.assertEqual(recovered["version"], "sha-2")
                self.assertEqual(recovered["poolInput"], "pool-draft")
                self.assertEqual(
                    json.loads(recovered["modelsInput"]), {"pool-old": ["m-updated"]}
                )
                self.assertEqual(
                    json.loads(recovered["modelsDisplay"]), {"pool-old": ["m-updated"]}
                )
                self.assertIn("检测到外部已更新默认偏好源池", recovered["feedback"])
                saved = res["afterSave"]
                self.assertEqual(saved["applyCount"], 1)
                self.assertEqual(saved["applyStatus"], 200)
                payload = saved["applyBodies"][0]
                self.assertEqual(payload["expected_sha256"], "sha-2")
                self.assertEqual(payload["patch"], {
                    "scheduler_routing": {"default_preferred_pool": "pool-draft"}
                })
                self.assertNotIn("pool_preferred_models", payload["patch"])
                self.assertEqual(saved["serverModels"], {"pool-old": ["m-updated"]})

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_partial_snapshot_503_preserves_pool_draft_and_refresh_recovers(self) -> None:
        scenario = _SCHED_PARTIAL_SNAPSHOT_503_RECOVERY_SCENARIO.replace(
            "__APP__", json.dumps(dict(_REAL_SCHED_APP))
        )
        res = _run_node_json(
            get_scheduler_app_client_js(), scenario, _config_applied_dispatch_prelude()
        )[0]
        locked = res["locked"]
        self.assertTrue(locked["failed"], locked)
        self.assertEqual(locked["version"], "none")
        self.assertTrue(locked["saveDisabled"])
        self.assertIn("快照同步失败", locked["feedback"])
        self.assertEqual(locked["poolInput"], "pool-draft")
        self.assertEqual(
            json.loads(locked["modelsInput"]),
            {"pool-old": ["m-updated"], "pool-new": ["m-new"]},
        )
        recovered = res["afterRecovery"]
        self.assertTrue(recovered["recovered"], recovered)
        self.assertEqual(recovered["version"], "sha-2")
        self.assertFalse(recovered["saveDisabled"])
        self.assertEqual(recovered["poolInput"], "pool-draft")
        self.assertEqual(
            json.loads(recovered["modelsInput"]),
            {"pool-old": ["m-updated"], "pool-new": ["m-new"]},
        )
        self.assertEqual(
            json.loads(recovered["modelsDisplay"]),
            {"pool-old": ["m-updated"], "pool-new": ["m-new"]},
        )
        self.assertIn("检测到外部已更新默认偏好源池", recovered["feedback"])
        self.assertIn("已保留你的草稿", recovered["feedback"])
        saved = res["afterSave"]
        self.assertEqual(saved["applyCount"], 1)
        self.assertEqual(saved["applyStatus"], 200)
        payload = saved["applyBodies"][0]
        self.assertEqual(payload["expected_sha256"], "sha-2")
        self.assertEqual(payload["patch"], {
            "scheduler_routing": {"default_preferred_pool": "pool-draft"}
        })
        self.assertNotIn("pool_preferred_models", payload["patch"])
        self.assertEqual(
            saved["serverModels"],
            {"pool-old": ["m-updated"], "pool-new": ["m-new"]},
        )

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_shell_present_forced_snapshot_503_clears_stale_sha(self) -> None:
        scenario = _SCHED_SHELL_STALE_SHA_503_SCENARIO.replace(
            "__APP__", json.dumps(dict(_REAL_SCHED_APP))
        )
        res = _run_node_json(
            get_scheduler_app_client_js(), scenario, _config_applied_dispatch_prelude()
        )[0]
        self.assertEqual(res["initial"]["version"], "sha-1")
        self.assertFalse(res["initial"]["saveDisabled"])
        self.assertTrue(res["failed"], res)
        self.assertEqual(res["version"], "none")
        self.assertTrue(res["saveDisabled"])
        self.assertIn("快照同步失败", res["feedback"])
        self.assertEqual(res["poolInput"], "pool-draft")
        self.assertEqual(json.loads(res["modelsInput"]), {})

    @unittest.skipUnless(_NODE, "node runtime is required for Scheduler UI regression tests")
    def test_node_preserve_drafts_recovery_clears_error_feedback_when_no_drift(self) -> None:
        scenario = _SCHED_RECOVERY_NO_DRIFT_FEEDBACK_SCENARIO.replace(
            "__APP__", json.dumps(dict(_REAL_SCHED_APP))
        )
        res = _run_node_json(get_scheduler_app_client_js(), scenario, _event_prelude())[0]
        locked = res["locked"]
        self.assertTrue(locked["failed"], locked)
        self.assertEqual(locked["version"], "none")
        self.assertIn("加载失败 (HTTP 503)", locked["feedback"])
        recovered = res["afterRecovery"]
        self.assertTrue(recovered["recovered"], recovered)
        self.assertEqual(recovered["version"], "sha-1")
        self.assertEqual(recovered["poolInput"], "pool-old")
        self.assertEqual(
            json.loads(recovered["modelsInput"]), {"pool-old": ["m-old"]}
        )
        self.assertEqual(
            recovered["feedback"], "已重新同步最新调度真源状态（草稿已保留）。"
        )
        self.assertIn("sched-feedback-ok", recovered["feedbackClass"])


class TestDashboardPluginsAndImportUI(unittest.TestCase):
    """Verify Plugins, Remote Import, Cost Placeholder, and GC UI contracts."""

    @unittest.skipUnless(_NODE, "node runtime is required")
    def test_ax1_11_gc_owner_details_clear_on_auth_failure(self) -> None:
        events = _event_prelude().replace("{ detail: detail }", "{ type: type, detail: detail }")
        result = _run_node_json(get_plugins_and_import_client_js(),
                                _AX1_GC_AUTH_SCENARIO, events)
        self.assertEqual(result, [{"ok": True}])

    def test_split_renderers_and_compatibility_aggregator(self) -> None:
        css = get_plugins_ui_css()
        plugins_card = render_plugins_card_html()
        import_card = render_remote_import_card_html()
        gc_card = render_gc_and_cost_card_html()
        bootstrap_card = render_bootstrap_eval_card_html()
        aggregated = render_plugins_and_import_html()
        self.assertIn("<style>", css)
        self.assertIn("plugins-management-card", plugins_card)
        self.assertIn("remote-import-card", import_card)
        self.assertIn("gc-and-cost-card", gc_card)
        self.assertIn("bootstrap-eval-card", bootstrap_card)
        for fragment in (css, plugins_card, import_card, gc_card, bootstrap_card):
            self.assertIn(fragment, aggregated)

    def test_html_cards_keep_settings_group_without_circled_prefixes(self) -> None:
        html = render_plugins_and_import_html()
        expected = {
            "plugins-management-card": "3",
            "remote-import-card": "4",
            "gc-and-cost-card": "5",
            "bootstrap-eval-card": "6",
        }
        for card_id, group in expected.items():
            tag = re.search(r'<section[^>]*id="' + card_id + r'"[^>]*>', html)
            self.assertIsNotNone(tag, card_id)
            self.assertIn('data-settings-group="' + group + '"', tag.group(0))
        for prefix in ("③", "④", "⑤", "⑥"):
            self.assertNotIn(prefix, html)
        for heading in ("插件与业务规范", "非侵入式本地检测与远程 Git 导入",
                        "成本/额度预留与状态健康/GC 回收", "自举评估与 L2 受控试用闭环"):
            self.assertIn("<h3>" + heading + "</h3>", html)

    def test_html_plugins_card_trellis_and_honest_notice(self) -> None:
        html = render_plugins_and_import_html()
        for marker in (
            "plugins-management-card", "project_spec.trellis", "trellis-index-preview",
            ".trellis/spec/", ".trellis/tasks/", "btn-toggle-trellis-plugin",
            "registered", "validated", "enabled", "draining", "disabled",
            "只读引用业务规范 · 绝不写入业务仓 hooks · 不替代跨家族审监",
        ):
            self.assertIn(marker, html)

    def test_html_remote_import_and_inspect_fields(self) -> None:
        html = render_plugins_and_import_html()
        for marker in (
            "remote-import-card", "inspect-project-path", "btn-inspect-project",
            "ownership_conflict", "zero_intrusion_eligible", "non_git_state_boundary",
            "import-remote-url", "import-dest-parent", "import-dest-name",
            "btn-import-remote",
            "仅支持 https/ssh 白名单主机 · 绝不接收/存储凭据 · 初次导入固定 observe 只读模式",
        ):
            self.assertIn(marker, html)

    def test_html_cost_unknown_and_two_step_gc_controls(self) -> None:
        html = render_plugins_and_import_html()
        for marker in (
            "gc-and-cost-card", "cost-prior-placeholder", "usage_source", "cost_usd",
            "public_prior", "unknown", "not_configured",
            "cost-token-summary", "cost-prior-detail", "gc-metrics-status",
            "gc-reclamation-panel", "resumable", "gc_candidate",
            "btn-gc-dry-run", "btn-gc-apply", "plan_digest",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("not_loaded_yet (Slice D)", html)
        self.assertNotIn("预留展示位", html)
        self.assertRegex(html, r'<button[^>]*id="btn-gc-apply"[^>]*\bdisabled\b')
        self.assertNotIn("$0.00", html)

    def test_js_payload_contracts_and_session_token_headers(self) -> None:
        js = get_plugins_and_import_client_js()
        self.assertIn("target_root: pathVal", js)
        self.assertNotIn("project_path", js)
        self.assertIn("repo_url: url", js)
        self.assertNotIn("remote_url", js)
        self.assertNotIn("initial_mode", js)
        self.assertIn("expected_sha256: state.projectSha", js)
        self.assertIn("expected_sha256", js)
        self.assertIn('meta[name="coop-session-token"]', js)
        self.assertIn("X-Synodx-Session-Token", js)
        self.assertIn("Authorization", js)
        self.assertIn("__coopCore", js)
        self.assertIn("core.authHeaders", js)
        self.assertIn("buildHeaders(true, etag)", js)
        self.assertIn("buildHeaders(false, null)", js)
        self.assertIn("inspectBtn.disabled = !isOwnerAllowed()", js)

    def test_js_contract_endpoints_digest_guard_and_ids(self) -> None:
        html = render_plugins_and_import_html()
        js = get_plugins_and_import_client_js()
        for marker in (
            "window.__coopPluginsImportUI", "reload", "AbortController", "reqSeq",
            "function esc(", "/api/v1/plugins", "/api/v1/projects/inspect",
            "/api/v1/projects/import-remote", "/api/v1/gc/plan", "/api/v1/gc/apply",
            "plan_digest", "project_spec.trellis", "observe", "unknown",
            "cost-token-summary", "cost-prior-detail", "gc-metrics-status",
            "not_configured", "load_error", "redacted",
        ):
            self.assertIn(marker, js)
        self.assertNotIn("not_loaded_yet (Slice D)", js)
        self.assertNotIn("预留展示位", js)
        self.assertNotIn("$0.00", js)
        html_ids = set(re.findall(r'id="([^"]+)"', html))
        js_ids = set(re.findall(r'byId\("([^"]+)"\)', js))
        self.assertEqual(sorted(js_ids - html_ids), [])
        self.assertTrue(js.lstrip().startswith("(function ()"))
        self.assertTrue(js.rstrip().endswith("})();"))

    def test_plugins_css_uses_standard_tokens_without_undefined_coop_vars(self) -> None:
        html = render_plugins_and_import_html()
        css = get_plugins_ui_css()
        js = get_plugins_and_import_client_js()
        self.assertNotIn("--coop-", css)
        self.assertNotIn("--coop-", html)
        self.assertNotIn("--coop-", js)
        self.assertEqual(_undefined_vars(css), set())
        self.assertEqual(_undefined_vars(html), set())

    @unittest.skipUnless(_NODE, "node runtime is required for Plugins UI regression tests")
    def test_plugins_js_passes_node_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plugins_ui.js"
            path.write_text(get_plugins_and_import_client_js(), encoding="utf-8")
            done = subprocess.run(
                [_NODE, "--check", str(path)], capture_output=True, text=True, timeout=60
            )
        self.assertEqual(done.returncode, 0, done.stderr)

    @unittest.skipUnless(_NODE, "node runtime is required for Plugins UI regression tests")
    def test_node_public_prior_states_and_gc_null_never_fake_zero(self) -> None:
        base = {"plugins": [], "project_sha256": "sha-1", "bootstrap_eval": None}
        cases = [
            dict(base, role="owner",
                 public_prior={"status": "loaded", "prior_version": "v1", "entry_count": 3},
                 token_summary={"tokens": {"total_tokens": 120, "input_tokens": 100,
                                           "output_tokens": 20}},
                 gc_health={"resumable_count": 2, "gc_candidate_count": 0,
                            "reclaimable_bytes": 1024, "metrics_status": "ok"}),
            dict(base, role="owner", public_prior={"status": "not_configured"},
                 gc_health={"resumable_count": None, "gc_candidate_count": None,
                            "reclaimable_bytes": None,
                            "metrics_status": "unknown_budget_exceeded"}),
            dict(base, role="owner",
                 public_prior={"status": "load_error", "error_code": "prior_corrupt"},
                 gc_health={"metrics_status": "unknown_budget_exceeded"}),
            dict(base, role="viewer", redacted=True,
                 public_prior={"status": "loaded", "prior_version": "v1", "entry_count": 3},
                 token_summary={"redacted": True, "token_coverage_bucket": "partial",
                                "total_count": 4},
                 gc_health={"resumable_count": 1, "metrics_status": "ok"}),
        ]
        scenario = _PLUGINS_PRIOR_GC_SCENARIO.replace("__CASES__", json.dumps(cases))
        loaded, unconfigured, broken, viewer = _run_node_json(
            get_plugins_and_import_client_js(), scenario)
        self.assertEqual(loaded["prior"], "loaded")
        self.assertIn("prior_version=v1", loaded["priorDetail"])
        self.assertIn("entries=3", loaded["priorDetail"])
        self.assertIn("120", loaded["tokenSummary"])
        self.assertEqual(loaded["resumable"], "2")
        self.assertEqual(loaded["candidates"], "0")
        self.assertEqual(unconfigured["prior"], "not_configured")
        for key in ("resumable", "candidates", "reclaimable"):
            self.assertEqual(unconfigured[key], "unknown", key)
        self.assertEqual(unconfigured["metricsStatus"], "unknown_budget_exceeded")
        self.assertNotIn("0", unconfigured["reclaimable"])
        self.assertEqual(broken["prior"], "load_error")
        self.assertIn("prior_corrupt", broken["priorDetail"])
        self.assertIn("quota-error", broken["priorClass"])
        self.assertIn("quota-error", broken["detailClass"])
        self.assertEqual(viewer["prior"], "loaded")
        self.assertIn("[redacted]", viewer["priorDetail"])
        self.assertIn("redacted", viewer["tokenSummary"])
        for row in (loaded, unconfigured, broken, viewer):
            self.assertNotEqual(row["costUsd"], "$0.00")

    @unittest.skipUnless(_NODE, "node runtime is required for Plugins UI regression tests")
    def test_node_non_owner_disables_inspect_and_owner_keeps_it_enabled(self) -> None:
        cases = [
            {"role": "owner", "plugins": [], "project_sha256": None},
            {"role": "operator", "plugins": [], "project_sha256": None},
            {"role": "viewer", "redacted": True, "plugins": [], "project_sha256": None},
        ]
        scenario = _PLUGINS_ACCESS_SCENARIO.replace("__CASES__", json.dumps(cases))
        results = _run_node_json(get_plugins_and_import_client_js(), scenario)
        self.assertFalse(results[0]["inspectDisabled"])
        self.assertFalse(results[0]["dryRunDisabled"])
        operator = results[1]
        self.assertFalse(operator["dryRunDisabled"])
        self.assertTrue(operator["inspectDisabled"])
        self.assertTrue(operator["toggleDisabled"])
        self.assertTrue(operator["importDisabled"])
        self.assertFalse(operator["noteHidden"])
        viewer = results[2]
        for key in ("inspectDisabled", "toggleDisabled", "importDisabled", "dryRunDisabled"):
            self.assertTrue(viewer[key], viewer)
        self.assertFalse(viewer["noteHidden"])

    @unittest.skipUnless(_NODE, "node runtime is required for Plugins UI regression tests")
    def test_node_operator_gc_dry_run_and_switch_failure_fail_closed(self) -> None:
        res = _run_node_json(get_plugins_and_import_client_js(), _PLUGINS_OPERATOR_GUARD_SCENARIO)[0]
        op = res["operatorState"]
        self.assertFalse(op["dryRunDisabled"])
        self.assertTrue(op["applyDisabled"])
        self.assertTrue(op["toggleDisabled"])
        self.assertTrue(op["inspectDisabled"])
        self.assertTrue(op["importDisabled"])
        self.assertFalse(op["noteHidden"])
        after = res["operatorAfter"]
        self.assertEqual(after["planCount"], 1)
        self.assertEqual(after["planBody"], {"project": "proj-op", "project_id": "proj-op"})
        self.assertEqual(after["applyCount"], 0)
        self.assertEqual(after["digest"], "digest-op")
        self.assertTrue(after["applyDisabled"])
        self.assertFalse(after["dryRunDisabled"])
        fail = res["failState"]
        for key in ("dryRunDisabled", "applyDisabled", "toggleDisabled",
                    "inspectDisabled", "importDisabled"):
            self.assertTrue(fail[key], key)
        self.assertFalse(fail["noteHidden"])
        self.assertEqual(fail["planCount"], 0)
        self.assertIn("viewer", fail["feedback"])

    @unittest.skipUnless(_NODE, "node runtime is required for Plugins UI regression tests")
    def test_node_plugins_fallback_auth_prefers_meta_session_token(self) -> None:
        res = _run_node_json(get_plugins_and_import_client_js(), _PLUGINS_HEADER_SCENARIO)[0]
        self.assertTrue(res["seen"])
        for call in res["seen"]:
            headers = call["headers"]
            self.assertEqual(headers.get("X-Synodx-Session-Token"), "meta-sess")
            self.assertEqual(headers.get("Authorization"), "Bearer dev-1")

    @unittest.skipUnless(_NODE, "node runtime is required for Plugins UI regression tests")
    def test_node_inspect_blocks_non_owner_and_stale_gc_dry_run_discarded(self) -> None:
        res = _run_node_json(
            get_plugins_and_import_client_js(), _PLUGINS_INSPECT_AND_GC_ISOLATION_SCENARIO
        )[0]
        self.assertEqual(res["inspectCalls"], 0)
        self.assertIn("仅 owner 可探测本地项目", res["inspectFeedback"])
        self.assertTrue(res["heldReady"])
        self.assertTrue(res["applyDisabledWhilePending"])
        self.assertEqual(res["afterSwitch"]["digest"], "none")
        self.assertTrue(res["afterSwitch"]["applyDisabled"])
        self.assertEqual(res["staleDigestText"], "none")
        self.assertTrue(res["applyDisabledFinal"])
        self.assertEqual(res["applyCalls"], 0)

    @unittest.skipUnless(_NODE, "node runtime is required for Plugins UI regression tests")
    def test_node_stale_gc_apply_response_discarded_after_project_switch(self) -> None:
        results = _run_node_json(
            get_plugins_and_import_client_js(), _PLUGINS_GC_APPLY_ISOLATION_SCENARIO
        )
        self.assertEqual([r["mode"] for r in results], ["success", "http_error", "reject"])
        for res in results:
            self.assertTrue(res["ready"], res)
            self.assertTrue(res["heldReady"], res)
            before = res["bCleanBefore"]
            self.assertEqual(before["digest"], "none")
            self.assertEqual(before["candidates"], "")
            self.assertEqual(before["feedback"], "")
            self.assertTrue(before["applyDisabled"])
            after = res["after"]
            self.assertEqual(after["digest"], "none", res)
            self.assertEqual(after["candidates"], "", res)
            self.assertEqual(after["feedback"], "", res)
            self.assertTrue(after["applyDisabled"], res)
            self.assertEqual(res["pluginGetsDelta"], 0, res)


class TestLayer6Constraints(unittest.TestCase):
    """Enforce stdlib-only Layer 6 purity and strict function line limits."""

    def test_ui_modules_are_stdlib_only_without_synodx_imports(self) -> None:
        stdlib_names = getattr(sys, "stdlib_module_names", None)
        for path in UI_MODULE_PATHS:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            roots = _imported_roots(tree)
            self.assertNotIn("synodx", roots, f"Forbidden import in {path.name}")
            self.assertNotIn("<relative>", roots, f"Relative import in {path.name}")
            if stdlib_names is not None:
                for root in roots:
                    self.assertIn(root, stdlib_names, f"Non-stdlib import {root} in {path.name}")

    def test_function_and_test_method_line_limits(self) -> None:
        for path in UI_MODULE_PATHS:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for fn in _iter_functions(tree):
                length = fn.end_lineno - fn.lineno + 1
                self.assertLessEqual(length, 100, f"{path.name}:{fn.name} has {length} lines")
        test_tree = ast.parse(TEST_FILE_PATH.read_text(encoding="utf-8"), filename=str(TEST_FILE_PATH))
        for fn in _iter_functions(test_tree):
            length = fn.end_lineno - fn.lineno + 1
            self.assertLessEqual(length, 100, f"{fn.name} has {length} lines")
            if fn.name.startswith("test_"):
                self.assertLessEqual(length, 60, f"{fn.name} has {length} lines")


if __name__ == "__main__":
    unittest.main()
