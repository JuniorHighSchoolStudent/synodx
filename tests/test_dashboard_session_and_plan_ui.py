"""Unit tests for Layer 6 Master-Detail Session UI and Plan Cross-Review UI."""

from __future__ import annotations

import ast
from pathlib import Path
import re
import shutil
import sys
import unittest

from synodx.dashboard_client_core_js import get_client_core_js
from synodx.dashboard_plan_review_ui import (
    get_plan_review_client_js,
    render_plan_review_pane_html,
)
from synodx.dashboard_session_ui import (
    get_session_manager_client_js,
    render_session_manager_pane_html,
)
from synodx.dashboard_trace_ui import get_trace_timeline_client_js
from tests.test_dashboard_scheduler_and_plugins_ui import _run_node_json

_ROOT = Path(__file__).resolve().parent.parent
_STDLIB_NAMES = getattr(sys, "stdlib_module_names", frozenset({"__future__"}))

_SESSION_NODE_PRELUDE = r"""
__el('session-owner-rotation-actions').querySelector = sel => __el(sel.slice(1));
"""

_AX1_SESSION_LATE_WRITE = r"""
(async function () {
  const assert = require('node:assert/strict');
  let redacted = false, releaseWrite, detailRequests = 0;
  const inputs = ['session-continue-expected-head', 'session-continue-idempotency-key',
    'session-rotate-anchor-id', 'session-rotate-checkpoint-id', 'session-rotate-expected-head',
    'session-rotate-rotation-id', 'session-rotate-permission-set',
    'session-recover-rotation-id', 'session-recover-expected-old'];
  global.fetch = (url, opts) => {
    const path = String(url).split('?')[0];
    if (opts && opts.method === 'POST') return new Promise(r => { releaseWrite = r; });
    if (path === '/api/v1/sessions') return Promise.resolve(__jsonResponse({sessions:[
      {session_id:'s1', content_redacted:redacted}, {session_id:'s2', content_redacted:true}]}));
    if (path === '/api/v1/sessions/s1') {
      detailRequests += 1;
      return Promise.resolve(__jsonResponse({
        session_id:'s1', caller_role:redacted ? 'viewer' : 'owner', content_redacted:redacted,
        semantic_checkpoint:{workspace_head:'OWNER-HEAD'}, messages:[]}));
    }
    return Promise.resolve(__jsonResponse({}));
  };
  await window.__coopSessionUI.reload('proj-a');
  await window.__coopSessionUI.selectSession('s1');
  const count = detailRequests;
  await window.__coopSessionUI.reload('proj-a');
  assert.equal(detailRequests, count, 'other redacted sessions must not force a detail reload');
  for (const id of inputs) __el(id).value = 'OWNER-INPUT';
  const pending = window.__coopSessionUI.continueSession();
  assert.equal(typeof releaseWrite, 'function');
  redacted = true; await window.__coopSessionUI.reload('proj-a');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(detailRequests, count + 1);
  for (const id of inputs) assert.equal(__el(id).value, '', id);
  releaseWrite(__jsonResponse({rotation_id:'OWNER-LATE-ROTATION'}));
  const result = await pending;
  assert.equal(result, null, 'late owner write must be discarded after redaction');
  assert.doesNotMatch(__read('session-rotation-action-status'), /OWNER-LATE-ROTATION/);
  console.log(JSON.stringify([{ok:true}]));
})().catch(err => { console.error(err.stack || String(err)); process.exit(1); });
"""

_AX1_SESSION_FAILURES = r"""
(async function () {
  const assert = require('node:assert/strict');
  let mode = 'ok';
  const inputs = ['session-continue-expected-head', 'session-continue-idempotency-key',
    'session-rotate-anchor-id', 'session-rotate-checkpoint-id', 'session-rotate-expected-head',
    'session-rotate-rotation-id', 'session-rotate-permission-set',
    'session-recover-rotation-id', 'session-recover-expected-old'];
  global.fetch = url => {
    const path = String(url).split('?')[0];
    if (path === '/api/v1/sessions') {
      if (mode === 'network') return Promise.reject(new Error('offline'));
      if (mode === '401' || mode === '403') return Promise.resolve(__jsonResponse({}, Number(mode)));
      return Promise.resolve(__jsonResponse({sessions: mode === 'missing' ? [] : [{session_id:'s1'}]}));
    }
    return Promise.resolve(__jsonResponse({session_id:'s1', caller_role:'owner',
      semantic_checkpoint:{workspace_head:'OWNER-HEAD'}, messages:[]}));
  };
  for (const failure of ['missing', '401', '403', 'network']) {
    mode = 'ok'; await window.__coopSessionUI.reload('proj-a');
    await window.__coopSessionUI.selectSession('s1');
    assert.equal(__el('session-owner-rotation-actions').hidden, false);
    for (const id of inputs) __el(id).value = 'OWNER-INPUT';
    mode = failure; await window.__coopSessionUI.reload('proj-a');
    for (const id of inputs) assert.equal(__el(id).value, '', failure + ':' + id);
    assert.equal(__el('session-owner-rotation-actions').hidden, true);
  }
  console.log(JSON.stringify([{ok:true}]));
})().catch(err => { console.error(err.stack || String(err)); process.exit(1); });
"""


