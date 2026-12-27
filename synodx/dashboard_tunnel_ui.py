"""Public-tunnel controls placed inside the mobile pairing card."""

_TUNNEL_BOX = r"""
<div id="mobile-tunnel-box">
  <h3>🌐 免 Tailscale 外网一键直连 (HTTPS)</h3>
  <label>通道 <select id="tunnel-provider"><option value="custom_ssh">custom_ssh</option><option value="localhost_run">localhost_run</option><option value="tailscale_serve">tailscale_serve (Tailnet HTTPS)</option><option value="tailscale_funnel">tailscale_funnel</option><option value="cloudflared">cloudflared</option></select></label>
  <div id="tunnel-custom-fields">
    <label>公网地址 <input id="tunnel-public-url" value="" placeholder="https://your-domain.example/coop" autocomplete="off"></label>
    <label>SSH 目标 <input id="tunnel-ssh-target" value="" placeholder="vps 或 user@your-domain.example" autocomplete="off"></label>
    <label>远端端口 <input id="tunnel-remote-port" value="18765" inputmode="numeric"></label>
    <label>绑定 <select id="tunnel-remote-bind"><option value="172.17.0.1">172.17.0.1 Docker 网桥</option><option value="127.0.0.1">127.0.0.1 宿主机直装 Nginx</option></select></label>
    <label><input id="tunnel-docker-nginx" type="checkbox" checked> Docker Nginx</label>
    <button id="btn-tunnel-nginx" type="button">生成 Nginx 片段</button>
    <button id="btn-tunnel-save" type="button">保存默认配置</button>
  </div>
  <button id="btn-tunnel-start" class="btn-primary" type="button">一键打通外网并生成二维码</button>
  <button id="btn-tunnel-stop" type="button">断开隧道</button>
  <span id="tunnel-status-badge" class="badge">tunnel down</span>
  <pre id="tunnel-nginx-output"></pre>
</div>
""".strip("\n")

