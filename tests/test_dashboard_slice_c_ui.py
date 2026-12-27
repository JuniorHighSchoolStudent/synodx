"""Real Node-execution and architecture tests for Slice C Dashboard UI wiring."""

from __future__ import annotations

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
    render_plugins_and_import_html,
)
from synodx.dashboard_session_ui import (
    get_session_manager_client_js,
    render_session_manager_pane_html,
)
from synodx.dashboard_trace_ui import (
    get_trace_timeline_client_js,
    render_trace_timeline_pane_html,
)

_ROOT = Path(__file__).resolve().parent.parent
_TEST_FILE = Path(__file__).resolve()
_UI_MODULES = (
    _ROOT / "synodx" / "dashboard_plugins_ui.py",
    _ROOT / "synodx" / "dashboard_session_ui.py",
    _ROOT / "synodx" / "dashboard_trace_ui.py",
)
_NODE = shutil.which("node")
_STDLIB_NAMES = getattr(sys, "stdlib_module_names", frozenset({"__future__"}))

_NODE_HARNESS = r"""
const __els = {};
function __makeEl(id) {
  const el = {
    id: id || "",
    _html: "",
    _text: "",
    style: {},
    attributes: {},
    listeners: {},
    hidden: false,
    disabled: false,
    checked: false,
    value: "",
    className: "",
    classList: { add: function () {}, remove: function () {}, toggle: function () {}, contains: function () { return false; } },
    setAttribute: function (k, v) { this.attributes[k] = String(v); },
    getAttribute: function (k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
    addEventListener: function (type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    appendChild: function () {},
    remove: function () {},
    click: function () {},
    querySelectorAll: function () { return []; },
    closest: function () { return null; },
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
function __jsonResponse(payload) {
  return {
    ok: true,
    status: 200,
    headers: { get: function (name) { return name === "ETag" ? "etag-1" : null; } },
    text: function () { return Promise.resolve(JSON.stringify(payload)); },
    json: function () { return Promise.resolve(payload); }
  };
}
global.window = global;
global.document = {
  readyState: "complete",
  cookie: "",
  getElementById: function (id) { return __el(id); },
  querySelector: function (sel) { return sel.indexOf("meta") === 0 ? { content: "" } : null; },
  querySelectorAll: function () { return []; },
  addEventListener: function () {},
  createElement: function (tag) { return __makeEl(tag); },
  body: { appendChild: function () {}, removeChild: function () {} }
};
global.localStorage = { getItem: function () { return null; }, setItem: function () {} };
global.sessionStorage = { getItem: function () { return null; }, setItem: function () {} };
"""

