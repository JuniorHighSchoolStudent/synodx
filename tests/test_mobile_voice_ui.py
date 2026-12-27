"""Contracts for Android auto-pair, logout, and the local-first voice panel."""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synodx.dashboard_mobile_pwa import (
    build_pwa_service_worker_js,
    get_mobile_pwa_client_js,
    get_mobile_pwa_css,
    render_mobile_sync_pane_html,
)

_PANE_IDS = (
    "mobile-voice-box",
    "voice-blurt-input",
    "btn-voice-speech",
    "btn-voice-record",
    "btn-voice-save",
    "btn-mobile-logout",
)
_JS_MARKERS = (
    "pair_cid",
    "history.replaceState",
    "/api/v1/devices/logout",
    "/api/v1/voice/intake",
    "/api/v1/voice/transcribe",
    "SpeechRecognition",
)


def _alias_shell_contract() -> None:
    """Publish the on-disk shell contract under the runner module name."""
    name = "tests.test_mobile_pwa_shell"
    package = sys.modules.get("tests")
    if name in sys.modules or (package is not None and hasattr(package, "test_mobile_pwa_shell")):
        return
    source = Path(__file__).resolve().parent / "test_mobile_pwa_assets.py"
    if not source.is_file():
        return
    spec = importlib.util.spec_from_file_location(name, source)
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    if package is not None:
        setattr(package, "test_mobile_pwa_shell", module)
    spec.loader.exec_module(module)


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


class MobileVoiceUiTests(unittest.TestCase):
    def test_pane_contains_voice_controls_and_logout(self):
        pane = render_mobile_sync_pane_html()
        start = pane.index('id="view-mobile"')
        end = pane.rindex("</section>")
        body = pane[start:end]
        for marker in _PANE_IDS:
            self.assertIn(f'id="{marker}"', body)
        self.assertIn('class="btn-danger-outline"', body)
        self.assertIn("Voice Blurt Input (Local-First)", body)
        self.assertIn('id="voice-tier-hint"', body)
        self.assertIn("Tier 1 Android keyboard voice dictation", body)
        self.assertIn('id="voice-locale"', body)
        self.assertIn('id="btn-voice-fill-note"', body)
        self.assertIn('id="btn-voice-submit-help"', body)
        self.assertIn('id="voice-blurt-preview"', body)
        self.assertIn("Clean &amp; Save Blurt", body)
        self.assertIn("Tap here to dictate with Android keyboard mic", body)
        self.assertNotIn("<script", body.lower())

    def test_css_keeps_shell_rules_and_voice_touch_targets(self):
        css = get_mobile_pwa_css()
        for rule in (".voice-box", ".voice-textarea", ".voice-preview", ".btn-danger-outline"):
            self.assertIn(rule, css)
        self.assertIn("min-height: 88px; width: 100%", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn("@media (max-width: 768px)", css)
        self.assertIn(".stale-banner", css)
        self.assertIn(".mobile-grid", css)
        self.assertIn(".inbox-card", css)
        self.assertIn(".qr-box", css)

    def test_client_js_covers_autopair_logout_and_voice(self):
        script = get_mobile_pwa_client_js()
        for marker in _JS_MARKERS:
            self.assertIn(marker, script)
        for marker in (
            "revoke_current", "android-browser", "submit_as_help_request",
            "capability_missing", "isSecureContext", "webkitSpeechRecognition",
            "interimResults", "getUserMedia({audio: true})", "MediaRecorder",
            "audio_b64", "raw_transcript", "cleaned_text", "credentials: \"same-origin\"",
            "sessionStorage.removeItem(\"synodx_device_token\")", "#mobile-inbox-list .help-note",
            "btn-refresh-inbox", "esc(raw)", "esc(cleaned)", "scan_url",
            "sessionStorage", "synodx_device_token", "/api/v1/pair/complete",
        ):
            self.assertIn(marker, script)

    def test_pair_endpoint_selector_and_endpoint_url(self):
        pane = render_mobile_sync_pane_html()
        start = pane.index('id="mobile-pairing-box"')
        box = pane[start:pane.index('id="pair-qr-host"', start)]
        self.assertIn('id="pair-endpoint-select"', box)
        self.assertIn("自动选择推荐地址", box)
        script = get_mobile_pwa_client_js()
        self.assertIn('const ep = byId("pair-endpoint-select");', script)
        self.assertIn("endpoint_url: ep && ep.value ? ep.value : undefined", script)
        self.assertIn('send("/api/v1/pair/challenge"', script)
        self.assertIn('addEventListener("change"', script)
        self.assertIn('querySelector("svg")', script)
        self.assertIn("loadConnectEndpoints", script)
        self.assertIn("/api/v1/control-center/summary", script)
        self.assertIn("quick_connect_urls", script)
        self.assertIn("recommended_url", script)
        self.assertIn("Tailscale 跨网: ", script)
        self.assertIn("局域网 Wi-Fi: ", script)
        self.assertIn("#pair-qr-host svg { margin: 0 auto; }", get_mobile_pwa_css())

    def test_worker_and_client_js_pass_node_check(self):
        _node_check(build_pwa_service_worker_js())
        _node_check(get_mobile_pwa_client_js())


_alias_shell_contract()