_SESSION_WRITE_AUTH_FAILURE = r"""
(async function () {
  const assert = require('node:assert/strict');
  let status = 409;
  const inputs = ['session-continue-expected-head', 'session-continue-idempotency-key',
    'session-rotate-anchor-id', 'session-rotate-checkpoint-id', 'session-rotate-expected-head',
    'session-rotate-rotation-id', 'session-rotate-permission-set',
    'session-recover-rotation-id', 'session-recover-expected-old'];
  global.fetch = (url, opts) => {
    const path = String(url).split('?')[0];
    if (opts && opts.method === 'POST') return Promise.resolve(__jsonResponse({}, status));
    if (path === '/api/v1/sessions') return Promise.resolve(__jsonResponse({sessions:[
      {session_id:'s1', title:'OWNER-LIST-SENTINEL'}]}));
    return Promise.resolve(__jsonResponse({session_id:'s1', caller_role:'owner',
      semantic_checkpoint:{workspace_head:'OWNER-HEAD'}, messages:[]}));
  };
  await window.__coopSessionUI.reload('proj-a');
  await window.__coopSessionUI.selectSession('s1');
  assert.match(__el('session-list-items').innerHTML, /OWNER-LIST-SENTINEL/);
  for (const id of inputs) __el(id).value = 'OWNER-INPUT';
  await window.__coopSessionUI.continueSession();
  assert.equal(__el('session-owner-rotation-actions').hidden, false, '409 is not logout');
  assert.equal(__el(inputs[0]).value, 'OWNER-INPUT');
  status = 403;
  await window.__coopSessionUI.continueSession();
  assert.equal(__el('session-owner-rotation-actions').hidden, true);
  for (const id of inputs) assert.equal(__el(id).value, '', id);
  assert.doesNotMatch(__el('session-list-items').innerHTML, /OWNER-LIST-SENTINEL/);
  assert.doesNotMatch(__read('session-rotation-action-status'), /OWNER-/);
  console.log(JSON.stringify([{ok:true}]));
})().catch(err => { console.error(err.stack || String(err)); process.exit(1); });
"""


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
            while i < n and source[i] != "/":
                if source[i] == "\n":
                    raise AssertionError("Unterminated JS regex literal")
                i += 2 if source[i] == "\\" else 1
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


class SessionManagerUiTests(unittest.TestCase):
    """Verify markup and client JS contracts for dashboard_session_ui."""

    @unittest.skipUnless(shutil.which("node"), "node runtime is required")
    def test_ax1_12_late_owner_write_is_discarded_after_redaction(self) -> None:
        result = _run_node_json(get_session_manager_client_js(),
                                _AX1_SESSION_LATE_WRITE, _SESSION_NODE_PRELUDE)
        self.assertEqual(result, [{"ok": True}])

    @unittest.skipUnless(shutil.which("node"), "node runtime is required")
    def test_ax1_12_missing_session_and_failures_clear_inputs(self) -> None:
        result = _run_node_json(get_session_manager_client_js(),
                                _AX1_SESSION_FAILURES, _SESSION_NODE_PRELUDE)
        self.assertEqual(result, [{"ok": True}])

    @unittest.skipUnless(shutil.which("node"), "node runtime is required")
    def test_session_write_forbidden_clears_owner_but_conflict_does_not(self) -> None:
        result = _run_node_json(get_session_manager_client_js(),
                                _SESSION_WRITE_AUTH_FAILURE, _SESSION_NODE_PRELUDE)
        self.assertEqual(result, [{"ok": True}])

    def test_html_has_master_detail_structure_and_subtabs(self) -> None:
        html = render_session_manager_pane_html()
        required = [
            "#session-manager-panel",
            ".master-detail-grid",
            "#session-list-pane",
            "#session-detail-pane",
            "#session-show-archived",
            "#session-refresh-btn",
            "#session-sub-models",
            "#session-sub-stage",
            "#session-sub-messages",
            "not_produced_yet",
            "SemanticCheckpoint",
            "只读快照 · 不改写投递状态",
            'class="session-subtab',
        ]
        for token in required:
            self.assertIn(token, html)

    def test_html_has_collapsed_archived_toggle_and_buckets(self) -> None:
        html = render_session_manager_pane_html()
        match = re.search(r'<input\s+[^>]*id="session-show-archived"[^>]*>', html)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertNotIn("checked", match.group(0))
        for bucket in ("all", "active", "resumable", "gc_candidate"):
            self.assertIn(f'data-session-bucket="{bucket}"', html)

    def test_client_js_fences_requests_and_exposes_api(self) -> None:
        js = get_session_manager_client_js()
        required = [
            "window.__coopSessionUI",
            "reload: reload",
            "selectSession: selectSession",
            "AbortController",
            "listSeq",
            "detailSeq",
            "/api/v1/sessions?project=",
            "/api/v1/sessions/",
            "X-Synodx-Session-Token",
            "Authorization",
            "Bearer ",
            "synodx_device_token",
        ]
        for token in required:
            self.assertIn(token, js)

    def test_client_js_honors_models_checkpoint_and_redaction(self) -> None:
        js = get_session_manager_client_js()
        required = [
            "configured_model",
            "selected_model",
            "observed_model_id",
            "duration_ms",
            "token_usage",
            "cost_estimate",
            "not_produced_yet",
            "content_redacted",
            "viewer",
            "gc_candidate",
            "resumable",
            "unknown",
            "只读快照 · 不改写投递状态",
        ]
        for token in required:
            self.assertIn(token, js)

    def test_client_js_escapes_and_handles_opaque_404(self) -> None:
        js = get_session_manager_client_js()
        self.assertIn("function esc(val)", js)
        self.assertIn("esc(sid)", js)
        self.assertIn("esc(title)", js)
        self.assertIn("resp.status === 404", js)
        self.assertIn("encodeURIComponent(", js)


