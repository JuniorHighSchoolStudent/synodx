"""Unit tests for the 5-group control center settings sidebar."""

from __future__ import annotations

from collections import Counter
from html.parser import HTMLParser
import json
import shutil
import subprocess
import unittest

from synodx.dashboard_control_center_layout import (
    get_control_center_css,
    render_control_center_panel_html,
)
from synodx.dashboard_control_center_ui import get_control_center_client_js
from synodx.dashboard_shell_styles import get_editorial_shell_css
from synodx.dashboard_swimlane_styles import get_dashboard_css

_GROUPS = ("scheduler", "pools", "plugins", "import", "diagnostics")
_CRITICAL_IDS = (
    "control-center-studio",
    "scheduler-app-control-card",
    "plugins-management-card",
    "remote-import-card",
    "gc-and-cost-card",
    "cc-role-select-SCHEDULER",
    "cc-onboard-path",
    "cc-onboard-mode",
    "btn-cc-onboard",
    "cc-policy-toolbar",
    "cc-cooldown-status",
    "cc-quorum-source",
    "cfg-project",
    "cfg-roles",
    "cfg-models",
    "cfg-tier",
    "cfg-global-policy-advanced",
    "cfg-runtime",
    "cfg-analytics",
    "cfg-advanced",
    "cfg-pool-preferred-models",
    "cfg-role-model-bindings",
    "cfg-quorum-reviewers",
    "cfg-quorum-supervisors",
    "cfg-advisory-seats-enabled",
    "cfg-advisory-seat-count",
    "cfg-audit-quorum-shortage-strategy",
    "cfg-plan-cross-review-mode",
    "cfg-cost-tolerance-ratio",
    "cfg-ranking-preference",
    "cfg-allowed-sources",
)
_CARD_IDS = (
    "plugins-management-card",
    "remote-import-card",
    "gc-and-cost-card",
    "bootstrap-eval-card",
)
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


