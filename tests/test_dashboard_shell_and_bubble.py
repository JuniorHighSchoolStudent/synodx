"""Unit tests for the collapsible safety bubble and Editorial shell wiring."""

import re
import unittest
from collections import Counter

from synodx.dashboard_shell_styles import get_editorial_shell_css
from synodx.dashboard_simple_mode import build_simple_mode_projection
from synodx.dashboard_simple_mode_ui import get_simple_mode_client_js, get_simple_mode_css
from synodx.dashboard_swimlane_client import get_dashboard_client_js
from synodx.dashboard_ui_assets import render_dashboard_html


class SafetyBubbleAndShellTests(unittest.TestCase):
    def test_panel_ids_have_exact_seven_nodes_and_six_values(self):
        html = render_dashboard_html("tok", "demo")
        panel_ids = re.findall(r'<[^>]*\bdata-panel-id="([^"]+)"[^>]*>', html)
        counts = dict(Counter(panel_ids))
        expected = {
            "raw_digest_badge": 1,
            "doc_audit_button": 1,
            "kpi_watchdog": 1,
            "kpi_cross_lane": 1,
            "archify_viewer": 1,
            "config_center_matrix": 2,
        }
        self.assertEqual(len(panel_ids), 7)
        self.assertEqual(len(counts), 6)
        self.assertEqual(counts, expected)

    def test_four_tabs_trace_default_topbar_controls_and_archify_external_link(self):
        html = render_dashboard_html("tok", "demo")
        tabs = re.findall(r'<button[^>]*role="tab"[^>]*data-tab="([^"]+)"[^>]*>([^<]+)</button>', html)
        self.assertEqual(tabs, [
            ("view-swimlane", "流程与方案"),
            ("view-simple", "工作台"),
            ("view-mobile", "任务与会话"),
            ("view-config", "设置与互联"),
        ])
        markup = html[:html.index("<script>")]
        self.assertNotIn("view-archify", markup)
        self.assertNotIn("archify-frame", markup)
        before_main = html[html.index("<body>"):html.index("<main>")]
        self.assertNotIn('class="kpi-grid"', before_main)
        self.assertRegex(html, r'<button[^>]*class="flow-subtab is-active"[^>]*data-flow-view="trace"')
        trace_panel = re.search(r'<div class="flow-subview[^"]*" data-flow-panel="trace"', html)
        swimlane_panel = re.search(r'<div class="flow-subview[^"]*" data-flow-panel="swimlane"', html)
        plan_panel = re.search(r'<div class="flow-subview[^"]*" data-flow-panel="plan-review"', html)
        self.assertIsNotNone(trace_panel)
        self.assertNotIn("hidden", trace_panel.group(0))
        self.assertIn("hidden", swimlane_panel.group(0))
        self.assertIn("hidden", plan_panel.group(0))
        for marker in (
            'id="topbar-expert-menu"', 'id="topbar-scheduler-shortcut"', 'id="project-todo-pill"',
            'id="archify-external-link"', 'id="archify-spec-link"',
            'id="digest" class="badge digest-badge"',
        ):
            self.assertIn(marker, html)
        mobile_pane = html[html.index('id="view-mobile"'):html.index("</main>")]
        self.assertIn('id="session-manager-panel"', mobile_pane)
        self.assertIn('data-mobile-subview="inbox"', mobile_pane)
        self.assertIn('data-mobile-subview="sessions"', mobile_pane)
        self.assertIn('data-mobile-panel="inbox"', mobile_pane)
        self.assertIn('data-mobile-panel="sessions"', mobile_pane)

    def test_safety_alerts_appears_after_nav_and_before_main(self):
        html = render_dashboard_html("tok", "demo")
        nav_end = html.index("</nav>")
        banner = html.index('<div id="simple-safety-alerts"')
        main_start = html.index("<main>")
        self.assertLess(nav_end, banner)
        self.assertLess(banner, main_start)

    def test_safety_bubble_contains_trigger_popover_list_and_js_contracts(self):
        html = render_dashboard_html("tok", "demo")
        start = html.index('<div id="simple-safety-alerts"')
        main_start = html.index("<main>")
        markers = (
            'id="simple-safety-alerts-popover"',
            'id="simple-safety-alerts-list"',
            'id="simple-safety-bubble-trigger"',
            'id="simple-safety-bubble-label"',
            'id="simple-safety-bubble-count"',
            'id="simple-safety-bubble-close"',
        )
        for marker in markers:
            pos = html.index(marker)
            self.assertLess(start, pos)
            self.assertLess(pos, main_start, marker)
        js = get_simple_mode_client_js()
        for token in (
            'byId("simple-safety-alerts-list")',
            'byId("simple-safety-bubble-label")',
            'byId("simple-safety-bubble-count")',
            'data-alert-type="snapshot_error"',
            "安全状态暂不可核验",
            "list.innerHTML = body",
            'data-alert-state',
            'data-expanded',
            "Escape",
        ):
            self.assertIn(token, js)

    def test_rendered_shell_embeds_trace_session_plan_and_editorial_css(self):
        html = render_dashboard_html("tok", "demo")
        for marker in (
            'id="trace-timeline-panel"',
            'id="session-manager-panel"',
            'id="plan-review-panel"',
            'id="swimlane-svg"',
            'class="flow-subtabs"',
            'data-flow-view="swimlane"',
            'data-flow-view="trace"',
            'data-flow-view="plan-review"',
        ):
            self.assertIn(marker, html)
        for snippet in (
            "safety-bubble-trigger",
            "position: fixed",
            "#simple-safety-alerts",
        ):
            self.assertIn(snippet, html)
        self.assertIn("__coopTraceUI", html)
        self.assertIn("__coopSessionUI", html)
        self.assertIn("__coopPlanReviewUI", html)
        self.assertIn("__coopSchedulerAppUI", html)
        self.assertIn("__coopPluginsImportUI", html)
        self.assertIn("coop:project-changed", html)

    def test_safety_bubble_css_is_flex_and_not_block_important(self):
        css = get_simple_mode_css()
        self.assertNotRegex(css, r"#simple-safety-alerts\s*\{[^}]*display\s*:\s*block")
        self.assertNotIn("display: block !important", css)
        self.assertIn('#simple-safety-alerts[data-empty="1"] { display: none !important; }', css)
        self.assertIn("body.ui-simple [data-expert-only] { display: none !important; }", css)
        shell = get_editorial_shell_css()
        self.assertRegex(shell, r"#simple-safety-alerts\s*\{[^}]*display:\s*flex;")
        self.assertIn("flex-direction: column;", shell)
        self.assertIn("align-items: flex-end;", shell)

    def test_safety_alerts_remain_non_hideable(self):
        view = build_simple_mode_projection({
            "open_blockers": [{"id": "B-1", "title": "blocked item"}],
        })
        self.assertTrue(view["safety_alerts"])
        self.assertTrue(all(alert["hideable"] is False for alert in view["safety_alerts"]))
        js = get_simple_mode_client_js()
        self.assertIn('data-hideable="0"', js)
        self.assertIn("a.hideable !== true", js)

    def test_client_core_is_injected_before_business_scripts(self):
        html = render_dashboard_html("tok", "demo")
        self.assertIn("window.__coopCore = {", html)
        core_at = html.index("window.__coopCore = {")
        self.assertLess(html.index("const pfx ="), core_at)
        self.assertLess(core_at, html.index("window.__coopDashboardRender"))
        self.assertLess(core_at, html.index("window.__coopSchedulerAppUI"))
        self.assertIn("registerCleanup", html)

    def test_topbar_more_open_lifts_mobile_max_height_and_desktop_caps_it(self):
        css = get_editorial_shell_css()
        self.assertRegex(
            css,
            r"@media \(max-width: 767px\) \{\s*header\.topbar\.more-open \{\s*max-height: none;\s*\}",
        )
        self.assertRegex(
            css,
            r"@media \(min-width: 768px\) \{\s*header\.topbar \{\s*max-height: 60px;\s*\}",
        )

    def test_workbench_needs_count_resets_on_clear_project_and_rows_fail(self):
        js = get_simple_mode_client_js()
        self.assertIn('function resetNeedsCount()', js)
        self.assertIn('"待我处理：?"', js)
        self.assertRegex(js, r'function rowsFail\(\) \{[^}]*resetNeedsCount\(\)')
        self.assertRegex(js, r'function clearProjectView\(\) \{[^}]*resetNeedsCount\(\)')

    def test_archify_client_has_no_dead_frame_lookups_and_keeps_links_rewrite(self):
        js = get_dashboard_client_js()
        self.assertNotIn("archify-frame", js)
        self.assertNotIn("view-archify", js)
        self.assertIn('a[href*="/archify/"]', js)
        self.assertIn("function reloadArchify() {}", js)


if __name__ == "__main__":
    unittest.main()
