"""Unified pool model controls across Control Center, CLI, and mobile executor."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from synodx.interfaces.cli.cli_commands import _allocate_options, execute_product_subcommand, register_product_subcommands
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.policy.config.layered_config_manager import PROJECT_COOP_CONFIG_SCHEMA, LayeredConfigError, apply_config_patch, load_effective_config, preview_config_patch
from synodx.orchestration.mobile.mobile_task_executor import _uses_model_slot, resolve_pool_model, select_turn_executor
from synodx.orchestration.mobile.mobile_task_turn_store import TaskTurnError

_SLOT_ARGS = [sys.executable, "-c", "pass", "{model}"]

# Test-only hook injected before the real client IIFE closes, so Node.js executes
# the shipped functions and state variables directly without altering the source.
_NODE_HOOK = r"""
  globalThis.__ccTest = {
    COARSE_ROLES, fillPolicy, poolControlHtml, poolAllowedRolesGroupHtml,
    rolesGroupChecked, rolesDetailHtml, tokenMatchesGroup, uncheckPoolRoleGroup,
    checkPoolRoleGroup, applyPoolRoleCheckbox, onMatrixInput,
    onPoolAllowedRolesTextChange, parsePoolAllowedRolesText,
    isValidRoleRule, normalizePoolAllowedRolesMap, buildFullPolicy,
    diffPolicy, onPreview, invalidatePreview,
    get roles() { return poolAllowedRoles; }, set roles(v) { poolAllowedRoles = v; },
    get bad() { return poolRolesBad; }, set bad(v) { poolRolesBad = v; },
    get hints() { return {...poolRolesHints}; },
    resetHints: () => { for (const k of Object.keys(poolRolesHints)) delete poolRolesHints[k]; },
    get loaded() { return loaded; }, set loaded(v) { loaded = v; },
    get baseSnap() { return baseSnap; }, set baseSnap(v) { baseSnap = v; },
    get lastPatch() { return lastPatch; }, get dirty() { return dirty; },
    policyHtml: () => byId("cc-model-policy-output")?.innerHTML || "",
    applyDisabled: () => byId("btn-model-policy-apply")?.disabled,
    text: () => byId("cfg-pool-allowed-roles")?.value,
  };