class PlanReviewUiTests(unittest.TestCase):
    """Verify markup and client JS contracts for dashboard_plan_review_ui."""

    def test_html_has_panel_summary_and_two_column_rounds(self) -> None:
        html = render_plan_review_pane_html()
        required = [
            "#plan-review-panel",
            "#plan-review-select",
            "#plan-review-refresh",
            "#plan-review-state",
            "#plan-review-blind-banner",
            "#plan-review-summary",
            "#plan-review-rounds",
            "#plan-review-r1-list",
            "#plan-review-r2-list",
            "plan_sha256",
            "cross_review_mode",
            "required_seats",
            "tainted_families",
            "r1_submitted_count",
            "open_blockers_count",
            "plan-approval-receipt/1",
        ]
        for token in required:
            self.assertIn(token, html)

    def test_html_has_blind_r1_and_blocker_override_notices(self) -> None:
        html = render_plan_review_pane_html()
        self.assertIn("Blind R1 盲审隔离中：未封轮前严禁展示同轮评审原文与 Finding", html)
        self.assertIn("必需席位未解 Blocker 绝不可被多数票覆盖", html)
        for token in ("Blocker", "Major", "Minor", "endorse", "challenge", "supplement"):
            self.assertIn(token, html)

    def test_client_js_fences_requests_and_exposes_api(self) -> None:
        js = get_plan_review_client_js()
        required = [
            "window.__coopPlanReviewUI",
            "reload: reload",
            "loadPlan: loadPlan",
            "AbortController",
            "reqSeq",
            "/api/v1/plan-reviews?project=",
            "/api/v1/plan-reviews/",
            "resp.status === 404",
            "function esc(val)",
        ]
        for token in required:
            self.assertIn(token, js)

    def test_client_js_enforces_blind_r1_and_viewer_redaction(self) -> None:
        js = get_plan_review_client_js()
        required = [
            "blind_r1_redacted",
            "r1_sealed",
            "tainted_families_redacted",
            "role === 'viewer'",
            "Blind R1 盲审隔离中：未封轮前严禁展示同轮评审原文与 Finding",
            "必需席位未解 Blocker 绝不可被多数票覆盖",
        ]
        for token in required:
            self.assertIn(token, js)

    def test_client_js_renders_r1_findings_and_r2_stances(self) -> None:
        js = get_plan_review_client_js()
        required = [
            "Blocker",
            "Major",
            "Minor",
            "finding_id",
            "claim",
            "evidence",
            "suggested_fix",
            "endorse",
            "challenge",
            "supplement",
            "finding_ref",
            "plan-approval-receipt/1",
        ]
        for token in required:
            self.assertIn(token, js)


