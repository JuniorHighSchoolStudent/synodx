"""Contracts for live mobile turn status and conversational replies."""
import unittest

from synodx.dashboard_mobile_pwa import get_mobile_pwa_client_js, get_mobile_pwa_css, render_mobile_sync_pane_html
from synodx.dashboard_ui_assets import render_dashboard_html

_HTML_MARKERS = (
    'id="voice-turn-mode"',
    'value="ask"',
    "问答 (ask)",
    'value="work"',
    "执行 (work)",
    "dispatch_turn: true",
    "/api/v1/turns?limit=12",
    "/api/v1/turns/cancel",
    "coop:turns-updated",
    ".turn-reply",
    ".btn-cancel-turn",
    'id="voice-submit-feedback"',
    'id="mobile-recent-feedback"',
    'id="btn-voice-submit-help"',
    "#voice-turn-mode",
)
_SCRIPT_MARKERS = (
    "function modeValue()",
    "mode: modeValue()",
    "dispatch_turn: true",
    "body.turn && body.turn.turn_id",
    "coop:turns-updated",
    "/api/v1/turns?limit=12",
    "/api/v1/turns/cancel",
    "recent-item turn-card",
    "turn-prompt",
    "turn-error",
    'class=\\"turn-reply\\"',
    "btn-cancel-turn",
    "排队中",
    "执行中",
    "已回复",
    "执行失败",
    "已取消",
    "selected_pool",
    "duration_ms",
    "切换后执行失败",
    "voice_blurt_",
    "turn_",
    "3000",
    "clearInterval",
)
_CSS_MARKERS = (
    ".turn-card",
    ".turn-meta",
    ".turn-pill.queued",
    ".turn-pill.running",
    ".turn-pill.completed",
    ".turn-pill.failed",
    ".turn-pill.cancelled",
    ".turn-reply",
    "white-space: pre-wrap",
    "word-break: break-word",
    "background: var(--panel-2, #f8fafc)",
    "border-radius: 10px",
    "padding: 8px 10px",
    "margin: 4px 0 0",
    "font: inherit",
    ".btn-cancel-turn",
    "@media (max-width: 768px)",
    "@media (max-width: 820px)",
    "#btn-voice-submit-help",
    "position: sticky",
    "min-height: 44px",
)


class MobileTurnFeedbackUiTests(unittest.TestCase):
    def setUp(self):
        self.html = render_dashboard_html("test-session", "synodx")
        self.pane = render_mobile_sync_pane_html()
        self.css = get_mobile_pwa_css()
        self.script = get_mobile_pwa_client_js()

    def test_rendered_dashboard_includes_turn_feedback(self):
        for marker in _HTML_MARKERS:
            self.assertIn(marker, self.html, marker)

    def test_script_dispatches_turns_and_renders_replies(self):
        for marker in _SCRIPT_MARKERS:
            self.assertIn(marker, self.script, marker)
        self.assertIn('kind.indexOf("turn_") === 0', self.script)
        self.assertIn('kind.indexOf("voice_blurt_") === 0', self.script)
        self.assertIn('addEventListener("coop:turns-updated"', self.script)

    def test_css_defines_turn_cards_and_responsive_rules(self):
        for marker in _CSS_MARKERS:
            self.assertIn(marker, self.css, marker)

    def test_markup_stays_free_of_unescaped_script_tags(self):
        self.assertNotIn("<script", self.pane.lower())
        self.assertNotIn("</script>", self.script.lower())
        self.assertIn(self.pane, self.html)
        self.assertIn(self.css, self.html)
        self.assertIn(self.script, self.html)
        self.assertIn('id="voice-submit-feedback"', self.pane)
        self.assertIn('id="mobile-recent-feedback"', self.pane)
        self.assertIn('id="btn-voice-submit-help"', self.pane)
