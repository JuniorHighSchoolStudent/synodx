"""Tier-override and quorum editing in the control center via CAS writes."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_ui_assets import render_dashboard_html

_CANONICAL_TIER_LABELS = {
    "tier_s1": "S1 · 顶级旗舰",
    "tier_s2": "S2 · 次级审监",
    "tier_s3": "S3 · 基础审监",
    "tier_e1": "E1 · 复杂架构",
    "tier_e2": "E2 · 标准实现",
    "tier_e3": "E3 · 轻量高频",
}


class TierQuorumHttpTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("SYNODX_NO_BROWSER")
        os.environ["SYNODX_NO_BROWSER"] = "1"
        self.temp = TemporaryDirectory()
        self.addCleanup(self.tearDown)
        self.root = Path(self.temp.name)
        self.global_path = self.root / "global.json"
        self.project_path = self.root / "project.json"
        self.global_path.write_text(json.dumps({
            "pool_usage_weights": {"pool-alpha": 1.0}}), encoding="utf-8")
        self.server, self.token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_path, session_token="test-session",
            registry_path=self.root / "registry.json")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%s" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()
        if self._saved is None:
            os.environ.pop("SYNODX_NO_BROWSER", None)
            return
        os.environ["SYNODX_NO_BROWSER"] = self._saved

    def _request(self, path, body=None, token=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        request = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=30) as response:
                return response.status, response.read().decode("utf-8")
        except HTTPError as error:
            return error.code, error.read().decode("utf-8")

    def _preview(self, patch):
        status, raw = self._request("/api/v1/config/preview",
                                    {"patch": patch, "target_scope": "project"},
                                    self.token)
        return status, json.loads(raw)

    def _apply(self, patch, sha):
        status, raw = self._request("/api/v1/config/apply",
                                    {"patch": patch, "target_scope": "project",
                                     "expected_sha256": sha}, self.token)
        return status, json.loads(raw)

    def test_tier_override_edit_round_trip(self):
        patch = {"model_tier_overrides": {"model-a": "tier_e2",
                                          "model-b": "tier_s1"}}
        status, preview = self._preview(patch)
        self.assertEqual(status, 200)
        self.assertEqual(preview["next_effective"]["model_tier_overrides"],
                         {"model-a": "tier_e2", "model-b": "tier_s1"})
        status, applied = self._apply(patch, preview["base_sha256"])
        self.assertEqual((status, applied["applied"]), (200, True))
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["model_tier_overrides"],
                         {"model-a": "tier_e2", "model-b": "tier_s1"})
        status, raw = self._request("/api/v1/control-center/summary")
        summary = json.loads(raw)
        self.assertEqual(summary["effective_config"]["model_tier_overrides"],
                         {"model-a": "tier_e2", "model-b": "tier_s1"})

    def test_cas_conflict_rejects_stale_write(self):
        patch = {"model_tier_overrides": {"model-a": "tier_e2"}}
        status, preview = self._preview(patch)
        stale_sha = "0" * 64
        status, rejected = self._apply(patch, stale_sha)
        self.assertEqual(status, 409)
        self.assertEqual(rejected, {"error": "config_cas_conflict"})
        self.assertFalse(self.project_path.exists() and
                         "model_tier_overrides" in self.project_path.read_text(
                             encoding="utf-8"))
        status, applied = self._apply(patch, preview["base_sha256"])
        self.assertEqual(status, 200)
        conflict_patch = {"model_tier_overrides": {"model-a": "tier_s1"}}
        status, rejected = self._apply(conflict_patch, preview["base_sha256"])
        self.assertEqual(status, 409)
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["model_tier_overrides"], {"model-a": "tier_e2"})

    def test_quorum_edit_round_trip_and_lower_bound(self):
        patch = {"quorum_min_reviewers": 4, "quorum_min_supervisors": 3}
        status, preview = self._preview(patch)
        self.assertEqual(status, 200)
        self.assertEqual(preview["next_effective"]["quorum_min_reviewers"], 4)
        self.assertEqual(preview["next_effective"]["quorum_min_supervisors"], 3)
        status, applied = self._apply(patch, preview["base_sha256"])
        self.assertEqual(status, 200)
        status, raw = self._request("/api/v1/control-center/summary")
        effective = json.loads(raw)["effective_config"]
        self.assertEqual((effective["quorum_min_reviewers"],
                          effective["quorum_min_supervisors"]), (4, 3))
        status, rejected = self._preview({"quorum_min_reviewers": 1})
        self.assertEqual(status, 400)
        self.assertEqual(rejected, {"error": "quorum_invalid"})
        status, rejected = self._preview({"quorum_min_supervisors": 0})
        self.assertEqual(status, 400)
        self.assertEqual(rejected, {"error": "quorum_invalid"})


class TierQuorumScriptTests(unittest.TestCase):
    def test_panel_and_script_wire_tier_and_quorum(self):
        html = render_dashboard_html("session", "sample-repo")
        for item in ('id="cfg-quorum-reviewers"', 'id="cfg-quorum-supervisors"',
                     'data-tier-override="1"', "执行档", "审监档", "分级未知",
                     "自动（探针）", "审监、成本与排序策略", 'id="cc-quorum-source"',
                     "quorum_min_reviewers，下限 2", "quorum_min_supervisors，下限 1",
                     "Credit 消耗倍率"):
            self.assertIn(item, html)
        for tier, label in _CANONICAL_TIER_LABELS.items():
            self.assertIn(f"{label} ({tier})", html)
            self.assertIn(f'data-credit-tier="{tier}"', html)
        self.assertNotIn('data-credit-tier="tier_s"', html)
        script = get_control_center_client_js()
        for item in ("model_tier_overrides: readTierOverrides()",
                     "quorum_min_reviewers", "quorum_min_supervisors",
                     'select[data-tier-override="1"]',
                     'node.hasAttribute("data-tier-override")',
                     'node.hasAttribute("data-quorum")',
                     "tier-pill exec", "tier-pill audit", "来源层：评审席=",
                     "readQuorumPatch()",
                     'model_credit_multipliers: readCreditMultipliers()',
                     'data-credit-model="1"',
                     'node.hasAttribute("data-credit-model")',
                     'node.hasAttribute("data-credit-tier")',
                     "function normalizeTierValue", "function tierDisplayLabel",
                     "function withTierTaxonomyVersion",
                     "tier_taxonomy_version: 2"):
            self.assertIn(item, script)
        for tier, label in _CANONICAL_TIER_LABELS.items():
            self.assertIn(f'{tier}: "{label} ({tier})"', script)

    def test_client_js_passes_node_check(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not on PATH")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "client.js"
        path.write_text(get_control_center_client_js(), encoding="utf-8")
        done = subprocess.run([node, "--check", str(path)],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


_PROBE_HEAD = r"""
function El(id) { this.id = id; this.value = ""; this.checked = false; this.disabled = false; this.hidden = false; this.textContent = ""; this.innerHTML = ""; this.attrs = {}; this.listeners = {}; }
El.prototype.getAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? String(this.attrs[name]) : null; };
El.prototype.hasAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); };
El.prototype.addEventListener = function (type, fn) { this.listeners[type] = fn; };
El.prototype.closest = function () { return null; };
El.prototype.querySelector = function () { return null; };
El.prototype.querySelectorAll = function () { return []; };
El.prototype.replaceChildren = function () {};
function tierSelect(pool, model, value) { const el = new El("tier-" + model); el.attrs["data-tier-override"] = "1"; el.attrs["data-pool"] = pool; el.attrs["data-model"] = model; el.value = value; return el; }
const tierSelects = [tierSelect("pool-a", "model-a", "tier_e1"), tierSelect("pool-a", "model-b", "")];
const byIdMap = {};
["cc-pool-model-matrix", "cc-model-policy-output", "discovered-models-body", "cc-quorum-source", "btn-model-policy-preview", "btn-model-policy-apply"].forEach((id) => { byIdMap[id] = new El(id); });
byIdMap["cfg-pool-preferred-models"] = new El("cfg-pool-preferred-models"); byIdMap["cfg-pool-preferred-models"].value = "{}";
byIdMap["cfg-role-model-bindings"] = new El("cfg-role-model-bindings"); byIdMap["cfg-role-model-bindings"].value = "{}";
["cfg-include-models", "cfg-exclude-models", "cfg-ranking-preference", "cfg-allowed-sources"].forEach((id) => { byIdMap[id] = new El(id); });
byIdMap["cfg-quorum-reviewers"] = new El("cfg-quorum-reviewers"); byIdMap["cfg-quorum-reviewers"].value = "4";
byIdMap["cfg-quorum-supervisors"] = new El("cfg-quorum-supervisors"); byIdMap["cfg-quorum-supervisors"].value = "3";
const document = {readyState: "complete", getElementById: function (id) { return byIdMap[id] || null; }, querySelector: function () { return null; }, querySelectorAll: function (sel) { return sel === 'select[data-tier-override="1"]' ? tierSelects : []; }, addEventListener: function () {}};
const localStorage = {getItem: function () { return ""; }}; const sessionStorage = localStorage;
const window = {location: {search: ""}, dispatchEvent: function () {}};
const summary = {project_sha256: "a".repeat(64), global_sha256: "b".repeat(64), provenance: {quorum_min_reviewers: "project", quorum_min_supervisors: "default"}, discovery: {models: [{pool: "pool-a", model_id: "model-a", origin_family: "f", capability_tier: "tier_e2", model_source: "official", available: true}, {pool: "pool-a", model_id: "model-b", origin_family: "f", capability_tier: "tier_s1", model_source: "official", available: true}], pools: [{pool: "pool-a", enabled: true}]}, effective_config: {ranking_preference: "capability_first", allowed_model_sources: ["official", "custom"], include_models: [], exclude_models: [], pool_include_models: {}, pool_exclude_models: {}, pool_preferred_models: {}, pool_gates: {}, pool_usage_weights: {}, role_model_bindings: {}, model_tier_overrides: {"model-a": "tier_e1"}, quorum_min_reviewers: 3, quorum_min_supervisors: 2}};
const captured = [];
const fetch = async function (path, opts) { const body = opts && opts.body ? JSON.parse(opts.body) : null; if (String(path).indexOf("preview") >= 0) { captured.push(body); return {ok: true, json: async function () { return {base_sha256: "c".repeat(64), changed_fields: []}; }}; } return {ok: true, json: async function () { return summary; }}; };
"""

_PROBE_TAIL = r"""
(async function () {
  const waitFor = async (fn) => { for (let i = 0; i < 50; i += 1) { const found = fn(); if (found) return found; await new Promise((resolve) => setTimeout(resolve, 15)); } throw new Error("timeout"); };
  await waitFor(() => byIdMap["cc-quorum-source"].textContent);
  byIdMap["cfg-quorum-reviewers"].value = "4";
  byIdMap["cfg-quorum-supervisors"].value = "3";
  byIdMap["btn-model-policy-preview"].listeners["click"]();
  await waitFor(() => captured.length >= 1);
  console.log(JSON.stringify({patch: captured[0].patch, matrix: byIdMap["cc-pool-model-matrix"].innerHTML, source: byIdMap["cc-quorum-source"].textContent}));
})().catch(function (error) { console.error(String(error && error.stack || error)); process.exit(1); });
"""


class TierQuorumBehaviorTests(unittest.TestCase):
    def test_preview_patch_carries_tier_overrides_and_quorum(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not on PATH")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "probe.js"
        path.write_text(_PROBE_HEAD + get_control_center_client_js() + _PROBE_TAIL,
                        encoding="utf-8")
        done = subprocess.run([node, str(path)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr or done.stdout)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["patch"]["model_tier_overrides"],
                         {"model-a": "tier_e1", "model-b": None})
        self.assertEqual(payload["patch"]["quorum_min_reviewers"], 4)
        self.assertEqual(payload["patch"]["quorum_min_supervisors"], 3)
        self.assertEqual(payload["patch"]["tier_taxonomy_version"], 2)
        self.assertEqual(payload["source"], "来源层：评审席=project · 监督席=default")
        matrix = payload["matrix"]
        self.assertIn('执行档 E1 · 复杂架构 (tier_e1)', matrix)
        self.assertIn('审监档 S1 · 顶级旗舰 (tier_s1)', matrix)
        for item in ('data-tier-override="1"', "自动（探针）",
                     'data-model="model-a"', "model-a", "model-b"):
            self.assertIn(item, matrix)
        for tier, label in _CANONICAL_TIER_LABELS.items():
            self.assertIn(f'<option value="{tier}">{label} ({tier})</option>', matrix)


if __name__ == "__main__":
    unittest.main()