_TUNNEL_JS = r"""
(function () {
  "use strict";
  var booted = false, dirty = false;
  function byId(id) { return document.getElementById(id); }
  function headers(json) {
    var out = {Accept: "application/json"}, node = document.querySelector('meta[name="coop-session-token"]');
    if (json) out["Content-Type"] = "application/json";
    if (node && node.content) out["X-Synodx-Session-Token"] = node.content;
    try {
      var device = sessionStorage.getItem("synodx_device_token");
      if (device) out.Authorization = "Bearer " + device;
    } catch (error) { return out; }
    return out;
  }
  function value(id) { var node = byId(id); return node ? String(node.value || "") : ""; }
  function payload() {
    var role = byId("pair-role"), docker = byId("tunnel-docker-nginx");
    return {
      provider: value("tunnel-provider") || "custom_ssh",
      public_base_url: value("tunnel-public-url"),
      ssh_target: value("tunnel-ssh-target"),
      remote_port: Number(value("tunnel-remote-port")) || 18765,
      remote_bind_host: value("tunnel-remote-bind") || "127.0.0.1",
      docker_nginx: !!(docker && docker.checked),
      role: role ? role.value : "owner"
    };
  }
  function post(url, body) {
    return fetch(url, {method: "POST", credentials: "same-origin", headers: headers(true), body: JSON.stringify(body)}).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok) throw new Error(data.error || ("http_" + response.status));
        return data;
      });
    });
  }
  function assignText(id, raw, force) {
    var node = byId(id);
    if (!node || raw === undefined || raw === null || String(raw) === "") return;
    if (force || !dirty || !String(node.value || "")) node.value = String(raw);
  }
  function applyPrefs(prefs, force) {
    var provider, bind, docker;
    if (!prefs || typeof prefs !== "object") return;
    provider = byId("tunnel-provider");
    if (provider && prefs.provider) provider.value = String(prefs.provider);
    assignText("tunnel-public-url", prefs.public_base_url, force);
    assignText("tunnel-ssh-target", prefs.ssh_target, force);
    assignText("tunnel-remote-port", prefs.remote_port, force);
    bind = byId("tunnel-remote-bind");
    if (bind && prefs.remote_bind_host) bind.value = String(prefs.remote_bind_host);
    docker = byId("tunnel-docker-nginx");
    if (docker && typeof prefs.docker_nginx === "boolean") docker.checked = prefs.docker_nginx;
    if (prefs.public_base_url) rememberEndpoint(String(prefs.public_base_url));
  }
  function paintStatus(body) {
    var badge = byId("tunnel-status-badge");
    if (!badge || !body) return;
    badge.textContent = body.active ? ("HTTPS " + (body.public_url || "up")) : "tunnel down";
    if (body.saved_prefs && typeof body.saved_prefs === "object") applyPrefs(body.saved_prefs, false);
  }
  function rememberEndpoint(url) {
    var select = byId("pair-endpoint-select"), found = null;
    if (!select || !url) return;
    Array.prototype.forEach.call(select.options, function (option) { if (option.value === url) found = option; });
    if (!found) {
      found = document.createElement("option");
      found.value = url;
      found.textContent = url;
      select.appendChild(found);
    }
    select.value = url;
  }
  function paintQuick(quick) {
    var host = byId("pair-qr-host"), svg, safe, row, link, raw, cid;
    if (!host || !quick) return;
    svg = String(quick.qr_svg || "");
    safe = svg.indexOf("<svg") >= 0 && svg.toLowerCase().indexOf("<script") < 0;
    host.innerHTML = safe ? svg : "";
    if (quick.scan_url) {
      row = document.createElement("p");
      link = document.createElement("a");
      raw = String(quick.scan_url);
      link.textContent = raw;
      if (/^https?:\/\//i.test(raw)) link.href = raw;
      row.appendChild(link);
      host.appendChild(row);
    }
    cid = byId("pair-cid");
    if (cid && quick.challenge_id && !cid.value) cid.value = String(quick.challenge_id);
  }
  function onStart() {
    return post("/api/v1/tunnel/start", payload()).then(function (body) {
      paintStatus(body);
      if (body.public_url) rememberEndpoint(String(body.public_url));
      paintQuick(body.quick_connect || {});
    });
  }
  function onStop() { return post("/api/v1/tunnel/stop", {}).then(paintStatus); }
  function onNginx() {
    return post("/api/v1/tunnel/nginx-snippet", payload()).then(function (body) {
      var out = byId("tunnel-nginx-output");
      if (out) out.textContent = String(body.nginx_conf || "");
    });
  }
  function onSave() {
    return post("/api/v1/tunnel/prefs", payload()).then(function (body) {
      var badge = byId("tunnel-status-badge"), saved = (body && body.saved_prefs) || {}, url;
      if (badge) badge.textContent = "默认地址已保存";
      applyPrefs(saved, true);
      url = saved.public_base_url || value("tunnel-public-url");
      if (url) rememberEndpoint(String(url));
      dirty = false;
    });
  }
  function fail(error) {
    var badge = byId("tunnel-status-badge");
    if (badge) badge.textContent = error && error.message ? error.message : "tunnel error";
  }
  function bind(id, fn) {
    var node = byId(id);
    if (node) node.addEventListener("click", function () { fn().catch(fail); });
  }
  function watchDirty(id) {
    var node = byId(id);
    if (node) node.addEventListener("input", function () { dirty = true; });
  }
  function boot() {
    if (booted) return;
    booted = true;
    bind("btn-tunnel-start", onStart);
    bind("btn-tunnel-stop", onStop);
    bind("btn-tunnel-nginx", onNginx);
    bind("btn-tunnel-save", onSave);
    watchDirty("tunnel-public-url");
    watchDirty("tunnel-ssh-target");
    watchDirty("tunnel-remote-port");
    fetch("/api/v1/tunnel/status", {credentials: "same-origin", headers: headers(false)}).then(function (response) {
      return response.ok ? response.json() : null;
    }).then(paintStatus).catch(function () {});
  }
  document.addEventListener("DOMContentLoaded", boot);
  if (document.readyState !== "loading") boot();
})();
""".strip("\n")


def render_mobile_tunnel_box_html() -> str:
    """Return the tunnel card nested inside the pairing pane."""
    return _TUNNEL_BOX


def get_tunnel_client_js() -> str:
    """Return the script that opens a tunnel and paints its pairing QR."""
    return _TUNNEL_JS
