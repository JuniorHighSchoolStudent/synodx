"""Contracts for the zero-build mobile PWA shell and its dashboard wiring."""
import os
import shutil
import subprocess
import tempfile
import unittest

from synodx.dashboard_mobile_pwa import (
    build_pwa_manifest,
    build_pwa_service_worker_js,
    get_mobile_pwa_client_js,
    get_mobile_pwa_css,
    render_mobile_sync_pane_html,
)
from synodx.dashboard_ui_assets import render_dashboard_html

_DOM_IDS = (
    "view-mobile",
    "mobile-stale-banner",
    "mobile-cursor-badge",
    "mobile-dispatch-badge",
    "btn-pause-dispatch",
    "btn-resume-dispatch",
    "btn-refresh-inbox",
    "mobile-inbox-list",
    "mobile-stage-list",
    "mobile-diff-list",
    "mobile-pairing-box",
    "pair-role",
    "btn-create-pair-qr",
    "pair-cid",
    "pair-code",
    "btn-complete-pair",
    "paired-devices-list",
)
_NETWORK_ONLY = (
    "if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/archify/')) "
    "{ event.respondWith(fetch(event.request)); return; }"
)


def _inline_script(html: str) -> str:
    start = html.index("<script>") + len("<script>")
    return html[start:html.index("</script>", start)]


def _node_check(source: str) -> None:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not on PATH")
    handle = tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8")
    path = handle.name
    try:
        handle.write(source)
        handle.close()
        result = subprocess.run([node, "--check", path], capture_output=True, text=True)
    finally:
        if os.path.exists(path):
            os.remove(path)
    if result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)


class MobilePwaAssetTests(unittest.TestCase):
    def test_manifest_names_icons_and_standalone_display(self):
        manifest = build_pwa_manifest("sample-repo")
        self.assertEqual(manifest["name"], "sample-repo · Coop Mobile")
        self.assertEqual(manifest["short_name"], "CoopSync")
        self.assertEqual(manifest["start_url"], "/#view-mobile")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["background_color"], "#0b1020")
        self.assertEqual(manifest["theme_color"], "#0f172a")
        icon = manifest["icons"][0]
        self.assertTrue(icon["src"].startswith("data:image/svg+xml,"))
        self.assertEqual(icon["sizes"], "any")
        self.assertEqual(icon["type"], "image/svg+xml")
        self.assertIn("%3Csvg", icon["src"])
        default = build_pwa_manifest()
        self.assertEqual(default["name"], "synodx · Coop Mobile")

    def test_service_worker_keeps_api_and_events_network_only(self):
        script = build_pwa_service_worker_js()
        self.assertIn(_NETWORK_ONLY, script)
        self.assertIn("text/event-stream", script)
        self.assertNotIn("caches", script)

    def test_remote_html_omits_session_token_and_loopback_keeps_it(self):
        secret = "loopback-only-secret"
        hidden = render_dashboard_html(secret, "sample-repo", include_session_token=False)
        shown = render_dashboard_html(secret, include_session_token=True)
        absent = render_dashboard_html(None)
        self.assertIn('<meta name="coop-session-token" content="">', hidden)
        self.assertNotIn(secret, hidden)
        self.assertIn(f'<meta name="coop-session-token" content="{secret}">', shown)
        self.assertIn('<meta name="coop-session-token" content="">', absent)
        self.assertNotIn("content=\"None\"", absent)
        self.assertIn('rel="manifest" href="/manifest.webmanifest"', shown)
        self.assertIn('name="theme-color" content="#0f172a"', shown)
        self.assertIn("手机同步", shown)
        self.assertIn('content="test-session"', render_dashboard_html("test-session"))

    def test_mobile_pane_ids_routes_and_touch_rules(self):
        html = render_dashboard_html("test-session", "synodx")
        pane = render_mobile_sync_pane_html()
        css = get_mobile_pwa_css()
        script = get_mobile_pwa_client_js()
        for marker in _DOM_IDS:
            self.assertIn(f'id="{marker}"', pane)
        self.assertIn(pane, html)
        self.assertIn("Connection lost — state frozen at last verified revision", pane)
        self.assertIn("cursor: initial", pane)
        self.assertIn("dispatch: active", pane)
        self.assertIn("Crystallize answer as draft Lesson (unverified)", script)
        self.assertIn('class="crystallize-lesson"', script)
        for route in (
            "/api/v1/inbox", "/api/v1/events?cursor=1", "/api/v1/intents",
            "/api/v1/pair/challenge", "/api/v1/pair/complete", "/api/v1/devices/revoke",
        ):
            self.assertIn(route, script)
        self.assertIn("expected_revision", script)
        self.assertIn("idempotency_key", script)
        self.assertIn("X-Synodx-Session-Token", script)
        self.assertIn("synodx_device_token", script)
        self.assertIn("sessionStorage", script)
        self.assertIn("DOMContentLoaded", script)
        self.assertIn("visibilitychange", script)
        self.assertIn("swimlane_topology", script)
        self.assertIn("'serviceWorker' in navigator", script)
        self.assertIn('register("/sw.js")', script)
        rules = ("@media (max-width: 768px)", "min-height: 44px", "position: sticky", ".stale-banner", ".mobile-grid", ".inbox-card", ".diff-block", ".qr-box", ".stage-mobile-list", ".swimlane-layout, .studio-grid")
        for rule in rules:
            self.assertIn(rule, css)
        self.assertIn(css, html)
        self.assertIn(script, html)

    def test_rendered_script_and_worker_pass_node_check(self):
        html = render_dashboard_html("test-session", "sample-repo")
        _node_check(_inline_script(html))
        _node_check(build_pwa_service_worker_js())

    def test_approval_card_contract_css_guards_and_viewer_redacted_decoupling(self):
        css = get_mobile_pwa_css()
        script = get_mobile_pwa_client_js()
        for action in ('data-approve-action="allow_once"', 'data-approve-action="allow_session"', 'data-approve-action="deny"'):
            self.assertIn(action, script)
        for marker in ('mob-approval-confirm', 'data-approval-confirm="1"', 'data-approval-cancel="1"', '30 分钟 / 20 次', 'approvalCardKey', 'lockedApprovals', 'inflightApprovals', 'guardStreamWrite', 'isStreamFrozen', '_viewerReadonly', '_redacted', '审批结果尚未核实，请等待同步或刷新待办确认', '审批已过期，请重新发起审批', '只读身份，审批操作已禁用'):
            self.assertIn(marker, script)
        self.assertIn('.mob-approval-card .mob-approval-actions', css)
        self.assertIn('repeat(3, minmax(0, 1fr))', css)
        self.assertIn('@media (max-width: 420px)', css)