class _SidebarHtmlParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: Counter[str] = Counter()
        self.nav_buttons: list[dict[str, str]] = []
        self.nav_labels: list[str] = []
        self._nav_btn_active = False
        self.panes: list[dict[str, str]] = []
        self.sidebar_attrs: dict[str, str] | None = None
        self.has_shell = False
        self.subnav_count = 0
        self.select_options: dict[str, list[str]] = {}
        self.card_groups: dict[str, str | None] = {}
        self.cards_by_group: dict[str, list[str]] = {}
        self._stack: list[tuple[str, str | None]] = []
        self._current_select: str | None = None

    def _current_group(self) -> str | None:
        for _tag, group in reversed(self._stack):
            if group:
                return group
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {key: "" if val is None else val for key, val in attrs}
        classes = set(attr_map.get("class", "").split())
        if "id" in attr_map:
            self.ids[attr_map["id"]] += 1
        if "settings-shell" in classes:
            self.has_shell = True
        if "settings-sidebar" in classes:
            self.sidebar_attrs = attr_map
        if "settings-nav-btn" in classes:
            self.nav_buttons.append(attr_map)
            self.nav_labels.append("")
            self._nav_btn_active = True
        if "settings-pane" in classes:
            self.panes.append(attr_map)
        if tag == "nav" and "cfg-subnav" in classes:
            self.subnav_count += 1
        group = attr_map.get("data-settings-group") if "settings-pane" in classes else None
        current = group or self._current_group()
        dom_id = attr_map.get("id")
        if dom_id in _CARD_IDS:
            self.card_groups[dom_id] = current
            if current:
                self.cards_by_group.setdefault(current, []).append(dom_id)
        if tag == "select" and dom_id:
            self._current_select = dom_id
            self.select_options.setdefault(dom_id, [])
        if tag == "option" and self._current_select is not None and "value" in attr_map:
            self.select_options[self._current_select].append(attr_map["value"])
        if tag not in _VOID_TAGS:
            self._stack.append((tag, group))

    def handle_data(self, data: str) -> None:
        if self._nav_btn_active:
            self.nav_labels[-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "button":
            self._nav_btn_active = False
        if tag == "select":
            self._current_select = None
        if tag in _VOID_TAGS:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                return


def _parse_panel() -> tuple[str, _SidebarHtmlParser]:
    html = render_control_center_panel_html()
    parser = _SidebarHtmlParser()
    parser.feed(html)
    return html, parser


class TestDashboardSettingsSidebar(unittest.TestCase):
    def test_shell_sidebar_and_five_panes_mounted_once(self) -> None:
        html, parser = _parse_panel()
        self.assertTrue(parser.has_shell)
        self.assertIsNotNone(parser.sidebar_attrs)
        self.assertEqual(parser.sidebar_attrs.get("role"), "tablist")
        self.assertEqual(parser.sidebar_attrs.get("aria-label"), "设置分组")
        targets = [b.get("data-settings-target") for b in parser.nav_buttons]
        groups = [p.get("data-settings-group") for p in parser.panes]
        self.assertEqual(targets, list(_GROUPS))
        self.assertEqual(groups, list(_GROUPS))
        self.assertIn("is-active", parser.nav_buttons[0].get("class", "").split())
        self.assertEqual(parser.nav_buttons[0].get("aria-selected"), "true")
        for btn in parser.nav_buttons[1:]:
            self.assertEqual(btn.get("aria-selected"), "false")
        self.assertIn("is-active", parser.panes[0].get("class", "").split())
        for pane in parser.panes[1:]:
            self.assertNotIn("is-active", pane.get("class", "").split())
        self.assertIn("仅配置保存 · 运行时未接入", html)
        self.assertIn("__SCHEDULER_ROUTING_CARD__", html)
        self.assertIn("#view-mobile", html)
        self.assertIn('data-activate-tab="view-mobile"', html)
        self.assertIn("data-settings-jump-target", html)
        self.assertEqual(parser.subnav_count, 0)
        self.assertNotIn("cfg-subnav", html)
        self.assertEqual(parser.select_options.get("cc-onboard-mode"), ["observe"])

    def test_sidebar_concise_labels_and_legacy_prefixes_removed(self) -> None:
        html, parser = _parse_panel()
        self.assertEqual(parser.nav_labels, [
            "调度与审监策略", "模型源池与能力", "插件与业务规范",
            "项目接入与互联", "运行监控与诊断",
        ])
        for label in parser.nav_labels:
            self.assertEqual(label.strip(), label)
            self.assertNotIn("\n", label)
        for group in ("3", "4", "5", "6"):
            self.assertIn(f'data-settings-group="{group}"', html)
        for prefix in "③④⑤⑥":
            self.assertNotIn(prefix, html)

    def test_policy_toolbar_and_group_specific_forms(self) -> None:
        html, parser = _parse_panel()
        self.assertEqual(parser.ids["cc-policy-toolbar"], 1)
        self.assertIn("#cc-policy-toolbar[hidden] { display: none !important; }",
                      get_control_center_css())
        starts = [html.index(f'data-settings-group="{g}"') for g in _GROUPS]
        starts.append(len(html))
        panes = {g: html[starts[i]:starts[i + 1]] for i, g in enumerate(_GROUPS)}
        content = html[html.index('<div class="settings-content">'):]
        self.assertLess(content.index('id="cc-policy-toolbar"'),
                        content.index('data-settings-group="scheduler"'))
        for marker in ('id="cfg-tier"', 'id="cfg-global-policy-advanced"',
                       'id="cfg-runtime"'):
            self.assertIn(marker, panes["scheduler"])
        self.assertIn('id="cc-cooldown-status"', panes["diagnostics"])
        self.assertIn('id="cfg-analytics"', panes["diagnostics"])
        for marker in ('id="cc-policy-toolbar"', 'id="cfg-tier"',
                       'id="cfg-global-policy-advanced"', 'id="cfg-runtime"',
                       'id="cfg-quorum-reviewers"', 'id="cfg-quorum-supervisors"',
                       'id="cfg-advisory-seats-enabled"', 'data-quorum="reviewers"',
                       'id="cfg-ranking-preference"', 'id="cfg-allowed-sources"',
                       'data-credit-tier="tier_s1"'):
            self.assertNotIn(marker, panes["diagnostics"])

    def test_critical_ids_present_once_without_duplicates(self) -> None:
        _, parser = _parse_panel()
        for dom_id in _CRITICAL_IDS:
            self.assertEqual(parser.ids[dom_id], 1, msg=f"expected {dom_id} once")
        self.assertEqual(parser.card_groups, {
            "plugins-management-card": "plugins",
            "remote-import-card": "import",
            "gc-and-cost-card": "diagnostics",
            "bootstrap-eval-card": "diagnostics",
        })
        self.assertEqual(parser.cards_by_group.get("plugins"), ["plugins-management-card"])
        self.assertEqual(parser.cards_by_group.get("import"), ["remote-import-card"])
        self.assertEqual(sorted(parser.cards_by_group.get("diagnostics", [])),
                         ["bootstrap-eval-card", "gc-and-cost-card"])
        self.assertNotIn("scheduler", parser.cards_by_group)
        self.assertNotIn("pools", parser.cards_by_group)
        css = get_control_center_css()
        self.assertIn(".settings-pane { display: none;", css)
        self.assertIn(".settings-pane.is-active { display: grid; gap: 16px;", css)
        self.assertNotIn(".cfg-subnav", css)

    def test_scheduler_group_drawers_and_diagnostics_kpi_card(self) -> None:
        from synodx.dashboard_scheduler_routing_ui import render_scheduler_routing_card_html
        html = render_control_center_panel_html().replace(
            "__SCHEDULER_ROUTING_CARD__", render_scheduler_routing_card_html())
        sched = html[html.index('data-settings-group="scheduler"'):html.index('data-settings-group="pools"')]
        diag = html[html.index('data-settings-group="diagnostics"'):]
        self.assertIn('<section id="scheduler-app-control-card"', sched)
        self.assertNotIn('<details id="scheduler-app-control-card"', sched)
        self.assertIn('<details id="cfg-roles" class="cfg-card cfg-scheduler-card"', sched)
        self.assertIn('<details id="sched-routing-card" class="cfg-card sched-advanced-fold"', sched)
        routing_tag = html[html.index('<details id="sched-routing-card"'):]
        routing_tag = routing_tag[:routing_tag.index(">") + 1]
        self.assertNotIn("data-expert-only", routing_tag)
        self.assertNotIn("data-panel-id", routing_tag)
        self.assertIn('<section id="cfg-kpi-summary" class="cfg-card"', diag)
        for marker in (
            'id="kpi-pools"', 'id="kpi-slices"',
            'id="kpi-watchdog" data-expert-only="1" data-panel-id="kpi_watchdog"',
            'id="kpi-quorum" data-expert-only="1" data-panel-id="kpi_cross_lane"',
        ):
            self.assertIn(marker, diag)

    def test_client_js_exports_settings_reveal_helpers(self) -> None:
        js = get_control_center_client_js()
        self.assertIn("window.__coopRevealSettingsTarget = revealSettingsTarget;", js)
        self.assertIn("window.__coopActivateSettingsGroup = activateSettingsGroup;", js)
        self.assertIn('const det = cur.closest ? cur.closest("details") : null;', js)
        self.assertIn("det.open = true;", js)

    def test_shell_css_drops_legacy_classes_and_aligns_tokens(self) -> None:
        shell = get_editorial_shell_css()
        self.assertNotIn(".settings-nav {", shell)
        self.assertNotIn(".settings-nav-item", shell)
        self.assertIn(".settings-sidebar {", shell)
        self.assertIn(".settings-nav-btn {", shell)
        self.assertIn("--panel: var(--surface);", shell)
        self.assertIn("--panel-2: var(--surface-subtle);", shell)
        self.assertIn("--line: var(--border);", shell)
        self.assertIn('[data-theme="dark"] .settings-nav-btn.is-active', shell)
        self.assertNotIn(".settings-pane.is-active {\n  display: block;", shell)
        self.assertNotIn(".cfg-subnav", get_dashboard_css())

    def test_client_js_wires_sidebar_and_submodule_reloads(self) -> None:
        js = get_control_center_client_js()
        self.assertIn(".settings-nav-btn", js)
        self.assertIn(".settings-pane", js)
        self.assertIn("is-active", js)
        self.assertIn("aria-selected", js)
        self.assertNotIn(".cfg-subnav a", js)
        self.assertIn("data-settings-jump-target", js)
        self.assertIn("window.__coopSchedulerAppUI", js)
        self.assertIn("window.__coopPluginsImportUI", js)
        self.assertIn('typeof window.__coopSchedulerAppUI?.reload === "function"', js)
        self.assertIn('typeof window.__coopPluginsImportUI?.reload === "function"', js)

    def test_client_js_sidebar_switching_and_reload_behavior(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for JS behavior test")
        js = get_control_center_client_js()
        harness = _build_node_harness(js)
        proc = subprocess.run(
            [node, "-"],
            input=harness,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        result = json.loads(proc.stdout)
        self.assertEqual(result["afterNav"], "pools")
        self.assertEqual(result["activeNavAria"], "true")
        self.assertEqual(result["inactiveNavAria"], "false")
        self.assertEqual(result["afterRuntimeJump"], "scheduler")
        self.assertTrue(result["runtimeDetailsOpen"])
        self.assertEqual(result["toolbarByGroup"], {
            "scheduler": False, "pools": False, "plugins": True,
            "import": True, "diagnostics": True,
        })
        self.assertEqual(result["afterJump"], "import")
        self.assertEqual(result["scrolled"], ["cfg-runtime", "remote-import-card"])
        self.assertEqual(result["activatedTabs"], ["view-mobile"])
        self.assertEqual(result["preventedTabs"], ["view-mobile"])
        self.assertEqual(result["schedReloads"], ["proj-a", "proj-b"])
        self.assertEqual(result["pluginReloads"], ["proj-a", "proj-b"])


def _build_node_harness(js_source: str) -> str:
    return (
        "const vm = require('vm');\n"
        "const mkCls = (init) => { const s = new Set(init || []); return {\n"
        "  contains: (c) => s.has(c),\n"
        "  toggle: (c, f) => { const on = f === undefined ? !s.has(c) : !!f; "
        "on ? s.add(c) : s.delete(c); return on; } }; };\n"
        "const mkEl = (attrs, cls) => ({ attrs: Object.assign({}, attrs), classList: mkCls(cls),\n"
        "  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },\n"
        "  setAttribute(k, v) { this.attrs[k] = String(v); } });\n"
        "const groups = ['scheduler', 'pools', 'plugins', 'import', 'diagnostics'];\n"
        "const panes = groups.map((g, i) => mkEl({'data-settings-group': g}, i ? ['settings-pane'] : ['settings-pane', 'is-active']));\n"
        "const btns = groups.map((g, i) => mkEl({'data-settings-target': g, 'aria-selected': i ? 'false' : 'true'}, i ? ['settings-nav-btn'] : ['settings-nav-btn', 'is-active']));\n"
        "const byGroup = Object.fromEntries(groups.map((g, i) => [g, panes[i]]));\n"
        "const handlers = {}, scrolled = [], schedReloads = [], pluginReloads = [];\n"
        "const activatedTabs = [], preventedTabs = [];\n"
        "const qsa = (sel) => sel === '.settings-pane' ? panes : sel === '.settings-nav-btn' ? btns : [];\n"
        "const studio = { addEventListener: (t, fn) => { handlers['studio:' + t] = fn; }, querySelectorAll: qsa };\n"
        "const switcher = { value: 'proj-a', addEventListener: (t, fn) => { handlers['switch:' + t] = fn; } };\n"
        "const details = { tagName: 'DETAILS', open: false };\n"
        "const toolbar = { hidden: false, hasAttribute: () => false, classList: mkCls([]) };\n"
        "const ids = { 'control-center-studio': studio, 'project-switcher': switcher,\n"
        "  'cc-policy-toolbar': toolbar,\n"
        "  'cfg-runtime': { tagName: 'SUMMARY', parentNode: details, closest: (sel) => sel === 'details' ? details : byGroup.scheduler, scrollIntoView: () => scrolled.push('cfg-runtime') },\n"
        "  'remote-import-card': { tagName: 'SECTION', closest: (sel) => sel === 'details' ? null : byGroup.import, scrollIntoView: () => scrolled.push('remote-import-card') } };\n"
        "const doc = { readyState: 'complete', getElementById: (id) => ids[id] || null, querySelector: () => null, querySelectorAll: qsa, addEventListener: () => {} };\n"
        "const win = { location: { search: '' }, addEventListener: () => {}, dispatchEvent: () => {},\n"
        "  __coopSchedulerAppUI: { reload: (pid) => { schedReloads.push(pid); } },\n"
        "  __coopPluginsImportUI: { reload: (pid) => { pluginReloads.push(pid); } },\n"
        "  __coopActivateTab: (tabId) => { activatedTabs.push(tabId); } };\n"
        "const sb = { document: doc, window: win, URLSearchParams, setInterval: () => 0, clearInterval: () => {},\n"
        "  CustomEvent: function(t, o) { this.type = t; this.detail = o && o.detail; },\n"
        "  fetch: async () => ({ ok: false, status: 503, json: async () => ({ ok: false, error: 'mock' }) }) };\n"
        f"vm.runInNewContext({json.dumps(js_source)}, sb);\n"
        "const activeGroup = () => panes.find((p) => p.classList.contains('is-active')).getAttribute('data-settings-group');\n"
        "handlers['studio:click']({ target: { closest: (s) => s === '.settings-nav-btn' ? btns[1] : null } });\n"
        "const afterNav = activeGroup(), activeNavAria = btns[1].getAttribute('aria-selected'), inactiveNavAria = btns[0].getAttribute('aria-selected');\n"
        "const jmpRuntime = mkEl({ 'data-settings-jump-target': 'cfg-runtime' }, []);\n"
        "handlers['studio:click']({ target: { closest: (s) => s === '[data-settings-jump-target]' ? jmpRuntime : null } });\n"
        "const afterRuntimeJump = activeGroup();\n"
        "const jmp = mkEl({ 'data-settings-jump-target': 'remote-import-card' }, []);\n"
        "handlers['studio:click']({ target: { closest: (s) => s === '[data-settings-jump-target]' ? jmp : null } });\n"
        "const afterJump = activeGroup();\n"
        "const tabLink = mkEl({ 'data-activate-tab': 'view-mobile' }, []);\n"
        "handlers['studio:click']({ target: { closest: (s) => s === '[data-activate-tab]' ? tabLink : null },\n"
        "  preventDefault: () => preventedTabs.push(tabLink.getAttribute('data-activate-tab')) });\n"
        "switcher.value = 'proj-b'; handlers['switch:change']();\n"
        "win.__coopSchedulerAppUI = {}; win.__coopPluginsImportUI = { reload: 'nope' }; handlers['switch:change']();\n"
        "const toolbarByGroup = {};\n"
        "btns.forEach((btn) => { handlers['studio:click']({ target: { closest: (s) => s === '.settings-nav-btn' ? btn : null } });\n"
        "  toolbarByGroup[btn.getAttribute('data-settings-target')] = toolbar.hidden; });\n"
        "console.log(JSON.stringify({ afterNav, activeNavAria, inactiveNavAria, afterRuntimeJump, runtimeDetailsOpen: details.open, afterJump, scrolled, schedReloads, pluginReloads, activatedTabs, preventedTabs, toolbarByGroup }));\n"
    )