"""

_NODE_PRELUDE = r"""
"use strict";
const fs = require("fs"), vm = require("vm");
function makeEl(id) {
  return {
    id: id || "", value: "", checked: true, disabled: false, hidden: false,
    innerHTML: "", textContent: "", style: {}, _attrs: {},
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null; },
    setAttribute(k, v) { this._attrs[k] = String(v); },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k); },
    addEventListener() {}, querySelector() { return null; }, querySelectorAll() { return []; },
    closest() { return null; },
    classList: { toggle() {}, contains() { return false; }, add() {}, remove() {} },
  };
}
const els = new Map();
globalThis.document = {
  readyState: "loading", getElementById: (id) => els.get(id) || null,
  querySelector: () => null, querySelectorAll: () => [], addEventListener() {},
};
globalThis.window = {
  location: { search: "" }, addEventListener() {},
  localStorage: { getItem: () => null }, sessionStorage: { getItem: () => null },
};
globalThis.__ccFetchCalls = [];
globalThis.fetch = async (path, opts) => {
  globalThis.__ccFetchCalls.push({ path, body: opts && opts.body ? JSON.parse(opts.body) : null });
  return { ok: true, status: 200, json: async () => ({
    ok: true, base_sha256: "a".repeat(64), target_scope: "project",
    changed_fields: [], next_effective: {}, config_alignment_preview: {},
  }) };
};
const client = fs.readFileSync(process.argv[2], "utf8"), marker = "\n})();", idx = client.lastIndexOf(marker);
if (idx < 0) throw new Error("missing client IIFE end");
vm.runInThisContext(client.slice(0, idx) + globalThis.__CC_HOOK + client.slice(idx), { filename: "client.js" });
const T = globalThis.__ccTest;
"""

_NODE_DRIVER_HELPERS = r"""
function el(id) { if (!els.has(id)) els.set(id, makeEl(id)); return els.get(id); }
function setText(raw) { const n = el("cfg-pool-allowed-roles"); n.value = raw; T.onMatrixInput({ target: n }); }
function checkbox(pool, group, isChecked) {
  const n = makeEl("");
  n.checked = isChecked;
  n._attrs["data-pool"] = pool;
  n._attrs["data-pool-role"] = group;
  T.onMatrixInput({ target: n });
  return n;
}
function checked(pool) {
  const html = T.poolAllowedRolesGroupHtml(pool), out = [];
  const re = /data-pool-role="(EXEC|REVIEW|SUP|ADVISORY)"( checked)?/g;
  let match;
  while ((match = re.exec(html))) if (match[2]) out.push(match[1]);
  return out;
}
function detail(pool) { return T.rolesDetailHtml(pool).includes('data-pool-roles-detail="1"'); }
function baseline(map) {
  setText(JSON.stringify(map));
  T.baseSnap = { cfg: T.buildFullPolicy(), raw: {} };
  T.resetHints();
  return T.roles;
}
function fetchCalls() { return globalThis.__ccFetchCalls; }
el("cfg-pool-allowed-roles"); el("cc-model-policy-output"); el("btn-model-policy-apply");
T.loaded = true;
"""


def _run_js_state_scenario(scenario):
    """Run a scenario on the real client JS via Node.js and decode its JSON result."""
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not on PATH")
    client_js = get_control_center_client_js()
    with tempfile.TemporaryDirectory() as directory:
        client_path = Path(directory) / "client.js"
        client_path.write_text(client_js, encoding="utf-8")
        syntax = subprocess.run([node, "--check", str(client_path)], capture_output=True, text=True)
        if syntax.returncode != 0:
            raise AssertionError("node --check failed: " + syntax.stderr)
        harness = ("globalThis.__CC_HOOK = " + json.dumps(_NODE_HOOK) + ";\n"
                   + _NODE_PRELUDE + "\n" + _NODE_DRIVER_HELPERS + "\n"
                   + "(async () => {\n" + scenario + "\n})().catch((e) => { console.error(e); process.exit(1); });\n")
        harness_path = Path(directory) / "harness.js"
        harness_path.write_text(harness, encoding="utf-8")
        done = subprocess.run([node, str(harness_path), str(client_path)],
                              capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            raise AssertionError("node scenario failed: " + done.stderr)
        marker = "__RESULT__"
        line = next(row for row in done.stdout.splitlines() if row.startswith(marker))
        return json.loads(line[len(marker):])


class ControlCenterHttpTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("SYNODX_NO_BROWSER")
        os.environ["SYNODX_NO_BROWSER"] = "1"
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup)
        self.root = Path(self.temp.name)
        self.global_path = self.root / "global.json"
        self.project_path = self.root / "project.json"
        self.global_path.write_text(json.dumps({
            "schema": "user-global-config/1", "pool_usage_weights": {"pool-a": 1.0},
        }), encoding="utf-8")
        self.server, self.token = make_dashboard_server(
            self.root, port=0, global_config_path=self.global_path,
            project_config_path=self.project_path, session_token="test-session",
            registry_path=self.root / "registry.json")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%s" % self.server.server_port

    def _cleanup(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()
        if self._saved is None:
            os.environ.pop("SYNODX_NO_BROWSER", None)
        else:
            os.environ["SYNODX_NO_BROWSER"] = self._saved

    def _request(self, path, body=None):
        headers, data = {}, None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if body is not None:
            headers["X-Synodx-Session-Token"] = self.token
        request = Request(self.base + path, data=data, headers=headers)
        try:
            with urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def _preview(self, patch_body, scope="project"):
        return self._request("/api/v1/config/preview", {"patch": patch_body, "target_scope": scope})

    def _apply(self, patch_body, sha, scope="project"):
        return self._request("/api/v1/config/apply", {
            "patch": patch_body, "target_scope": scope, "expected_sha256": sha})

    def test_global_and_project_controls_round_trip_and_summary_effective_view(self):
        global_patch = {
            "cost_tolerance_ratio": 0.08,
            "advisory_paid_cost_cap_ratio": 0.22,
            "pool_model_controls": {"pool-g": {
                "denied_models": ["m-g"], "allowed_models": ["m-keep"], "default_auto_call": False}},
        }
        status, preview = self._preview(global_patch, "global")
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["next_provenance"]["pool_model_controls"], "global")
        self.assertEqual(preview["next_effective"]["cost_tolerance_ratio"], 0.08)
        self.assertEqual(preview["next_effective"]["advisory_paid_cost_cap_ratio"], 0.22)
        status, applied = self._apply(global_patch, preview["base_sha256"], "global")
        self.assertEqual((status, applied["applied"]), (200, True), applied)
        project_patch = {
            "cost_tolerance_ratio": 0.15,
            "advisory_paid_cost_cap_ratio": 0.30,
            "pool_model_controls": {"pool-a": {
                "denied_models": ["m-old", "m-extra"],
                "allowed_models": ["m-new-1", "m-new-2"],
                "default_auto_call": False}},
        }
        status, preview = self._preview(project_patch)
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["next_provenance"]["pool_model_controls"], "project")
        self.assertEqual(preview["next_effective"]["cost_tolerance_ratio"], 0.15)
        self.assertEqual(preview["next_effective"]["advisory_paid_cost_cap_ratio"], 0.30)
        status, applied = self._apply(project_patch, preview["base_sha256"])
        self.assertEqual((status, applied["applied"]), (200, True), applied)
        status, summary = self._request("/api/v1/control-center/summary")
        self.assertEqual(status, 200, summary)
        self.assertEqual(summary["provenance"]["pool_model_controls"], "project")
        self.assertEqual(summary["effective_config"]["cost_tolerance_ratio"], 0.15)
        self.assertEqual(summary["effective_config"]["advisory_paid_cost_cap_ratio"], 0.30)
        per_pool = summary["pool_model_controls_provenance"]
        self.assertEqual(per_pool["pool-g"], "global")
        self.assertEqual(per_pool["pool-a"], "project")
        controls = summary["effective_pool_model_controls"]
        self.assertEqual(controls["pool-a"], {
            "denied_models": ["m-old", "m-extra"],
            "allowed_models": ["m-new-1", "m-new-2"],
            "default_auto_call": False,
            "explicit_control": True,
        })
        self.assertEqual(controls["pool-g"], {
            "denied_models": ["m-g"],
            "allowed_models": ["m-keep"],
            "default_auto_call": False,
            "explicit_control": True,
        })
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["pool_model_controls"]["pool-a"]["default_auto_call"], False)
        self.assertEqual(saved["cost_tolerance_ratio"], 0.15)

    def test_invalid_control_config_fails_closed_with_code_and_error(self):
        cases = (
            ({"pool_model_controls": {"pool-a": {
                "denied_models": ["m-x"], "allowed_models": ["m-x"]}}},
             "pool_model_controls_conflict"),
            ({"pool_model_controls": {"pool-a": {"unknown_key": 1}}},
             "pool_model_controls_invalid"),
            ({"cost_tolerance_ratio": 0.9}, "cost_tolerance_invalid"),
            ({"advisory_paid_cost_cap_ratio": -0.1}, "advisory_paid_cost_cap_invalid"),
        )
        for patch_body, code in cases:
            with self.subTest(code=code):
                status, payload = self._preview(patch_body)
                self.assertEqual(status, 400, payload)
                self.assertEqual(payload.get("code"), code)
                self.assertEqual(payload.get("error"), code)
                self.assertIs(payload.get("ok"), False)
                status, payload = self._apply(patch_body, "0" * 64)
                self.assertEqual(status, 400, payload)
                self.assertEqual((payload.get("code"), payload.get("error")), (code, code))
        self.assertFalse(self.project_path.exists())

    def test_per_pool_provenance_maps_both_layers_and_default(self):
        global_patch = {
            "pool_gates": {"pool-plain": True},
            "pool_model_controls": {"pool-shared": {"denied_models": ["m-g"]}},
        }
        status, preview = self._preview(global_patch, "global")
        self.assertEqual(status, 200, preview)
        status, applied = self._apply(global_patch, preview["base_sha256"], "global")
        self.assertEqual((status, applied["applied"]), (200, True), applied)
        project_patch = {"pool_model_controls": {"pool-shared": {"denied_models": ["m-p"]}}}
        status, preview = self._preview(project_patch)
        self.assertEqual(status, 200, preview)
        status, applied = self._apply(project_patch, preview["base_sha256"])
        self.assertEqual((status, applied["applied"]), (200, True), applied)
        status, summary = self._request("/api/v1/control-center/summary")
        self.assertEqual(status, 200, summary)
        per_pool = summary["pool_model_controls_provenance"]
        self.assertEqual(per_pool["pool-shared"], "global+project")
        self.assertEqual(per_pool["pool-plain"], "default")

    def test_config_apply_os_error_never_leaks_local_path(self):
        secret = r"C:\secret\path\config.json"
        with patch("synodx.interfaces.dashboard.dashboard_server.apply_dashboard_config",
                   side_effect=PermissionError("denied: " + secret)):
            status, payload = self._apply({"cost_tolerance_ratio": 0.07}, "0" * 64)
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload, {"error": "config_io_error"})
        text = json.dumps(payload)
        self.assertNotIn("secret", text)
        self.assertNotIn("config.json", text)
        self.assertNotIn("denied", text)




class CliAllocationOptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest="command", required=True))
        self.parser = parser

    def _run(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(self.parser.parse_args(argv))
        return code, output.getvalue()

    def test_allocate_options_forwards_p1_values_from_effective_config(self):
        effective = {
            "cost_tolerance_ratio": 0.12, "cost_tolerance_abs": 0.5,
            "advisory_paid_cost_cap_ratio": 0.35,
            "deficit_decay_half_life_sec": 3600.0, "deficit_clamp_max": 3.5,
            "pool_usage_weights": {"pool-a": 2.0},
        }
        options = _allocate_options(
            SimpleNamespace(pool_weights=None, pool_limits=None),
            {"effective": effective}, ("REVIEW-1", "SUP-1"), None)
        for key in ("cost_tolerance_ratio", "cost_tolerance_abs",
                    "advisory_paid_cost_cap_ratio", "deficit_decay_half_life_sec",
                    "deficit_clamp_max"):
            self.assertEqual(options[key], effective[key])

    def test_allocate_options_selection_policy_p1_overrides_effective_defaults(self):
        effective = {
            "cost_tolerance_ratio": 0.05, "cost_tolerance_abs": 0.0,
            "advisory_paid_cost_cap_ratio": 0.20,
            "deficit_decay_half_life_sec": 86400.0, "deficit_clamp_max": 2.0,
        }
        selection = {
            "cost_tolerance_ratio": 0.22,
            "advisory_paid_cost_cap_ratio": 0.15,
            "pool_usage_weights": {},
            "cost_balance_mode": "weighted_then_cost",
            "explicit_cost_balance_mode": False,
        }
        effective_policy = {
            "cost_tolerance_ratio": 0.22,
            "advisory_paid_cost_cap_ratio": 0.15,
        }
        options = _allocate_options(
            SimpleNamespace(pool_weights=None, pool_limits=None),
            {"effective": effective}, ("REVIEW-1", "SUP-1"),
            selection, effective_policy=effective_policy)
        self.assertEqual(options["cost_tolerance_ratio"], 0.22)
        self.assertEqual(options["advisory_paid_cost_cap_ratio"], 0.15)
        self.assertEqual(options["cost_tolerance_abs"], 0.0)

    def test_allocate_command_passes_p1_values_to_allocator(self):
        (self.root / "coordination").mkdir()
        (self.root / "coordination" / "project-config.json").write_text(json.dumps({
            "schema": "project-coop-config/1", "project_id": "sample",
            "quorum_min_reviewers": 2, "quorum_min_supervisors": 1,
            "cost_tolerance_ratio": 0.11, "cost_tolerance_abs": 0.25,
            "advisory_paid_cost_cap_ratio": 0.4,
            "deficit_decay_half_life_sec": 7200.0, "deficit_clamp_max": 4.0,
        }), encoding="utf-8")
        candidates = self.root / "candidates.json"
        candidates.write_text(json.dumps({"candidates": []}), encoding="utf-8")
        sentinel = {"exec_assignments": {}, "audit_assignments": {}}
        with patch("synodx.interfaces.cli.cli_commands.allocate_diverse_topology",
                   return_value=sentinel) as allocate:
            code, text = self._run(
                "allocate", "--candidates", str(candidates), "--now-ts", "1000",
                "--project-root", str(self.root))
        self.assertEqual(code, 0, text)
        kwargs = allocate.call_args.kwargs
        self.assertEqual(kwargs["cost_tolerance_ratio"], 0.11)
        self.assertEqual(kwargs["cost_tolerance_abs"], 0.25)
        self.assertEqual(kwargs["advisory_paid_cost_cap_ratio"], 0.4)
        self.assertEqual(kwargs["deficit_decay_half_life_sec"], 7200.0)
        self.assertEqual(kwargs["deficit_clamp_max"], 4.0)

    def test_config_show_preview_set_round_trip_pool_controls_and_p1(self):
        patch_body = {
            "pool_model_controls": {"pool-a": {
                "denied_models": ["m-bad"], "allowed_models": ["m-ok"], "default_auto_call": False}},
            "cost_tolerance_ratio": 0.14,
            "advisory_paid_cost_cap_ratio": 0.31,
        }
        common = ("--project", str(self.root), "--patch-json", json.dumps(patch_body))
        code, text = self._run("config", "preview", *common)
        self.assertEqual(code, 0, text)
        preview = json.loads(text)
        self.assertEqual(preview["next_effective"]["cost_tolerance_ratio"], 0.14)
        self.assertEqual(preview["next_effective"]["pool_model_controls"]["pool-a"]["allowed_models"], ["m-ok"])
        code, text = self._run("config", "set", *common, "--no-cas")
        self.assertEqual(code, 0, text)
        code, text = self._run("config", "show", "--project", str(self.root))
        self.assertEqual(code, 0, text)
        effective = json.loads(text)["effective"]
        self.assertEqual(effective["pool_model_controls"]["pool-a"]["denied_models"], ["m-bad"])
        self.assertIs(effective["pool_model_controls"]["pool-a"]["default_auto_call"], False)
        self.assertEqual(effective["advisory_paid_cost_cap_ratio"], 0.31)

    def test_config_preview_conflict_fails_closed(self):
        patch_json = json.dumps({"pool_model_controls": {"pool-a": {
            "denied_models": ["m-x"], "allowed_models": ["m-x"]}}})
        code, text = self._run("config", "preview", "--project", str(self.root),
                               "--patch-json", patch_json)
        self.assertEqual(code, 2, text)
        payload = json.loads(text)
        self.assertIs(payload["ok"], False)
        self.assertEqual(payload["code"], "pool_model_controls_conflict")


def _mobile_config(**extra):
    config = {
        "enforce_pool_gates": True, "default_pool_enabled": True, "pool_gates": {},
        "pool_usage_weights": {}, "pool_include_models": {}, "pool_exclude_models": {},
        "pool_preferred_models": {},
    }
    config.update(extra)
    return config


def _slotted_entry(pool):
    return {"pool": pool, "argv_template": list(_SLOT_ARGS), "skip_which_check": True}


class MobileExecutorPoolControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _select(self, config, entries, role="EXEC-E1"):
        return select_turn_executor(
            self.root, executors=entries, effective_config=_mobile_config(**config),
            candidate_models=["m1"], role=role)

    def test_default_auto_call_false_rejects_automatic_selection(self):
        entries = [_slotted_entry("pool-a")]
        config = {"pool_model_controls": {"pool-a": {"default_auto_call": False}}}
        with self.assertRaises(TaskTurnError) as caught:
            self._select(config, entries)
        self.assertEqual(caught.exception.code, "no_eligible_executor")

    def test_profile_binding_allows_only_target_pool(self):
        entries = [_slotted_entry("pool-a"), _slotted_entry("pool-b")]
        config = {
            "pool_model_controls": {
                "pool-a": {"default_auto_call": False},
                "pool-b": {"default_auto_call": False},
            },
            "role_model_bindings": {"EXEC-E1": "profile:pool-a:m1"},
        }
        chosen = self._select(config, entries)
        self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("pool-a", "m1"))
        entry_b = _slotted_entry("pool-b")
        self.assertIsNone(resolve_pool_model(
            "pool-b", entry_b, _mobile_config(**config), candidate_models=["m1"], role="EXEC-E1"))

    def test_model_binding_never_grants_default_auto_call_in_same_name_pools(self):
        entries = [_slotted_entry("pool-a"), _slotted_entry("pool-b")]
        config = {
            "pool_model_controls": {
                "pool-a": {"default_auto_call": False},
                "pool-b": {"default_auto_call": False},
            },
            "role_model_bindings": {"EXEC-E1": "model:m1"},
        }
        with self.assertRaises(TaskTurnError) as caught:
            self._select(config, entries)
        self.assertEqual(caught.exception.code, "no_eligible_executor")

    def test_other_role_cannot_borrow_pool_binding(self):
        entries = [_slotted_entry("pool-a")]
        config = {
            "pool_model_controls": {"pool-a": {"default_auto_call": False}},
            "role_model_bindings": {"EXEC-E1": "profile:pool-a:m1"},
        }
        with self.assertRaises(TaskTurnError) as caught:
            self._select(config, entries, role="EXEC-E2")
        self.assertEqual(caught.exception.code, "no_eligible_executor")

    def test_explicit_binding_still_blocked_by_deny_and_allowlist(self):
        binding = {"role_model_bindings": {"EXEC-E1": "profile:pool-a:m1"}}
        denied = {"pool_model_controls": {"pool-a": {"denied_models": ["m1"]}}, **binding}
        allowed = {"pool_model_controls": {"pool-a": {"allowed_models": ["m2"]}}, **binding}
        for config in (denied, allowed):
            with self.subTest(config=config):
                with self.assertRaises(TaskTurnError) as caught:
                    self._select(config, [_slotted_entry("pool-a")])
                self.assertEqual(caught.exception.code, "no_eligible_executor")

    def test_optional_entry_respects_pool_model_controls(self):
        entry = {"pool": "pool-a", "skip_which_check": True,
                 "argv_template": [sys.executable, "-c", "pass"]}
        self.assertFalse(_uses_model_slot(entry))
        cases = (
            {"pool_model_controls": {"pool-a": {"default_auto_call": False}}},
            {"pool_model_controls": {"pool-a": {"allowed_models": ["m1"]}}},
            {"pool_model_controls": {"pool-a": {
                "denied_models": ["m1"], "allowed_models": ["m1"]}}},
        )
        for config in cases:
            with self.subTest(config=config):
                with self.assertRaises(TaskTurnError) as caught:
                    select_turn_executor(
                        self.root, executors=[entry],
                        effective_config=_mobile_config(**config),
                        require_bound_model=False)
                self.assertEqual(caught.exception.code, "no_eligible_executor")

    def test_fixed_model_entry_respects_default_auto_and_explicit_binding(self):
        entry = {"pool": "pool-a", "model_id": "m1", "skip_which_check": True,
                 "argv_template": [sys.executable, "-c", "pass", "{model}"]}
        denied = _mobile_config(pool_model_controls={"pool-a": {"default_auto_call": False}})
        self.assertIsNone(resolve_pool_model("pool-a", entry, denied, role="EXEC-E1"))
        allowed = _mobile_config(
            pool_model_controls={"pool-a": {"default_auto_call": False}},
            role_model_bindings={"EXEC-E1": "profile:pool-a:m1"})
        self.assertEqual(resolve_pool_model("pool-a", entry, allowed, role="EXEC-E1"), "m1")

    def test_fixed_model_without_slot_default_deny_and_pool_binding_allow(self):
        entry = {"pool": "pool-a", "model_id": "m1", "skip_which_check": True,
                 "argv_template": [sys.executable, "-c", "pass", "m1"]}
        self.assertFalse(_uses_model_slot(entry))
        config = {"pool_model_controls": {"pool-a": {"default_auto_call": False}}}
        denied = _mobile_config(**config)
        self.assertIsNone(resolve_pool_model("pool-a", entry, denied, role="EXEC-E1"))
        with self.assertRaises(TaskTurnError) as caught:
            self._select(config, [entry])
        self.assertEqual(caught.exception.code, "no_eligible_executor")
        bound = {**config, "role_model_bindings": {"EXEC-E1": "profile:pool-a:m1"}}
        allowed = _mobile_config(**bound)
        self.assertEqual(resolve_pool_model("pool-a", entry, allowed, role="EXEC-E1"), "m1")
        chosen = self._select(bound, [entry])
        self.assertEqual((chosen["pool"], chosen["resolved_model"]), ("pool-a", "m1"))
        self.assertIsNone(resolve_pool_model(
            "pool-b", {**entry, "pool": "pool-b"}, allowed, role="EXEC-E1"))






class ControlCenterPoolRoleBackendTests(unittest.TestCase):
    """§3.6 items 5-6: real Python backend round-trip and fail-closed duplicate keys."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.global_path = self.root / "global.json"
        self.project_path = self.root / "project.json"
        self.global_path.write_text(json.dumps({
            "schema": "user-global-config/1", "pool_usage_weights": {"p": 1.0},
        }), encoding="utf-8")

    def _persist(self, roles):
        self.project_path.write_text(json.dumps({
            "schema": PROJECT_COOP_CONFIG_SCHEMA, "pool_allowed_roles": roles,
        }), encoding="utf-8")

    def _kwargs(self):
        return {"global_config_path": self.global_path,
                "project_config_path": self.project_path}

    def _effective_roles(self):
        eff = load_effective_config(self.root, **self._kwargs())
        return eff["effective"].get("pool_allowed_roles", {})

    def test_fixture_a_delete_trimmed_key_via_null_allows_all_roles(self):
        self._persist({" p ": ["EXEC"]})
        patch = {"pool_allowed_roles": {"p": None}}
        preview = preview_config_patch(self.root, patch, **self._kwargs())
        self.assertEqual(preview["next_effective"].get("pool_allowed_roles", {}), {})
        applied = apply_config_patch(self.root, patch, expected_sha256=preview["base_sha256"],
                                     **self._kwargs())
        self.assertTrue(applied["applied"])
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertNotIn("pool_allowed_roles", saved)
        self.assertNotIn(" p ", self._effective_roles())
        self.assertNotIn("p", self._effective_roles())

    def test_fixture_b_update_trimmed_key_leaves_single_clean_key(self):
        self._persist({" p ": ["EXEC"]})
        patch = {"pool_allowed_roles": {"p": ["EXEC", "SUP"]}}
        preview = preview_config_patch(self.root, patch, **self._kwargs())
        self.assertEqual(preview["next_effective"]["pool_allowed_roles"],
                         {"p": ["EXEC", "SUP"]})
        applied = apply_config_patch(self.root, patch, expected_sha256=preview["base_sha256"],
                                     **self._kwargs())
        self.assertTrue(applied["applied"])
        saved = json.loads(self.project_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["pool_allowed_roles"], {"p": ["EXEC", "SUP"]})
        self.assertNotIn(" p ", saved["pool_allowed_roles"])
        self.assertEqual(self._effective_roles(), {"p": ["EXEC", "SUP"]})

    def test_same_patch_duplicate_trimmed_keys_fail_closed(self):
        cases = (
            {"p": ["EXEC"], " p ": []},
            {" p ": [], "p": ["EXEC"]},
            {"p": ["EXEC"], " p ": None},
        )
        self._persist({" p ": ["EXEC"]})
        original = self.project_path.read_text(encoding="utf-8")
        for duplicate in cases:
            patch = {"pool_allowed_roles": duplicate}
            with self.subTest(patch=duplicate):
                for fn, extra in ((preview_config_patch, {}),
                                  (apply_config_patch, {"require_cas": False})):
                    with self.assertRaises(LayeredConfigError) as caught:
                        fn(self.root, patch, **extra, **self._kwargs())
                    self.assertEqual(caught.exception.code, "pool_allowed_roles_invalid")
                self.assertEqual(self.project_path.read_text(encoding="utf-8"), original)
                self.assertEqual(self._effective_roles(), {"p": ["EXEC"]})


if __name__ == "__main__":
    unittest.main()