_PLUGINS_SCENARIO = r"""
const PAYLOADS = __PAYLOADS__;
(async function () {
  try {
    const results = [];
    for (let i = 0; i < PAYLOADS.length; i++) {
      const payload = PAYLOADS[i];
      global.fetch = function () { return Promise.resolve(__jsonResponse(payload)); };
      await window.__coopPluginsImportUI.reload("proj-demo");
      results.push({
        usage_source: __read("cost-usage-source"),
        cost_source: __read("cost-source-value"),
        coverage: __read("cost-coverage-value"),
        usd: __read("cost-usd-value"),
        pools: __read("pool-quotas-list"),
        drift: __read("roster-drift-alerts")
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SESSION_SCENARIO = r"""
const CASES = __CASES__;
(async function () {
  try {
    const results = [];
    for (let i = 0; i < CASES.length; i++) {
      const item = CASES[i];
      global.fetch = function (url) {
        if (String(url).indexOf("/api/v1/sessions?") === 0) {
          return Promise.resolve(__jsonResponse(item.list));
        }
        return Promise.resolve(__jsonResponse(item.detail));
      };
      await window.__coopSessionUI.reload("proj-demo");
      await window.__coopSessionUI.selectSession(item.sessionId || "sess-demo");
      results.push({
        list: __read("session-list-items"),
        header: __read("session-detail-header"),
        models: __read("session-sub-models"),
        stage: __read("session-sub-stage"),
        messages: __read("session-sub-messages")
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_TRACE_SCENARIO = r"""
const CASES = __CASES__;
(async function () {
  try {
    const results = [];
    for (let i = 0; i < CASES.length; i++) {
      const item = CASES[i];
      global.fetch = function () { return Promise.resolve(__jsonResponse(item.payload)); };
      window.__coopTraceUI.setViewMode("legacy");
      await window.__coopTraceUI.reload("proj-demo");
      const canvas = __el("trace-tracks-canvas");
      const bar = { getAttribute: function (k) { return k === "data-span-id" ? item.spanId : null; } };
      const evt = { target: { closest: function (sel) { return sel === ".trace-bar" ? bar : null; } } };
      const listeners = canvas.listeners.click || [];
      for (let j = 0; j < listeners.length; j++) { listeners[j](evt); }
      results.push({
        inspector: __el("trace-span-inspector").innerHTML,
        canvas: __el("trace-tracks-canvas").innerHTML,
        loadMoreDisabled: Boolean(__el("trace-load-more").disabled),
        status: __read("trace-status-text")
      });
    }
    console.log(JSON.stringify(results));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_SESSION_DEFAULT_PROJECT_SCENARIO = r"""
(async function () {
  try {
    await new Promise(function (resolve) { setTimeout(resolve, 30); });
    const afterAuto = {
      urls: global.__fetchUrls.slice(),
      status: __read("session-list-status"),
      list: __read("session-list-items")
    };
    const root = __el("session-manager-panel");
    const btn = __el("session-refresh-btn");
    btn.id = "session-refresh-btn";
    const evt = { target: { closest: function () { return btn; } } };
    const listeners = root.listeners.click || [];
    for (let j = 0; j < listeners.length; j++) { listeners[j](evt); }
    await new Promise(function (resolve) { setTimeout(resolve, 30); });
    console.log(JSON.stringify([{
      afterAuto: afterAuto,
      afterRefresh: { urls: global.__fetchUrls.slice(), status: __read("session-list-status") }
    }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
})();
"""

_PLUGINS_SWITCH_FAIL_SCENARIO = r"""
const PAYLOAD_A = __PAYLOAD_A__;
(async function () {
  try {
    let mode = "A";
    global.fetch = function () {
      if (mode === "A") { return Promise.resolve(__jsonResponse(PAYLOAD_A)); }
      return Promise.resolve({
        ok: false,
        status: 500,
        headers: { get: function () { return null; } },
        text: function () { return Promise.resolve(JSON.stringify({ error: "boom" })); },
        json: function () { return Promise.resolve({ error: "boom" }); }
      });
    };
    await window.__coopPluginsImportUI.reload("proj-A");
    const before = {
      usd: __read("cost-usd-value"),
      pools: __read("pool-quotas-list"),
      drift: __read("roster-drift-alerts")
    };
    mode = "B";
    await window.__coopPluginsImportUI.reload("proj-B");
    const after = {
      usage_source: __read("cost-usage-source"),
      cost_source: __read("cost-source-value"),
      usd: __read("cost-usd-value"),
      coverage: __read("cost-coverage-value"),
      pools: __read("pool-quotas-list"),
      drift: __read("roster-drift-alerts")
    };
    console.log(JSON.stringify([{ before: before, after: after }]));
  } catch (err) {
    console.error(err && err.stack || String(err));
    process.exit(1);
  }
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


def _check_js_balanced(source: str) -> None:
    """Validate balanced JS delimiters while skipping comments, strings, and regexes."""
    pairs = {")": "(", "]": "[", "}": "{"}
    regex_prev = set("(,=:[!&|?{};\n")
    stack: list[str] = []
    i, n, prev_sig, prev_word = 0, len(source), "\n", ""
    while i < n:
        ch, nxt = source[i], source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i = source.find("\n", i + 2)
            if i == -1:
                break
            prev_sig, prev_word = "\n", ""
            continue
        if ch == "/" and nxt == "*":
            end = source.find("*/", i + 2)
            if end == -1:
                raise AssertionError("Unterminated JS block comment")
            i = end + 2
            continue
        if ch in ("'", '"'):
            quote, i = ch, i + 1
            while i < n and source[i] != quote:
                i += 2 if source[i] == "\\" else 1
            if i >= n:
                raise AssertionError(f"Unterminated JS string ({quote})")
            i, prev_sig, prev_word = i + 1, quote, ""
            continue
        if ch == "/" and (prev_sig in regex_prev or prev_word == "return"):
            i += 1
            in_class = False
            while i < n:
                ch2 = source[i]
                if ch2 == "\n":
                    raise AssertionError("Unterminated JS regex literal")
                if ch2 == "\\":
                    i += 2
                    continue
                if ch2 == "[":
                    in_class = True
                elif ch2 == "]":
                    in_class = False
                elif ch2 == "/" and not in_class:
                    break
                i += 1
            if i >= n:
                raise AssertionError("Unterminated JS regex literal")
            i += 1
            while i < n and source[i].isalpha():
                i += 1
            prev_sig, prev_word = "/", ""
            continue
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack.pop() != pairs[ch]:
                raise AssertionError(f"Unbalanced JS delimiter {ch!r} at {i}")
        if ch.isalpha() or ch == "_":
            start = i
            while i < n and (source[i].isalnum() or source[i] == "_"):
                i += 1
            prev_word, prev_sig = source[start:i], "w"
            continue
        if ch == "\n" or not ch.isspace():
            prev_sig, prev_word = ch, ""
        i += 1
    if stack:
        raise AssertionError(f"Unclosed JS delimiters: {stack}")


def _run_node_json(module_js: str, scenario: str, prelude: str = "") -> list[dict]:
    script = _NODE_HARNESS + "\n" + prelude + "\n" + module_js + "\n" + scenario
    with tempfile.TemporaryDirectory() as tmp:
        runner = Path(tmp) / "runner.js"
        runner.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [_NODE, str(runner)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    if proc.returncode != 0:
        raise AssertionError(f"node failed ({proc.returncode}): {proc.stderr}")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError(f"node produced no output: {proc.stderr}")
    return json.loads(lines[-1])


def _run_plugins(payloads: list[dict]) -> list[dict]:
    scenario = _PLUGINS_SCENARIO.replace("__PAYLOADS__", json.dumps(payloads))
    return _run_node_json(get_plugins_and_import_client_js(), scenario)


def _run_sessions(cases: list[dict]) -> list[dict]:
    scenario = _SESSION_SCENARIO.replace("__CASES__", json.dumps(cases))
    return _run_node_json(get_session_manager_client_js(), scenario)


def _run_trace(cases: list[dict]) -> list[dict]:
    scenario = _TRACE_SCENARIO.replace("__CASES__", json.dumps(cases))
    return _run_node_json(get_trace_timeline_client_js(), scenario)


def _session_list_row(session_id: str, bucket: str = "active") -> dict:
    return {
        "session_id": session_id,
        "project_id": "proj-demo",
        "title": "Demo Session",
        "lifecycle_bucket": bucket,
        "updated_at": "2026-12-18T00:00:00Z",
        "turn_count": 2,
    }


def _trace_payload(span: dict, span_id: str) -> dict:
    return {
        "spans": [dict(span, span_id=span_id)],
        "tracks": [{"track_id": "cli_dispatch", "label": "CLI Dispatch"}],
        "flows": [],
        "pagination": {"has_more": False, "next_cursor": None, "drifted": False},
        "diagnostics": {},
    }


def _kv_row(html_text: str, field: str) -> str:
    match = re.search(
        r'<div class="trace-kv-row" data-field="' + re.escape(field) + r'">.*?</div>',
        html_text,
        re.S,
    )
    return match.group(0) if match else ""


class SliceCUiStaticChecks(unittest.TestCase):
    """Pure AST and static contract checks for the three Layer 6 UI modules."""

    def test_modules_are_stdlib_only_without_internal_imports(self) -> None:
        for path in _UI_MODULES:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            roots = _imported_roots(tree)
            self.assertNotIn("synodx", roots, path.name)
            self.assertNotIn("<relative>", roots, path.name)
            for root in roots:
                self.assertIn(root, _STDLIB_NAMES, f"Non-stdlib import {root} in {path.name}")

    def test_js_delimiters_balanced_and_function_line_limits(self) -> None:
        for js in (
            get_plugins_and_import_client_js(),
            get_session_manager_client_js(),
            get_trace_timeline_client_js(),
        ):
            _check_js_balanced(js)
        for path in (*_UI_MODULES, _TEST_FILE):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for fn in _iter_functions(tree):
                length = (fn.end_lineno or fn.lineno) - fn.lineno + 1
                self.assertLessEqual(length, 100, f"{path.name}:{fn.name} has {length} lines")

    def test_html_and_js_expose_new_slice_c_slots(self) -> None:
        plugins_html = render_plugins_and_import_html()
        for marker in ("cost-source-value", "cost-coverage-value", "pool-quotas-panel",
                       "pool-quotas-list", "roster-drift-alerts", "cost-usd-value"):
            self.assertIn(marker, plugins_html)
        trace_html = render_trace_timeline_pane_html()
        for marker in ("skipped_preferred", "roster_drift_alerts",
                       "cost_quota_policy_source", 'data-field="why"'):
            self.assertIn(marker, trace_html)
        self.assertIn("rotation-lineage", get_session_manager_client_js())


@unittest.skipUnless(_NODE, "node runtime is required for Slice C UI execution tests")
class SliceCPluginsUiNodeTests(unittest.TestCase):
    """Execute dashboard_plugins_ui JS against real C1 payload shapes."""

    def test_owner_payload_renders_trusted_cost_quotas_and_alerts(self) -> None:
        payload = {
            "redacted": False, "role": "owner", "viewer": False,
            "cost_summary": {
                "cost_source": "pricing_table", "usage_source": "runtime_reported",
                "known_cost_usd": 0.0425, "known_count": 3, "total_count": 4,
                "cost_coverage_ratio": 0.75,
            },
            "pool_quotas": {
                "schema": "cost-quota-ledger/1", "ledger_present": True,
                "ledger_corrupt": False,
                "pools": {
                    "pool-alpha": {"status": "ok", "remaining_ratio": 0.8},
                    "pool-beta": {"status": "low", "remaining_ratio": 0.2, "quota_low": True},
                    "pool-gamma": {"status": "hard_exhausted", "remaining_ratio": 0.0,
                                   "quota_exhausted": True},
                    "pool-unknown": {"status": "unknown", "remaining_ratio": None},
                },
                "quota_low_pools": ["pool-beta"],
                "quota_exhausted_pools": ["pool-gamma"],
            },
            "roster_drift_alerts": [{
                "pool": "pool-beta", "model": "model-x",
                "code": "drift_model_removed", "reasons": ["missing_from_probe"],
            }],
        }
        res = _run_plugins([payload])[0]
        self.assertEqual(res["cost_source"], "pricing_table")
        self.assertEqual(res["usage_source"], "runtime_reported")
        self.assertEqual(res["coverage"], "75% (3/4)")
        self.assertEqual(res["usd"], "$0.0425")
        pools = res["pools"]
        self.assertIn('data-quota-status="ok"', pools)
        self.assertIn('data-quota-status="low"', pools)
        self.assertIn('data-quota-status="exhausted"', pools)
        self.assertIn('data-quota-status="unknown"', pools)
        self.assertNotIn("hard_exhausted", pools)
        unknown_row = pools.split("<code>pool-unknown</code>", 1)[1].split("</div>", 1)[0]
        self.assertIn("remaining: unknown", unknown_row)
        self.assertNotIn("0%", unknown_row)
        self.assertIn("drift_model_removed", res["drift"])
        self.assertIn("missing_from_probe", res["drift"])

    def test_unknown_cost_never_fabricates_zero_dollars(self) -> None:
        cases = [
            {"cost_source": "unknown", "usage_source": "unknown",
             "known_cost_usd": None, "cost_coverage_ratio": None},
            {"cost_source": "pricing_table", "usage_source": "unknown",
             "known_cost_usd": 0.0, "known_count": 1, "total_count": 1,
             "cost_coverage_ratio": 1.0},
            {"cost_source": "unknown", "usage_source": "runtime_reported",
             "known_cost_usd": 0.0},
        ]
        results = _run_plugins([{"cost_summary": item} for item in cases])
        for res in results:
            self.assertEqual(res["usd"], "unknown")
            self.assertNotIn("$0.0000", json.dumps(res))

    def test_corrupt_ledger_and_empty_quota_states_are_honest(self) -> None:
        payloads = [
            {"pool_quotas": {"ledger_present": False, "ledger_corrupt": True, "pools": {}}},
            {"pool_quotas": {"ledger_present": False, "ledger_corrupt": False, "pools": {}}},
        ]
        corrupt, empty = _run_plugins(payloads)
        self.assertIn("ledger_corrupt", corrupt["pools"])
        self.assertIn("not_configured_or_unknown", empty["pools"])

    def test_viewer_redaction_renders_counts_only_and_no_leaks(self) -> None:
        viewer_payload = {
            "redacted": True, "role": "viewer", "viewer": True,
            "cost_summary": {
                "cost_source": "partial", "usage_source": "runtime_reported",
                "cost_coverage_bucket": "partial", "has_known_cost": True,
                "total_count": 4, "redacted": True, "known_cost_usd": 9.99,
            },
            "pool_quotas": {
                "status": "low", "pool_count": 4, "low_count": 1,
                "exhausted_count": 1, "redacted": True,
                "pools": {"secret-pool": {"status": "ok", "remaining_ratio": 0.5}},
            },
            "roster_drift_alerts": {
                "alert_count": 2, "has_drift_alert": True, "redacted": True,
                "models": ["secret-model"], "pools": ["secret-pool"],
            },
        }
        omitted = dict(viewer_payload)
        del omitted["roster_drift_alerts"]
        res, res_omitted = _run_plugins([viewer_payload, omitted])
        self.assertEqual(res["usd"], "redacted")
        self.assertEqual(res["coverage"], "partial (total: 4) [redacted]")
        self.assertIn("status: low", res["pools"])
        self.assertIn("pool_count: 4", res["pools"])
        self.assertIn("low_count: 1", res["pools"])
        self.assertIn("exhausted_count: 1", res["pools"])
        self.assertIn("alert_count: 2", res["drift"])
        self.assertIn("has_drift_alert: true", res["drift"])
        combined = json.dumps(res)
        for secret in ("9.99", "$", "secret-pool", "secret-model"):
            self.assertNotIn(secret, combined)
        self.assertEqual(res_omitted["drift"], "已脱敏")

    def test_xss_payloads_in_pool_names_and_alerts_are_escaped(self) -> None:
        payload = {
            "pool_quotas": {
                "ledger_present": True, "ledger_corrupt": False,
                "pools": {"<img src=x onerror=alert(1)>": {"status": "ok", "remaining_ratio": 0.5}},
            },
            "roster_drift_alerts": [{
                "pool": "<script>alert(1)</script>", "model": "<img src=x>",
                "code": "<b>bad</b>", "reasons": ["<script>evil()</script>", "safe-reason"],
            }],
        }
        res = _run_plugins([payload])[0]
        combined = res["pools"] + res["drift"]
        self.assertNotIn("<script>", combined)
        self.assertNotIn("<img", combined)
        self.assertIn("&lt;script&gt;", combined)
        self.assertIn("&lt;img", combined)
        self.assertIn("&lt;b&gt;bad&lt;/b&gt;", combined)
        self.assertIn("safe-reason", combined)

    def test_r2_m02_switching_to_failing_project_clears_stale_observability(self) -> None:
        payload_a = {
            "redacted": False, "role": "owner", "viewer": False,
            "cost_summary": {
                "cost_source": "pricing_table", "usage_source": "runtime_reported",
                "known_cost_usd": 0.0246, "known_count": 1, "total_count": 1,
                "cost_coverage_ratio": 1.0,
            },
            "pool_quotas": {
                "ledger_present": True, "ledger_corrupt": False,
                "pools": {"poolA": {"status": "ok", "remaining_ratio": 0.45}},
            },
            "roster_drift_alerts": [{
                "pool": "poolA", "model": "modelA", "code": "drift_model_removed",
            }],
        }
        scenario = _PLUGINS_SWITCH_FAIL_SCENARIO.replace("__PAYLOAD_A__", json.dumps(payload_a))
        res = _run_node_json(get_plugins_and_import_client_js(), scenario)[0]
        self.assertIn("$0.0246", res["before"]["usd"])
        self.assertIn("45%", res["before"]["pools"])
        self.assertIn("poolA", res["before"]["drift"])
        after = res["after"]
        self.assertEqual(after["usage_source"], "unknown")
        self.assertEqual(after["cost_source"], "unknown")
        self.assertEqual(after["usd"], "unknown")
        self.assertEqual(after["coverage"], "unknown")
        for stale in ("$0.0246", "poolA", "modelA", "45%"):
            self.assertNotIn(stale, json.dumps(after), stale)
        self.assertIn("unknown", after["pools"])
        self.assertIn("unknown", after["drift"])


@unittest.skipUnless(_NODE, "node runtime is required for Slice C UI execution tests")
class SliceCSessionUiNodeTests(unittest.TestCase):
    """Execute dashboard_session_ui JS against real C1 session payloads."""

    def _owner_detail(self) -> dict:
        return {
            "session_id": "sess-demo", "project_id": "proj-demo",
            "title": "Demo Session", "lifecycle_bucket": "resumable",
            "content_redacted": False, "authorized_for_content": True,
            "semantic_checkpoint": {
                "status": "ready", "checkpoint_id": "cp-42", "anchor_id": "anchor-7",
                "execution_anchor_digest": "digest-abc", "workspace_head": "head1234",
                "worktree_path": "/tmp/worktree",
                "satisfied_criteria": ["tests_pass", "review_pass"],
                "open_gaps": ["docs_pending"], "open_findings": ["F-1"],
                "summary_text": "checkpoint summary text",
                "next_recommended_action": "run verify",
                "verified_at": "2026-12-18T00:00:00Z",
                "created_at": "2026-12-17T00:00:00Z",
            },
            "rotation_lineage": {
                "supersedes_session_id": "sess-old", "superseded_by": "sess-new",
                "rotation_id": "rot-9", "rotation_meta": {"reason": "full"},
                "compensation_reason": "context_full",
            },
            "linked_turns": [
                {
                    "task_id": "t1", "configured_model": "model-a",
                    "selected_model": "model-b", "observed_model_id": "model-b-001",
                    "duration_ms": 123.0, "status": "ok",
                    "token_usage": {
                        "schema": "runtime-token-usage/1", "usage_source": "runtime_reported",
                        "input_tokens": 120, "cached_input_tokens": 20,
                        "output_tokens": 30, "reasoning_tokens": 5, "total_tokens": 150,
                    },
                    "cost_estimate": {
                        "schema": "cost-estimate/1", "usage_source": "runtime_reported",
                        "cost_source": "pricing_table", "cost_usd": 0.0123,
                    },
                },
                {
                    "task_id": "t2", "status": "failed",
                    "token_usage": {"schema": "runtime-token-usage/1",
                                    "usage_source": "unknown", "input_tokens": None},
                    "cost_estimate": {"schema": "cost-estimate/1", "usage_source": "unknown",
                                      "cost_source": "unknown", "cost_usd": None},
                },
            ],
        }

    def test_owner_checkpoint_rotation_and_structured_usage_render(self) -> None:
        case = {"list": {"sessions": [_session_list_row("sess-demo", "resumable")]},
                "detail": self._owner_detail()}
        res = _run_sessions([case])[0]
        self.assertIn("badge-resumable", res["list"])
        self.assertIn("badge-resumable", res["header"])
        models = res["models"]
        self.assertNotIn("[object Object]", models)
        self.assertNotIn("$0.0000", models)
        for token in ("in:120", "cached:20", "out:30", "reasoning:5", "total:150",
                      "runtime_reported", "$0.0123", "pricing_table"):
            self.assertIn(token, models)
        stage = res["stage"]
        for token in ("cp-42", "anchor-7", "head1234", "2026-12-18T00:00:00Z",
                      "checkpoint summary text", "run verify", "tests_pass",
                      "review_pass", "docs_pending", "F-1", "session-rotation-card",
                      'data-section="rotation-lineage"', "sess-old", "sess-new",
                      "rot-9", "context_full"):
            self.assertIn(token, stage)

    def test_store_corrupt_and_not_produced_yet_are_honest(self) -> None:
        cases = []
        for status in ("store_corrupt", "not_produced_yet"):
            detail = self._owner_detail()
            detail["semantic_checkpoint"] = {"status": status}
            detail["rotation_lineage"] = {}
            cases.append({"list": {"sessions": [_session_list_row("sess-demo")]},
                          "detail": detail})
        corrupt, pending = _run_sessions(cases)
        self.assertIn("store_corrupt", corrupt["stage"])
        self.assertIn("store_corrupt", corrupt["messages"] + corrupt["stage"])
        self.assertIn("not_produced_yet", pending["stage"])
        self.assertNotIn("store_corrupt", pending["stage"])

    def test_viewer_redaction_counts_only_and_no_secret_leaks(self) -> None:
        detail = {
            "session_id": "sess-demo", "project_id": "proj-demo",
            "lifecycle_bucket": "active", "content_redacted": True,
            "authorized_for_content": False, "caller_role": "viewer", "redacted": True,
            "semantic_checkpoint": {
                "status": "ready", "checkpoint_id": "cp-42", "satisfied_count": 2,
                "open_gap_count": 1, "open_finding_count": 3, "redacted": True,
                "workspace_head": "SECRET-HEAD", "worktree_path": "SECRET-PATH",
                "summary_text": "SECRET-SUMMARY", "satisfied_criteria": ["SECRET-CRITERION"],
            },
            "rotation_lineage": {
                "has_rotation": True, "redacted": True,
                "supersedes_session_id": "SECRET-SESSION", "rotation_id": "SECRET-ROT",
            },
            "messages": [],
        }
        case = {"list": {"sessions": [_session_list_row("sess-demo")]}, "detail": detail}
        res = _run_sessions([case])[0]
        stage = res["stage"]
        for token in ("cp-42", "satisfied_count", "open_gap_count", "open_finding_count",
                      "content_redacted", "has_rotation", "true", "redacted"):
            self.assertIn(token, stage)
        for secret in ("SECRET-HEAD", "SECRET-PATH", "SECRET-SUMMARY",
                       "SECRET-CRITERION", "SECRET-SESSION", "SECRET-ROT"):
            self.assertNotIn(secret, stage)
        self.assertIn("content_redacted", res["messages"])

    def test_xss_in_checkpoint_and_rotation_is_escaped(self) -> None:
        detail = self._owner_detail()
        detail["semantic_checkpoint"]["summary_text"] = "<script>alert('x')</script>"
        detail["semantic_checkpoint"]["satisfied_criteria"] = ["<img src=x onerror=1>"]
        detail["semantic_checkpoint"]["open_gaps"] = ["<svg onload=1>"]
        detail["rotation_lineage"]["rotation_id"] = "<svg onload=2>"
        detail["rotation_lineage"]["compensation_reason"] = "<script>rot()</script>"
        case = {"list": {"sessions": [_session_list_row("sess-demo")]}, "detail": detail}
        stage = _run_sessions([case])[0]["stage"]
        self.assertNotIn("<script>", stage)
        self.assertNotIn("<img", stage)
        self.assertNotIn("<svg", stage)
        self.assertIn("&lt;script&gt;", stage)
        self.assertIn("&lt;img", stage)
        self.assertIn("&lt;svg", stage)

    def test_r2_m01_default_project_autoloads_and_refresh_uses_default(self) -> None:
        list_payload = {"sessions": [_session_list_row("sess-demo")]}
        prelude = (
            '__el("project-switcher").value = "proj-demo";\n'
            'global.__fetchUrls = [];\n'
            'global.fetch = function (url) { global.__fetchUrls.push(String(url)); '
            'return Promise.resolve(__jsonResponse(' + json.dumps(list_payload) + ')); };\n'
        )
        res = _run_node_json(
            get_session_manager_client_js(),
            _SESSION_DEFAULT_PROJECT_SCENARIO,
            prelude=prelude,
        )[0]
        auto_urls = res["afterAuto"]["urls"]
        self.assertEqual(len(auto_urls), 1)
        self.assertIn("/api/v1/sessions?project=proj-demo", auto_urls[0])
        self.assertNotIn("未指定项目", res["afterAuto"]["status"])
        self.assertIn("sess-demo", res["afterAuto"]["list"])
        refresh_urls = res["afterRefresh"]["urls"]
        self.assertEqual(len(refresh_urls), 2)
        self.assertIn("/api/v1/sessions?project=proj-demo", refresh_urls[1])
        self.assertNotIn("未指定项目", res["afterRefresh"]["status"])


@unittest.skipUnless(_NODE, "node runtime is required for Slice C UI execution tests")
class SliceCTraceUiNodeTests(unittest.TestCase):
    """Execute dashboard_trace_ui JS against real C1 trace span payloads."""

    def test_known_span_renders_usage_cost_and_scheduling_decision(self) -> None:
        span = {
            "source": "cli_dispatch", "status": "ok", "name": "Test Span",
            "start_ms": 1000, "duration_ms": 50,
            "configured_model": "cfg-model", "selected_model": "sel-model",
            "observed_model_id": "obs-model", "s5_evidence": {},
            "token_usage": {
                "usage_source": "runtime_reported", "input_tokens": 120,
                "cached_input_tokens": 20, "output_tokens": 30,
                "reasoning_tokens": 5, "total_tokens": 150,
            },
            "cost_estimate": {
                "cost_source": "pricing_table", "usage_source": "runtime_reported",
                "cost_usd": 0.0123,
            },
            "scheduling_decision": {
                "why": "selected",
                "skipped_preferred_models": [{"model": "pref-a"}, {"model": "pref-b"}],
                "roster_drift_alerts": [
                    {"pool": "pool-a", "model": "m-a", "code": "drift_missing"},
                    {"pool": "pool-b", "model": "m-b", "code": "drift_extra"},
                ],
                "cost_quota_policy_source": "project_file",
            },
        }
        case = {"spanId": "span-1", "payload": _trace_payload(span, "span-1")}
        inspector = _run_trace([case])[0]["inspector"]
        usage = _kv_row(inspector, "token_usage")
        for token in ("in 120", "cached 20", "out 30", "reasoning 5",
                      "total 150", "runtime_reported"):
            self.assertIn(token, usage)
        cost = _kv_row(inspector, "cost_estimate")
        self.assertIn("$0.0123", cost)
        self.assertIn("pricing_table", cost)
        self.assertIn("selected", _kv_row(inspector, "why"))
        skipped = _kv_row(inspector, "skipped_preferred")
        self.assertIn("2", skipped)
        self.assertIn("pref-a", skipped)
        self.assertIn("pref-b", skipped)
        alerts = _kv_row(inspector, "roster_drift_alerts")
        self.assertIn("2", alerts)
        self.assertIn("drift_missing", alerts)
        self.assertIn("drift_extra", alerts)
        self.assertIn("project_file", _kv_row(inspector, "cost_quota_policy_source"))

    def test_unknown_usage_and_cost_render_unknown_not_zero(self) -> None:
        span = {
            "source": "cli_dispatch", "status": "ok", "name": "Unknown Span",
            "start_ms": 1000, "duration_ms": 10,
            "token_usage": {"usage_source": "unknown", "input_tokens": None},
            "cost_estimate": {"cost_source": "unknown", "usage_source": "unknown",
                              "cost_usd": None},
            "scheduling_decision": {},
        }
        case = {"spanId": "span-2", "payload": _trace_payload(span, "span-2")}
        inspector = _run_trace([case])[0]["inspector"]
        self.assertNotIn("$0.0000", inspector)
        for field in ("token_usage", "cost_estimate", "skipped_preferred",
                      "roster_drift_alerts", "cost_quota_policy_source"):
            row = _kv_row(inspector, field)
            self.assertIn("unknown", row, field)
        self.assertNotIn("$", _kv_row(inspector, "cost_estimate"))
        self.assertIn("unknown", _kv_row(inspector, "why"))

    def test_viewer_redacted_alerts_and_xss_escaping(self) -> None:
        viewer_span = {
            "source": "cli_dispatch", "status": "ok", "name": "Viewer Span",
            "start_ms": 1000, "duration_ms": 10,
            "scheduling_decision": {
                "why": "selected",
                "skipped_preferred_models": 3,
                "roster_drift_alerts": {
                    "redacted": True, "alert_count": 2,
                    "models": ["secret-model"], "pools": ["secret-pool"],
                },
                "cost_quota_policy_source": "project_file",
            },
        }
        xss_span = {
            "source": "cli_dispatch", "status": "ok", "name": "XSS Span",
            "start_ms": 1000, "duration_ms": 10,
            "scheduling_decision": {
                "why": "<script>alert(1)</script>",
                "skipped_preferred_models": ["<img src=x onerror=1>"],
                "roster_drift_alerts": [{
                    "pool": "<script>bad()</script>", "model": "<img src=x>",
                    "code": "<b>evil</b>",
                }],
                "cost_quota_policy_source": "<svg onload=1>",
            },
        }
        cases = [
            {"spanId": "span-3", "payload": _trace_payload(viewer_span, "span-3")},
            {"spanId": "span-4", "payload": _trace_payload(xss_span, "span-4")},
        ]
        viewer_inspector, xss_inspector = (item["inspector"] for item in _run_trace(cases))
        alerts = _kv_row(viewer_inspector, "roster_drift_alerts")
        self.assertIn("2", alerts)
        self.assertNotIn("secret-model", viewer_inspector)
        self.assertNotIn("secret-pool", viewer_inspector)
        self.assertIn("[redacted]", alerts)
        self.assertIn("3", _kv_row(viewer_inspector, "skipped_preferred"))
        for raw in ("<script>", "<img", "<svg", "<b>"):
            self.assertNotIn(raw, xss_inspector)
        for escaped in ("&lt;script&gt;", "&lt;img", "&lt;svg", "&lt;b&gt;"):
            self.assertIn(escaped, xss_inspector)

    def test_r2_m03_real_c1_ts_ms_source_kind_and_next_cursor(self) -> None:
        span_a = {
            "span_id": "span-1", "ts_ms": 1000, "duration_ms": 50,
            "source_kind": "cli_dispatch", "track_id": "cli_dispatch",
            "label": "Dispatch A", "status": "ok",
        }
        span_b = {
            "span_id": "span-2", "ts_ms": 2000, "duration_ms": 50,
            "source_kind": "cli_dispatch", "track_id": "cli_dispatch",
            "label": "Dispatch B", "status": "ok",
            "cost_estimate": {
                "cost_usd": 0.0123, "currency": "USD",
                "cost_source": "pricing_table", "usage_source": "runtime_reported",
            },
        }
        payload = {
            "spans": [span_a, span_b],
            "tracks": [{"track_id": "cli_dispatch", "label": "CLI Dispatch"}],
            "flows": [],
            "pagination": {"next_cursor": "c2"},
            "diagnostics": {},
        }
        case = {"spanId": "span-2", "payload": payload}
        res = _run_trace([case])[0]
        lefts = re.findall(r'class="trace-bar[^"]*"[^>]*style="left:([\d.]+)%', res["canvas"])
        self.assertEqual(len(lefts), 2)
        self.assertEqual(len(set(lefts)), 2, res["canvas"])
        self.assertNotEqual(lefts, ["0.00", "0.00"])
        self.assertFalse(res["loadMoreDisabled"])
        self.assertIn("cli_dispatch", res["inspector"])
        cost = _kv_row(res["inspector"], "cost_estimate")
        self.assertIn("0.0123", cost)
        self.assertIn("pricing_table", cost)
        self.assertIn("USD", cost)
        self.assertNotIn("$0.0000", res["inspector"])

    def test_r2_n03_defensive_numeric_and_unknown_quota_guard(self) -> None:
        bad_values = [False, " ", []]
        trace_cases = []
        for idx, bad in enumerate(bad_values):
            span = {
                "source": "cli_dispatch", "status": "ok", "name": "Bad Cost",
                "start_ms": 1000, "duration_ms": 10,
                "cost_estimate": {
                    "cost_source": "pricing_table", "usage_source": "runtime_reported",
                    "cost_usd": bad,
                },
            }
            sid = "span-n" + str(idx)
            trace_cases.append({"spanId": sid, "payload": _trace_payload(span, sid)})
        for res in _run_trace(trace_cases):
            cost = _kv_row(res["inspector"], "cost_estimate")
            self.assertIn("unknown", cost)
            self.assertNotIn("$0.0000", res["inspector"])
            self.assertNotIn("$", cost)
        session_turns = [{
            "task_id": "t" + str(idx), "status": "ok",
            "cost_estimate": {
                "cost_source": "pricing_table", "usage_source": "runtime_reported",
                "cost_usd": bad,
            },
        } for idx, bad in enumerate(bad_values)]
        detail = {
            "session_id": "sess-demo", "project_id": "proj-demo",
            "lifecycle_bucket": "active", "linked_turns": session_turns,
        }
        session_case = {"list": {"sessions": [_session_list_row("sess-demo")]},
                        "detail": detail}
        models = _run_sessions([session_case])[0]["models"]
        self.assertNotIn("$0.0000", models)
        self.assertNotIn("$", models)
        quota_payload = {
            "pool_quotas": {
                "ledger_present": True, "ledger_corrupt": False,
                "pools": {"pool-u": {"status": "unknown", "remaining_ratio": 0.5}},
            },
        }
        quota_res = _run_plugins([quota_payload])[0]
        row = quota_res["pools"].split("<code>pool-u</code>", 1)[1].split("</div>", 1)[0]
        self.assertIn("remaining: unknown", row)
        self.assertNotIn("50%", row)
        bad_cost_cases = [{
            "cost_source": "pricing_table", "usage_source": "runtime_reported",
            "known_cost_usd": bad, "known_count": 1, "total_count": 1,
            "cost_coverage_ratio": bad,
        } for bad in bad_values]
        for res in _run_plugins([{"cost_summary": item} for item in bad_cost_cases]):
            self.assertEqual(res["usd"], "unknown")
            self.assertEqual(res["coverage"], "unknown")


if __name__ == "__main__":
    unittest.main()
