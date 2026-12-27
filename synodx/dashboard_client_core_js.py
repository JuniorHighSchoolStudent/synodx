"""Layer 6 pure asset module for the shared dashboard client runtime core.

Standard library only, zero internal imports. The returned script is a
self-contained IIFE that idempotently mounts ``window.__coopCore``.
"""

__all__ = ["get_client_core_js"]

_CLIENT_CORE_JS = r"""
(function () {
  "use strict";

  if (typeof window === "undefined") {
    return;
  }
  if (window.__coopCore) {
    return;
  }

  var scopes = {};
  var cleanups = [];

  function readMetaSessionToken() {
    try {
      if (typeof document === "undefined" || !document.querySelector) { return ""; }
      var node = document.querySelector('meta[name="coop-session-token"]');
      if (node && node.content != null) {
        var value = String(node.content).trim();
        if (value) { return value; }
      }
    } catch (_err) {
      /* meta read is best effort */
    }
    return "";
  }

  function safeGet(storage, key) {
    try {
      return storage && typeof storage.getItem === "function"
        ? (storage.getItem(key) || "")
        : "";
    } catch (_err) {
      return "";
    }
  }

  function readSessionToken() {
    var meta = readMetaSessionToken();
    if (meta) { return meta; }
    var fromGlobal = window.coop_session_token;
    if (fromGlobal != null && String(fromGlobal).trim()) {
      return String(fromGlobal).trim();
    }
    var local = safeGet(window.localStorage, "coop_session_token");
    if (local) { return String(local).trim(); }
    var session = safeGet(window.sessionStorage, "coop_session_token");
    if (session) { return String(session).trim(); }
    return "";
  }

  function readDeviceToken() {
    var local = safeGet(window.localStorage, "synodx_device_token");
    if (local) { return String(local).trim(); }
    var session = safeGet(window.sessionStorage, "synodx_device_token");
    if (session) { return String(session).trim(); }
    return "";
  }

  function authHeaders(opts) {
    var options = opts || {};
    var headers = { Accept: "application/json" };
    if (options.json) { headers["Content-Type"] = "application/json"; }
    if (options.ifMatch) { headers["If-Match"] = String(options.ifMatch); }
    var session = readSessionToken();
    if (session) { headers["X-Synodx-Session-Token"] = session; }
    var device = readDeviceToken();
    if (device) { headers["Authorization"] = "Bearer " + device; }
    return headers;
  }

  function requestJson(method, url, opts) {
    var options = opts || {};
    var scopeKey = options.scopeKey != null ? String(options.scopeKey) : "";
    var hasScope = scopeKey !== "";
    var seq = 0;
    var controller = null;
    var externalSignal = options.signal || null;
    var timer = null;

    if (hasScope) {
      var previous = scopes[scopeKey];
      if (previous && previous.controller && typeof previous.controller.abort === "function") {
        previous.controller.abort();
      }
      seq = (previous ? previous.seq : 0) + 1;
      controller = typeof AbortController === "function" ? new AbortController() : null;
      scopes[scopeKey] = { seq: seq, controller: controller };
    } else if (!externalSignal && typeof AbortController === "function") {
      controller = new AbortController();
    }

    var signal = externalSignal || (controller ? controller.signal : undefined);
    var timeoutMs = typeof options.timeoutMs === "number" && isFinite(options.timeoutMs) && options.timeoutMs > 0
      ? options.timeoutMs
      : 8000;
    if (controller && !externalSignal && typeof setTimeout === "function") {
      timer = setTimeout(function () { controller.abort(); }, timeoutMs);
    }

    function finish(entry) {
      if (timer !== null && typeof clearTimeout === "function") { clearTimeout(timer); }
      return entry;
    }

    function stale() {
      return hasScope && Boolean(scopes[scopeKey]) && scopes[scopeKey].seq !== seq;
    }

    var fetchOptions = {
      method: String(method || "GET").toUpperCase(),
      credentials: "same-origin",
      headers: authHeaders({
        json: options.body !== undefined && options.body !== null,
        ifMatch: options.ifMatch
      })
    };
    if (signal) { fetchOptions.signal = signal; }
    if (options.body !== undefined && options.body !== null) {
      fetchOptions.body = typeof options.body === "string"
        ? options.body
        : JSON.stringify(options.body);
    }

    return fetch(url, fetchOptions).then(function (resp) {
      return resp.text().then(function (text) {
        var data = null;
        if (text) {
          try { data = JSON.parse(text); } catch (_err) { data = { raw: text }; }
        }
        return finish({
          ok: Boolean(resp.ok),
          status: resp.status,
          headers: resp.headers,
          data: data,
          aborted: Boolean(signal && signal.aborted),
          stale: stale()
        });
      });
    }).catch(function (err) {
      return finish({
        ok: false,
        status: 0,
        headers: null,
        data: null,
        aborted: Boolean((signal && signal.aborted) || (err && err.name === "AbortError")),
        stale: stale(),
        error: err
      });
    });
  }

  function registerCleanup(fn) {
    if (typeof fn === "function") { cleanups.push(fn); }
  }

  function runCleanups() {
    var list = cleanups.slice();
    cleanups = [];
    for (var i = 0; i < list.length; i += 1) {
      try { list[i](); } catch (_err) { /* keep other cleanups running */ }
    }
  }

  if (typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", runCleanups);
    window.addEventListener("beforeunload", runCleanups);
  }

  window.__coopCore = {
    readSessionToken: readSessionToken,
    readDeviceToken: readDeviceToken,
    authHeaders: authHeaders,
    requestJson: requestJson,
    registerCleanup: registerCleanup
  };
})();
"""


def get_client_core_js() -> str:
    """Return the self-contained shared client core IIFE script."""
    return _CLIENT_CORE_JS