class ArchitectureAndRulesTests(unittest.TestCase):
    """Enforce stdlib-only isolation, function length limits, and JS syntax balance."""

    def test_ui_modules_are_stdlib_only_and_layer_isolated(self) -> None:
        paths = [
            _ROOT / "synodx" / "dashboard_client_core_js.py",
            _ROOT / "synodx" / "dashboard_session_ui.py",
            _ROOT / "synodx" / "dashboard_plan_review_ui.py",
        ]
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(top, _STDLIB_NAMES)
                        self.assertNotEqual(top, "synodx")
                elif isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0)
                    top = (node.module or "").split(".")[0]
                    self.assertIn(top, _STDLIB_NAMES)
                    self.assertNotEqual(top, "synodx")

    def test_all_python_functions_respect_line_limits(self) -> None:
        paths = [
            _ROOT / "synodx" / "dashboard_client_core_js.py",
            _ROOT / "synodx" / "dashboard_session_ui.py",
            _ROOT / "synodx" / "dashboard_plan_review_ui.py",
            Path(__file__).resolve(),
        ]
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    assert node.end_lineno is not None
                    length = node.end_lineno - node.lineno + 1
                    self.assertLessEqual(length, 100, f"{path.name}:{node.name} is {length} lines")
                    if path == Path(__file__).resolve() and node.name.startswith("test_"):
                        self.assertLessEqual(length, 60, f"{node.name} is {length} lines")

    def test_client_js_delimiters_are_balanced(self) -> None:
        _check_js_balanced(get_client_core_js())
        _check_js_balanced(get_session_manager_client_js())
        _check_js_balanced(get_plan_review_client_js())
        _check_js_balanced(get_trace_timeline_client_js())


class ClientCoreAndDarkTokenTests(unittest.TestCase):
    """Verify shared client core, meta token priority, and dark token hygiene."""

    def test_client_core_zero_internal_imports_and_coop_core_surface(self) -> None:
        source = (_ROOT / "synodx" / "dashboard_client_core_js.py").read_text(encoding="utf-8")
        tree = ast.parse(source, filename="dashboard_client_core_js.py")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertEqual(node.names, [])
            elif isinstance(node, ast.ImportFrom):
                self.fail(f"client core must have zero internal imports: {node.module}")
        js = get_client_core_js()
        for token in (
            "window.__coopCore", "readSessionToken", "readDeviceToken",
            "authHeaders", "requestJson", "registerCleanup",
            'meta[name="coop-session-token"]', "window.coop_session_token",
            "coop_session_token", "synodx_device_token", "X-Synodx-Session-Token",
            "Authorization", "Bearer ", "scopeKey", "timeoutMs", "8000",
            "credentials: \"same-origin\"", "pagehide", "beforeunload",
            "stale", "aborted",
        ):
            self.assertIn(token, js)
        self.assertIn("if (window.__coopCore)", js)
        self.assertLess(
            js.index("function readMetaSessionToken"),
            js.index("function readSessionToken"),
        )
        self.assertLess(
            js.index("var meta = readMetaSessionToken();"),
            js.index("var local = safeGet(window.localStorage"),
        )

    def test_session_plan_trace_prefer_coop_core_and_meta_token(self) -> None:
        session_js = get_session_manager_client_js()
        plan_js = get_plan_review_client_js()
        trace_js = get_trace_timeline_client_js()
        for name, js in (
            ("session", session_js), ("plan_review", plan_js), ("trace", trace_js),
        ):
            for token in (
                "__coopCore", "core.authHeaders", 'meta[name="coop-session-token"]',
                "synodx_device_token", "X-Synodx-Session-Token", "Authorization", "Bearer ",
            ):
                self.assertIn(token, js, f"{name} missing {token}")
        self.assertIn(
            "var sessionToken = readMetaToken() || readToken('coop_session_token', 'coop_session_token');",
            session_js,
        )
        self.assertIn(
            "var sessionToken = readMetaToken() || readToken('coop_session_token', 'coop_session_token');",
            plan_js,
        )
        self.assertIn("var sessionToken = readMetaSessionToken() ||", trace_js)
        self.assertIn('readToken("coop_session_token")', trace_js)
        for js in (session_js, plan_js, trace_js):
            block = js[js.index("function buildAuthHeaders()"):]
            self.assertLess(block.index("__coopCore"), block.index("X-Synodx-Session-Token"))
        self.assertIn("function buildAuthHeaders()", trace_js)
        self.assertNotIn("function getAuthHeaders()", trace_js)

    def test_dark_theme_token_hygiene_zero_legacy_or_hardcoded_light(self) -> None:
        sources = {
            "session_html": render_session_manager_pane_html(),
            "session_js": get_session_manager_client_js(),
            "plan_review_html": render_plan_review_pane_html(),
            "plan_review_js": get_plan_review_client_js(),
            "trace_js": get_trace_timeline_client_js(),
            "client_core": get_client_core_js(),
        }
        for name, text in sources.items():
            self.assertNotIn("--fg", text, name)
            self.assertNotIn("--surface-alt", text, name)
            self.assertNotIn("--coop-", text, name)
            self.assertNotRegex(text, r"#[0-9a-fA-F]{3,6}\b", name)


if __name__ == "__main__":
    unittest.main()
