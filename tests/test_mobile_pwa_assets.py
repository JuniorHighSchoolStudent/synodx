"""Contracts for the zero-build mobile PWA manifest, worker, and SPA shell hosting."""
import os
import shutil
import subprocess
import tempfile
import unittest

from synodx.interfaces.dashboard.dashboard_ui_assets import build_pwa_manifest, build_pwa_service_worker_js, render_next_dashboard_html

_NETWORK_ONLY = (
    "if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/archify/')) "
    "{ event.respondWith(fetch(event.request)); return; }"
)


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
        self.assertEqual(manifest["id"], "synodx-dashboard")
        self.assertEqual(manifest["name"], "sample-repo · SynodX")
        self.assertEqual(manifest["short_name"], "SynodX")
        self.assertEqual(manifest["start_url"], "/")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["background_color"], "#0b1020")
        self.assertEqual(manifest["theme_color"], "#0f172a")
        icon = manifest["icons"][0]
        self.assertTrue(icon["src"].startswith("data:image/svg+xml,"))
        self.assertEqual(icon["sizes"], "any")
        self.assertEqual(icon["type"], "image/svg+xml")
        self.assertIn("%3Csvg", icon["src"])
        default = build_pwa_manifest()
        self.assertEqual(default["name"], "synodx · SynodX")

    def test_service_worker_keeps_api_and_events_network_only(self):
        script = build_pwa_service_worker_js()
        self.assertIn(_NETWORK_ONLY, script)
        self.assertIn("text/event-stream", script)
        self.assertNotIn("caches", script)

    def test_remote_html_omits_session_token_and_loopback_keeps_it(self):
        secret = "loopback-only-secret"
        hidden = render_next_dashboard_html(secret, "sample-repo", include_session_token=False)
        shown = render_next_dashboard_html(secret, include_session_token=True)
        absent = render_next_dashboard_html(None)
        self.assertIsNotNone(hidden)
        self.assertIsNotNone(shown)
        self.assertIsNotNone(absent)
        self.assertIn('<meta name="coop-session-token" content="">', hidden)
        self.assertNotIn(secret, hidden)
        self.assertIn(f'<meta name="coop-session-token" content="{secret}">', shown)
        self.assertIn('<meta name="coop-session-token" content="">', absent)
        self.assertNotIn('content="None"', absent)
        self.assertIn('content="test-session"', render_next_dashboard_html("test-session"))

    def test_service_worker_passes_node_check(self):
        _node_check(build_pwa_service_worker_js())
