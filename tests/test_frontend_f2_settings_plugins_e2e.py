"""Real-backend headless Playwright E2E acceptance for Slice F-2 settings panels."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.orchestration.projects.onboarded_project_registry import register_onboarded_project
from synodx.runtime.paths import resolve_project_runtime_dir

_REQUIRE_PLAYWRIGHT = os.environ.get("COOP_REQUIRE_PLAYWRIGHT") == "1"
_PLAYWRIGHT_IMPORT_ERROR: Exception | None = None
try:
    from playwright.sync_api import sync_playwright
except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover - optional dependency
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SESSION_TOKEN = "f2-settings-e2e-token"
_PROJECT_A, _PROJECT_B = "proj-alpha", "proj-beta"
_POOL_ID, _MODEL_ID = "pool-seed", "model-seed"
_MODEL_KEY = f"{_POOL_ID}:{_MODEL_ID}"
_ENV_KEYS = (
    "SYNODX_NO_BROWSER",
    "SYNODX_WATCHDOG_TELEMETRY_PATH",
    "SYNODX_DASHBOARD_SERVICE_PATH",
    "SYNODX_DASHBOARD_UI",
    "SYNODX_OWNER_ELEVATION_KEY_PATH",
)
_PANELS = (
    ("f2-nav-strategy", "f2-strategy-panel"),
    ("f2-nav-pools", "f2-pools-panel"),
    ("f2-nav-plugins", "f2-plugins-panel"),
    ("f2-nav-interconnect", "f2-interconnect-panel"),
    ("f2-nav-diagnostics", "f2-diagnostics-panel"),
)
_PANEL_BY_NAV = dict(_PANELS)
_TIER_KEYS = (
    "model_tier_overrides",
    "model_credit_multipliers",
    "audit_role_min_tiers",
    "degraded_audit_fallback_tiers",
)
_QR_PREFIX = "data:image/svg+xml;charset=utf-8,"


def _opener():
    return build_opener(ProxyHandler({}))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _request_record(request) -> dict:
    parsed = urlsplit(request.url)
    return {
        "url": request.url,
        "path": parsed.path,
        "query": parse_qs(parsed.query),
        "headers": {k.lower(): v for k, v in request.headers.items()},
        "method": request.method,
        "request": request,
    }


def _request_json(rec: dict):
    request = rec.get("request")
    if request is None:
        return None
    try:
        raw = request.post_data
    except Exception:  # pragma: no cover - diagnostic fallback
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _query_first(rec: dict, key: str, default: str = "") -> str:
    return (rec["query"].get(key) or [default])[0]


def _seed_model_catalog(root: Path) -> None:
    payload = {
        "tier_taxonomy_version": 2,
        "models": [{
            "pool": _POOL_ID,
            "model_id": _MODEL_ID,
            "origin_family": "family-seed",
            "capability_tier": "tier_e1",
            "model_source": "official",
            "available": True,
        }],
    }
    _write_json(resolve_project_runtime_dir(root) / "discovered-models.json", payload)


def _seed_cross_layer_model_catalog(root: Path) -> None:
    payload = {
        "tier_taxonomy_version": 2,
        "models": [
            {
                "pool": "pool-alpha",
                "model_id": "alpha-1",
                "origin_family": "family-alpha",
                "capability_tier": "tier_e2",
                "model_source": "official",
                "available": True,
            },
            {
                "pool": "pool-beta",
                "model_id": "beta-1",
                "origin_family": "family-beta",
                "capability_tier": "tier_e2",
                "model_source": "official",
                "available": True,
            },
        ],
    }
    _write_json(resolve_project_runtime_dir(root) / "discovered-models.json", payload)


def _seed_trellis_files(root: Path) -> tuple[Path, Path]:
    spec_text = "# Sample Spec\n\nF2 plugin detail sheet fixture.\n"
    prd_text = "# Task Demo PRD\n\nF2 plugin task index fixture.\n"
    spec_path = root / ".trellis" / "spec" / "sample.md"
    task_path = root / ".trellis" / "tasks" / "task-demo" / "prd.md"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    task_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(spec_text, encoding="utf-8")
    task_path.write_text(prd_text, encoding="utf-8")
    return spec_path, task_path


class _SandboxServerMixin:
    def _init_sandbox(self, *, register_two: bool = False) -> None:
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sandbox = Path(self._tmp.name)
        os.environ["SYNODX_NO_BROWSER"] = "1"
        os.environ["SYNODX_WATCHDOG_TELEMETRY_PATH"] = str(self.sandbox / "watchdog.json")
        os.environ["SYNODX_DASHBOARD_SERVICE_PATH"] = str(self.sandbox / "service.json")
        os.environ.pop("SYNODX_DASHBOARD_UI", None)
        self.global_path = self.sandbox / "global.json"
        _write_json(self.global_path, {"schema": "user-global-config/1"})
        from tests._owner_auth_helper import write_active_test_config
        from synodx.policy.config.owner_elevation_guard import OWNER_KEY_ENV, ensure_owner_key
        self._owner_key_path = self.sandbox / "test-owner-elevation-key.json"
        ensure_owner_key(key_path=self._owner_key_path)
        os.environ[OWNER_KEY_ENV] = str(self._owner_key_path)
        self.root_a = self.sandbox / _PROJECT_A
        self.cfg_a = self.root_a / "coordination" / "project-config.json"
        write_active_test_config(self.root_a, {
            "schema": "project-coop-config/1", "project_id": _PROJECT_A,
        }, config_path=self.cfg_a, project_id=_PROJECT_A, key_path=self._owner_key_path)
        self.registry_path = self.sandbox / "registry.json"
        register_onboarded_project(
            _PROJECT_A, self.root_a, self.cfg_a, "active", 0, registry_path=self.registry_path)
        if register_two:
            self.root_b = self.sandbox / _PROJECT_B
            self.cfg_b = self.root_b / "coordination" / "project-config.json"
            write_active_test_config(self.root_b, {
                "schema": "project-coop-config/1", "project_id": _PROJECT_B,
            }, config_path=self.cfg_b, project_id=_PROJECT_B, key_path=self._owner_key_path)
            register_onboarded_project(
                _PROJECT_B, self.root_b, self.cfg_b, "active", 0,
                registry_path=self.registry_path)
        self.server = None
        self.thread = None
        self.token = _SESSION_TOKEN

    def _start_server(self, **kwargs) -> str:
        self._stop_server()
        opts = {
            "global_config_path": self.global_path,
            "project_config_path": self.cfg_a,
            "registry_path": self.registry_path,
            "session_token": _SESSION_TOKEN,
            "device_ledger_path": self.sandbox / "devices.json",
        }
        opts.update(kwargs)
        self.server, self.token = make_dashboard_server(self.root_a, port=0, **opts)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}"

    def _stop_server(self) -> None:
        server, self.server = self.server, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
            self.thread = None

    def _cleanup_sandbox(self) -> None:
        self._stop_server()
        self._tmp.cleanup()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class FrontendF2SettingsPluginsE2ETests(unittest.TestCase, _SandboxServerMixin):
    @classmethod
    def setUpClass(cls) -> None:
        if sync_playwright is None:
            message = f"playwright is not installed: {_PLAYWRIGHT_IMPORT_ERROR}"
            if _REQUIRE_PLAYWRIGHT:
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        cls._playwright = sync_playwright().start()
        executable = Path(cls._playwright.chromium.executable_path)
        if not executable.is_file():
            cls._playwright.stop()
            cls._playwright = None
            message = f"chromium browser binary missing: {executable}"
            if _REQUIRE_PLAYWRIGHT:
                raise AssertionError(message)
            raise unittest.SkipTest(message)
        cls.browser = cls._playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        browser = getattr(cls, "browser", None)
        if browser is not None:
            browser.close()
        playwright = getattr(cls, "_playwright", None)
        if playwright is not None:
            playwright.stop()

    def setUp(self) -> None:
        self._init_sandbox(register_two=True)
        self.base = self._start_server(enable_device_pairing=True, secure_transport=False)

    def tearDown(self) -> None:
        self._cleanup_sandbox()

    def _new_page(self, width: int = 1280, height: int = 900):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.set_default_timeout(20000)
        self.addCleanup(ctx.close)
        return ctx, page

    def _http(self, path: str, body: dict | None = None, *, token: str | None = _SESSION_TOKEN):
        headers = {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if token is not None:
            headers["X-Synodx-Session-Token"] = token
        req = Request(self.base + path, data=data, headers=headers)
        try:
            with _opener().open(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _pair_device(self, role: str, label: str | None = None) -> str:
        status, challenge = self._http("/api/v1/pair/challenge", {"role": role, "ttl_sec": 60})
        self.assertEqual(status, 200, challenge)
        status, paired = self._http("/api/v1/pair/complete", {
            "challenge_id": challenge["challenge_id"],
            "one_time_code": challenge["one_time_code"],
            "device_label": label or (role + "-e2e"),
        }, token=None)
        self.assertEqual(status, 200, paired)
        return paired["device_token"]

    def _monitors(self, page) -> dict:
        mon = {"console": [], "pageerror": [], "external": [], "requests": [], "responses": []}
        page.on("console", lambda m: mon["console"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: mon["pageerror"].append(str(e)))
        page.on("request", lambda r: self._note_request(mon, r))
        page.on("response", lambda r: self._note_response(mon, r))
        return mon

    def _note_request(self, mon: dict, request) -> None:
        mon["requests"].append(_request_record(request))
        url = request.url
        if url.startswith(("http://", "https://")) and not url.startswith(self.base):
            mon["external"].append(url)

    @staticmethod
    def _note_response(mon: dict, response) -> None:
        if "/api/v1/" not in response.url:
            return
        mon["responses"].append({
            "url": response.url,
            "path": urlsplit(response.url).path,
            "status": response.status,
            "method": response.request.method,
        })

    def _assert_clean(self, mon: dict) -> None:
        self.assertEqual(mon["external"], [], f"external requests: {mon['external']}")
        self.assertEqual(mon["console"], [], f"console errors: {mon['console']}")
        self.assertEqual(mon["pageerror"], [], f"page errors: {mon['pageerror']}")

    @staticmethod
    def _viewer_route(route, no_meta_html: str) -> None:
        if route.request.resource_type == "document":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=no_meta_html)
            return
        route.continue_()

    def _open_settings(self, page, *, role: str = "owner", project: str | None = None) -> None:
        if role != "owner":
            token = self._pair_device(role)
            page.add_init_script(
                "try { localStorage.setItem('synodx_device_token', "
                + json.dumps(token) + "); } catch (err) {}")
            page.context.add_cookies([{
                "name": "synodx_device_token", "value": token, "url": self.base,
            }])
            no_meta_html = re.sub(
                r'<meta name="coop-session-token"[^>]*>', "",
                _opener().open(self.base + "/", timeout=20).read().decode("utf-8"), count=1)
            page.route(self.base + "/**", lambda route: self._viewer_route(route, no_meta_html))
        target = self.base + "/" + (f"?project={project}" if project else "")
        page.goto(target, wait_until="domcontentloaded")
        page.wait_for_selector('[data-testid="f0-nav-settings"]')
        page.click('[data-testid="f0-nav-settings"]')
        page.wait_for_selector('[data-testid="f2-settings-nav"]')
        page.wait_for_selector('[data-testid="f2-strategy-panel"]')

    def _open_panel(self, page, nav_id: str) -> None:
        page.click(f'[data-testid="{nav_id}"]')
        panel_id = _PANEL_BY_NAV[nav_id]
        page.wait_for_selector(f'[data-testid="{panel_id}"]', state="visible")
        self.assertEqual(page.get_attribute(f'[data-testid="{nav_id}"]', "aria-current"), "page")

    @staticmethod
    def _requests_for(mon: dict, suffix: str, *, method: str | None = None) -> list[dict]:
        rows = [rec for rec in mon["requests"] if rec["path"].endswith(suffix)]
        if method is not None:
            rows = [rec for rec in rows if rec["method"] == method]
        return rows

    @staticmethod
    def _wait_until(page, predicate, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            page.wait_for_timeout(50)
        return bool(predicate())

    @staticmethod
    def _wait_count(page, selector: str, count: int, *, exact: bool = True) -> None:
        page.wait_for_function(
            "(arg) => { const n = document.querySelectorAll(arg.selector).length;"
            " return arg.exact ? n === arg.count : n >= arg.count; }",
            arg={"selector": selector, "count": count, "exact": exact},
        )

    @staticmethod
    def _enabled_controls(page, selector: str) -> list[str]:
        return page.locator(selector).evaluate_all(
            "els => els.filter(el => !el.disabled).map(el => "
            "(el.getAttribute('data-testid') || el.tagName + ':' + (el.textContent || '').trim()))")

    def test_five_panels_navigation_zero_cdn_and_clean_console(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        nav = page.locator('[data-testid="f2-settings-nav"]')
        for nav_id, panel_id in _PANELS:
            page.click(f'[data-testid="{nav_id}"]')
            panel = page.locator(f'[data-testid="{panel_id}"]')
            panel.wait_for(state="visible")
            self.assertEqual(page.get_attribute(f'[data-testid="{nav_id}"]', "aria-current"), "page")
            nav_box, panel_box = nav.bounding_box(), panel.bounding_box()
            self.assertIsNotNone(nav_box)
            self.assertIsNotNone(panel_box)
            self.assertLessEqual(nav_box["x"] + nav_box["width"], panel_box["x"] + 4)
            self.assertTrue(any(
                rec["path"].endswith("/api/v1/control-center/summary")
                for rec in mon["requests"]))
        self.assertEqual(page.locator('[data-testid="f0-legacy-link"]').count(), 0)
        self._assert_clean(mon)

    def _assert_floor_tier_options(self, page) -> None:
        for role in ("REVIEW", "SUP"):
            select = page.locator(f'[data-testid="f2-audit-min-tier-{role}"]')
            values = select.locator("option").evaluate_all("els => els.map(el => el.value)")
            self.assertNotIn("tier_s3", values)
            self.assertEqual(set(v for v in values if v), {"tier_s1", "tier_s2"})
            self.assertFalse(select.is_disabled())

    def _fill_strategy_edits(self, page) -> None:
        page.fill('[data-testid="f2-tier-mult-tier_s2"]', "0.7")
        page.fill('[data-testid="f2-tier-mult-tier_s3"]', "0.4")
        page.select_option('[data-testid="f2-audit-min-tier-REVIEW"]', "tier_s2")

    def _fill_pool_edits(self, page) -> None:
        card = page.locator(f'[data-testid="f2-pool-card"][data-pool="{_POOL_ID}"]')
        card.wait_for(state="visible")
        self.assertEqual(card.locator('[data-testid="f2-pool-id"]').inner_text(), _POOL_ID)
        gate = card.locator('[data-testid="f2-pool-gate-toggle"]')
        self.assertTrue(gate.is_checked())
        gate.uncheck()
        gate.check()
        auto_call = card.locator('[data-testid="f2-pool-auto-call"]')
        self.assertTrue(auto_call.is_checked())
        auto_call.uncheck()
        for key in ("EXEC", "REVIEW", "SUP", "ADVISORY"):
            box = card.locator(f'[data-testid="f2-pool-role-{key}"]')
            self.assertEqual(box.count(), 1)
            self.assertTrue(box.is_checked())
        card.locator('[data-testid="f2-pool-role-ADVISORY"]').uncheck()
        for key in ("REVIEW", "EXEC", "SUP"):
            box = card.locator(f'[data-testid="f2-pool-role-{key}"]')
            box.uncheck()
            box.check()
        model_row = card.locator(
            f'[data-testid="f2-model-row"][data-model-key="{_MODEL_KEY}"]')
        model_row.wait_for(state="visible")
        model_row.locator('[data-testid="f2-model-tier-select"]').select_option("tier_s2")
        card.locator('[data-testid="f2-pool-concurrency"]').fill("2")

    def _assert_config_bodies(self, mon: dict, action: str) -> None:
        reqs = self._requests_for(mon, f"/api/v1/config/{action}", method="POST")
        self.assertEqual(len(reqs), 2, [r["path"] for r in reqs])
        scoped = {}
        for rec in reqs:
            body = _request_json(rec)
            self.assertIsInstance(body, dict, action)
            scoped[body.get("target_scope")] = body
        self.assertEqual(set(scoped), {"project", "global"})
        proj, glob = scoped["project"]["patch"], scoped["global"]["patch"]
        self.assertEqual(proj.get("tier_taxonomy_version"), 2)
        self.assertIs(type(proj["tier_taxonomy_version"]), int)
        self.assertEqual(proj["model_credit_multipliers"]["tier_s2"], 0.7)
        self.assertEqual(proj["model_credit_multipliers"]["tier_s3"], 0.4)
        self.assertEqual(proj["audit_role_min_tiers"]["REVIEW"], "tier_s2")
        self.assertEqual(proj["model_tier_overrides"][_MODEL_KEY], "tier_s2")
        self.assertEqual(proj["pool_model_controls"][_POOL_ID]["default_auto_call"], False)
        self.assertEqual(set(proj["pool_allowed_roles"][_POOL_ID]), {"EXEC", "REVIEW", "SUP"})
        self.assertNotIn("pool_concurrency_limits", proj)
        self.assertNotIn("pool_allowed_roles", glob)
        self.assertNotIn("audit_role_min_tiers", glob)
        self.assertEqual(glob["pool_concurrency_limits"][_POOL_ID], 2)
        for patch in (proj, glob):
            if any(key in patch for key in _TIER_KEYS):
                self.assertIs(type(patch.get("tier_taxonomy_version")), int)
                self.assertEqual(patch["tier_taxonomy_version"], 2)
        if action == "apply":
            self.assertTrue(scoped["project"].get("expected_sha256"))
            self.assertTrue(scoped["global"].get("expected_sha256"))

    def _assert_saved_config_files(self) -> None:
        saved = _read_json(self.cfg_a)
        self.assertEqual(saved["model_credit_multipliers"]["tier_s2"], 0.7)
        self.assertEqual(saved["model_credit_multipliers"]["tier_s3"], 0.4)
        self.assertEqual(saved["model_tier_overrides"][_MODEL_KEY], "tier_s2")
        self.assertEqual(saved["audit_role_min_tiers"]["REVIEW"], "tier_s2")
        self.assertFalse(saved["pool_model_controls"][_POOL_ID]["default_auto_call"])
        global_saved = _read_json(self.global_path)
        self.assertEqual(global_saved["pool_concurrency_limits"][_POOL_ID], 2)

    def _assert_persisted_ui(self, page) -> None:
        self.assertEqual(page.input_value('[data-testid="f2-tier-mult-tier_s2"]'), "0.7")
        self.assertEqual(page.input_value('[data-testid="f2-tier-mult-tier_s3"]'), "0.4")
        self.assertEqual(
            page.input_value('[data-testid="f2-audit-min-tier-REVIEW"]'), "tier_s2")
        self._open_panel(page, "f2-nav-pools")
        card = page.locator(f'[data-testid="f2-pool-card"][data-pool="{_POOL_ID}"]')
        card.wait_for(state="visible")
        model_select = card.locator(
            f'[data-testid="f2-model-row"][data-model-key="{_MODEL_KEY}"] '
            '[data-testid="f2-model-tier-select"]')
        self.assertEqual(model_select.input_value(), "tier_s2")
        self.assertFalse(card.locator('[data-testid="f2-pool-auto-call"]').is_checked())
        self.assertEqual(card.locator('[data-testid="f2-pool-concurrency"]').input_value(), "2")
        self.assertFalse(card.locator('[data-testid="f2-pool-role-ADVISORY"]').is_checked())
        self.assertTrue(card.locator('[data-testid="f2-pool-role-REVIEW"]').is_checked())

    def _assert_cas_conflict_banner(self, page, mon: dict) -> None:
        raw = _read_json(self.cfg_a)
        raw["quorum_min_reviewers"] = 4
        _write_json(self.cfg_a, raw)
        model_select = page.locator(
            f'[data-testid="f2-model-row"][data-model-key="{_MODEL_KEY}"] '
            '[data-testid="f2-model-tier-select"]')
        model_select.select_option("tier_e3")
        page.wait_for_selector('[data-testid="f2-save-bar"]', state="visible")
        page.click('[data-testid="f2-config-apply"]')
        banner = page.locator('[data-testid="f2-cas-conflict"]')
        banner.wait_for(state="visible")
        self.assertIn("config_cas_conflict", banner.inner_text())
        self.assertEqual(page.locator('[data-testid="f2-cas-reload"]').count(), 1)
        statuses = [
            item["status"] for item in mon["responses"]
            if item["path"].endswith("/api/v1/config/apply") and item["method"] == "POST"
        ]
        self.assertIn(409, statuses)
        self.assertEqual(mon["external"], [])
        self.assertEqual(mon["pageerror"], [])
        unexpected = [msg for msg in mon["console"] if "status of 409" not in msg]
        self.assertEqual(unexpected, [], f"console errors: {unexpected}")

    def test_tier_ssot_v2_and_pool_card_real_cas_save_and_409_conflict(self) -> None:
        _seed_model_catalog(self.root_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._assert_floor_tier_options(page)
        self._fill_strategy_edits(page)
        self._open_panel(page, "f2-nav-pools")
        self._fill_pool_edits(page)
        self.assertEqual(page.locator('[data-testid="f2-save-bar"]').count(), 1)
        page.click('[data-testid="f2-config-preview"]')
        page.wait_for_selector('[data-testid="f2-preview-dialog"]', state="visible")
        page.wait_for_selector('[data-testid="f2-preview-changed-fields"]', state="visible")
        self._assert_config_bodies(mon, "preview")
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="f2-preview-dialog"]', state="detached")
        page.click('[data-testid="f2-config-apply"]')
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f2-save-status\"]')"
            "?.textContent || '').includes('已保存并生效')")
        self._assert_config_bodies(mon, "apply")
        self._assert_saved_config_files()
        page.reload(wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-settings"]')
        page.wait_for_selector('[data-testid="f2-strategy-panel"]')
        self._assert_persisted_ui(page)
        self._assert_cas_conflict_banner(page, mon)

    def _click_preset_preview(self, page) -> dict:
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/presets/preview")
            and r.request.method == "POST"
        ) as info:
            page.click('[data-testid="f2-preset-balanced_delivery"]')
        self.assertEqual(info.value.status, 200)
        return info.value.json()

    def test_team_presets_preview_and_governance_confirmation(self) -> None:
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root_a, {
            "schema": "project-coop-config/1",
            "project_id": _PROJECT_A,
            "quorum_min_reviewers": 3,
            "quorum_min_supervisors": 2,
            "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
            "require_plan_review": True,
        }, config_path=self.cfg_a, project_id=_PROJECT_A, key_path=self._owner_key_path)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        page.wait_for_selector('[data-testid="f2-presets-bar"]', state="visible")
        self._wait_count(page, '[data-testid^="f2-preset-"][data-preset-id]', 3)
        self.assertTrue(self._requests_for(mon, "/api/v1/presets"))
        preview = self._click_preset_preview(page)
        self.assertTrue(preview.get("field_diffs"))
        fields = {item.get("field") for item in preview["field_diffs"]}
        self.assertIn("quorum_min_reviewers", fields)
        self.assertIn("quorum_min_supervisors", fields)
        self.assertIn("quorum_feasibility", preview)
        self.assertTrue(preview.get("requires_governance_confirmation"))
        dialog = page.locator('[data-testid="f2-preset-dialog"]')
        dialog.wait_for(state="visible")
        dialog_text = dialog.inner_text()
        self.assertIn("字段变更", dialog_text)
        self.assertIn("审监可行性", dialog_text)
        confirm = page.locator('[data-testid="f2-preset-confirm-governance"]')
        confirm.wait_for(state="visible")
        apply_btn = page.locator('[data-testid="f2-preset-apply"]')
        self.assertTrue(apply_btn.is_disabled())
        confirm.check()
        quorum_confirm = page.locator('[data-testid="f2-preset-confirm-quorum"]')
        if quorum_confirm.count() > 0:
            quorum_confirm.check()
        self.assertFalse(apply_btn.is_disabled())
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/presets/apply")
            and r.request.method == "POST"
        ) as applied:
            apply_btn.click()
        self.assertEqual(applied.value.status, 200)
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f2-preset-notice\"]')"
            "?.textContent || '').includes('balanced_delivery')")
        saved = _read_json(self.cfg_a)
        self.assertEqual(saved["quorum_min_reviewers"], 2)
        self.assertEqual(saved["quorum_min_supervisors"], 1)
        self._assert_clean(mon)

    def _open_plugins_panel(self, page) -> None:
        self._open_panel(page, "f2-nav-plugins")
        self._wait_count(page, '[data-testid="f2-plugin-card"]', 3)
        page.wait_for_selector(
            '[data-testid="f2-plugin-card"][data-plugin-id="project_spec.trellis"]')

    def _assert_plugin_sheet(self, page, full_sha: str, short_sha: str) -> None:
        card = page.locator(
            '[data-testid="f2-plugin-card"][data-plugin-id="project_spec.trellis"]')
        card.locator('[data-testid="f2-plugin-inspect"]').click()
        sheet = page.locator('[data-testid="f2-plugin-sheet"]')
        sheet.wait_for(state="visible")
        table = sheet.locator('[data-testid="f2-plugin-specs-table"]')
        table.wait_for(state="visible")
        text = sheet.inner_text()
        self.assertIn(".trellis/spec/sample.md", text)
        self.assertIn(short_sha, table.inner_text())
        self.assertNotIn(full_sha, table.inner_text())
        self.assertIn("task-demo", text)
        self.assertIn("PRD", text)
        page.keyboard.press("Escape")
        sheet.wait_for(state="detached")

    def _toggle_trellis(self, page, *, expect_enabled: bool) -> None:
        card = page.locator(
            '[data-testid="f2-plugin-card"][data-plugin-id="project_spec.trellis"]')
        button = card.locator('[data-testid="f2-plugin-toggle"]')
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/plugins/toggle")
            and r.request.method == "POST"
        ) as info:
            button.click()
        self.assertEqual(info.value.status, 200)
        body = json.loads(info.value.request.post_data or "{}")
        self.assertEqual(body.get("plugin_id"), "project_spec.trellis")
        self.assertEqual(body.get("enabled"), expect_enabled)
        self.assertTrue(body.get("expected_sha256"))
        expected = "已启用" if expect_enabled else "已停用"
        page.wait_for_function(
            "(arg) => (document.querySelector('[data-testid=\"f2-plugin-card\"]"
            "[data-plugin-id=\"project_spec.trellis\"] [data-testid=\"f2-plugin-status\"]')"
            "?.textContent || '').includes(arg)", arg=expected)

    def test_plugins_market_search_detail_sheet_and_toggle(self) -> None:
        spec_path, _prd = _seed_trellis_files(self.root_a)
        full_sha = hashlib.sha256(spec_path.read_bytes()).hexdigest()
        cfg = _read_json(self.cfg_a)
        cfg["enabled_plugins"] = ["project_spec.trellis", "builtin.doc_governance"]
        _write_json(self.cfg_a, cfg)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._open_plugins_panel(page)
        self.assertTrue(self._requests_for(mon, "/api/v1/plugins", method="GET"))
        page.fill('[data-testid="f2-plugin-search"]', "Trellis")
        self._wait_count(page, '[data-testid="f2-plugin-card"]', 1)
        self.assertEqual(
            page.locator('[data-testid="f2-plugin-card"]').first.get_attribute("data-plugin-id"),
            "project_spec.trellis")
        page.fill('[data-testid="f2-plugin-search"]', "")
        self._wait_count(page, '[data-testid="f2-plugin-card"]', 3)
        page.click('[data-testid="f2-plugin-filter-disabled"]')
        self._wait_count(page, '[data-testid="f2-plugin-card"]', 1)
        page.click('[data-testid="f2-plugin-filter-enabled"]')
        self._wait_count(page, '[data-testid="f2-plugin-card"]', 2)
        page.click('[data-testid="f2-plugin-filter-all"]')
        self._wait_count(page, '[data-testid="f2-plugin-card"]', 3)
        self._assert_plugin_sheet(page, full_sha, full_sha[:8])
        self._toggle_trellis(page, expect_enabled=False)
        self.assertNotIn("project_spec.trellis", _read_json(self.cfg_a)["enabled_plugins"])
        page.reload(wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-settings"]')
        page.wait_for_selector('[data-testid="f2-strategy-panel"]')
        self._open_panel(page, "f2-nav-plugins")
        page.wait_for_selector(
            '[data-testid="f2-plugin-card"][data-plugin-id="project_spec.trellis"]')
        status = page.locator(
            '[data-testid="f2-plugin-card"][data-plugin-id="project_spec.trellis"] '
            '[data-testid="f2-plugin-status"]')
        self.assertIn("已停用", status.inner_text())
        self._toggle_trellis(page, expect_enabled=True)
        self.assertIn("project_spec.trellis", _read_json(self.cfg_a)["enabled_plugins"])
        self._assert_clean(mon)

    def _seed_external_repo(self) -> Path:
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "allowed_import_roots": [str(self.sandbox)],
            "allowed_remote_hosts": [],
        })
        repo = self.sandbox / "ext-repo"
        (repo / ".git").mkdir(parents=True, exist_ok=True)
        (repo / "README.md").write_text("# External Repo\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text("[project]\nname = 'ext'\n", encoding="utf-8")
        return repo

    def _exercise_inspect_onboard(self, page, repo: Path) -> None:
        page.fill('[data-testid="f2-inspect-path"]', str(repo))
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/projects/inspect")
            and r.request.method == "POST"
        ) as inspected:
            page.click('[data-testid="f2-inspect-btn"]')
        self.assertEqual(inspected.value.status, 200)
        preview = page.locator('[data-testid="f2-inspect-preview"]')
        preview.wait_for(state="visible")
        preview_text = preview.inner_text()
        self.assertIn("可零侵入（observe）", preview_text)
        self.assertIn("Git 仓库", preview_text)
        self.assertIn("ext-repo", preview_text)
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/projects/onboard")
            and r.request.method == "POST"
        ) as onboarded:
            page.click('[data-testid="f2-onboard-btn"]')
        self.assertEqual(onboarded.value.status, 200)
        body = json.loads(onboarded.value.request.post_data or "{}")
        self.assertEqual(body.get("mode"), "observe")
        notice = page.locator('[data-testid="f2-onboard-notice"]')
        notice.wait_for(state="visible")
        self.assertIn("observe", notice.inner_text())
        self.assertIn("ext-repo", notice.inner_text())

    def _exercise_qr_devices_and_nginx(self, page, mon: dict) -> None:
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/pair/challenge")
            and r.request.method == "POST"
        ) as challenge:
            page.click('[data-testid="f2-pair-generate"]')
        self.assertEqual(challenge.value.status, 200)
        qr_img = page.locator('[data-testid="f2-pair-qr-img"]')
        qr_img.wait_for(state="visible")
        src = qr_img.get_attribute("src") or ""
        self.assertTrue(src.startswith(_QR_PREFIX), src[:64])
        self.assertEqual(qr_img.evaluate("el => el.tagName"), "IMG")
        self.assertEqual(
            page.locator(
                '[data-testid="f2-pair-challenge"] '
                'svg[aria-label="Device pairing QR code"]').count(), 0)
        self.assertIn('<svg', unquote(src[len(_QR_PREFIX):]))
        self.assertIn('aria-label="Device pairing QR code"', unquote(src[len(_QR_PREFIX):]))
        self._pair_device("operator", label="operator-e2e")
        page.click('[data-testid="f2-devices-refresh"]')
        page.wait_for_selector('[data-testid="f2-device-row"]')
        row = page.locator('[data-testid="f2-device-row"]', has_text="operator-e2e").first
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/devices/revoke")
            and r.request.method == "POST"
        ) as revoked:
            row.locator('[data-testid="f2-device-revoke"]').click()
        self.assertEqual(revoked.value.status, 200)
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('[data-testid=\"f2-device-row\"]'))"
            ".some(row => row.textContent.includes('operator-e2e')"
            " && row.textContent.includes('已撤销'))")
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/tunnel/nginx-snippet")
            and r.request.method == "POST"
        ) as snippet:
            page.click('[data-testid="f2-tunnel-nginx-btn"]')
        self.assertEqual(snippet.value.status, 200)
        output = page.locator('[data-testid="f2-tunnel-nginx-output"]')
        output.wait_for(state="visible")
        conf = output.inner_text()
        self.assertIn("proxy_pass", conf)
        self.assertIn("location", conf)
        self.assertTrue(self._requests_for(mon, "/api/v1/tunnel/nginx-snippet", method="POST"))

    def test_interconnect_project_inspect_onboard_qr_safe_img_and_tunnel_nginx(self) -> None:
        repo = self._seed_external_repo()
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._open_panel(page, "f2-nav-interconnect")
        self._exercise_inspect_onboard(page, repo)
        self._exercise_qr_devices_and_nginx(page, mon)
        self._assert_clean(mon)

    def _assert_analytics_requests(self, mon: dict) -> None:
        analytics = self._requests_for(mon, "/api/v1/analytics")
        self.assertTrue(analytics, "unified analytics was not requested")
        for rec in analytics:
            self.assertEqual(_query_first(rec, "format"), "unified")
        deprecated = self._requests_for(mon, "/api/v1/control-center/analytics")
        self.assertEqual(deprecated, [], "deprecated analytics endpoint must never be called")

    def _exercise_diagnostics_toolbar(self, page, mon: dict) -> None:
        page.wait_for_selector('[data-testid="f2-diag-kpi-tasks"]', state="visible")
        self._assert_analytics_requests(mon)
        page.click('[data-testid="f2-diag-window-7"]')
        self.assertTrue(self._wait_until(page, lambda: any(
            _query_first(rec, "window_days") == "7"
            for rec in self._requests_for(mon, "/api/v1/analytics"))))
        page.click('[data-testid="f2-diag-window-90"]')
        self.assertTrue(self._wait_until(page, lambda: any(
            _query_first(rec, "window_days") == "90"
            for rec in self._requests_for(mon, "/api/v1/analytics"))))
        page.click('[data-testid="f2-diag-scope-all"]')
        self.assertTrue(self._wait_until(page, lambda: any(
            _query_first(rec, "scope") == "all" and not rec["query"].get("project")
            for rec in self._requests_for(mon, "/api/v1/analytics"))))
        last = self._requests_for(mon, "/api/v1/analytics")[-1]
        self.assertEqual(_query_first(last, "scope"), "all")
        self.assertEqual(_query_first(last, "window_days"), "90")
        self.assertEqual(_query_first(last, "format"), "unified")
        self._assert_analytics_requests(mon)

    def _exercise_ops_tools(self, page, mon: dict) -> None:
        page.click('[data-testid="f2-ops-toggle"]')
        page.wait_for_selector('[data-testid="f2-ops-gc"]', state="visible")
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/gc/plan")
            and r.request.method == "POST"
        ) as gc_resp:
            page.click('[data-testid="f2-gc-plan-btn"]')
        self.assertEqual(gc_resp.value.status, 200)
        page.wait_for_selector('[data-testid="f2-gc-plan-summary"]', state="visible")
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/docs/audit")
            and r.request.method == "POST"
        ) as docs_resp:
            page.click('[data-testid="f2-docs-audit-btn"]')
        self.assertEqual(docs_resp.value.status, 200)
        page.wait_for_selector('[data-testid="f2-docs-gates"]', state="visible")
        self.assertIn("aligned", page.locator('[data-testid="f2-docs-gates"]').inner_text())
        self.assertTrue(self._requests_for(mon, "/api/v1/bootstrap/status", method="GET"))
        page.wait_for_selector('[data-testid="f2-bootstrap-summary"]', state="visible")
        panel_text = page.locator('[data-testid="f2-diagnostics-panel"]').inner_text()
        self.assertNotIn("文档与治理审计失败", panel_text)
        self.assertNotIn("预演清理计划失败", panel_text)

    def test_diagnostics_unified_analytics_zero_deprecated_and_ops_post_tools(self) -> None:
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._open_panel(page, "f2-nav-diagnostics")
        self._exercise_diagnostics_toolbar(page, mon)
        self._exercise_ops_tools(page, mon)
        self._assert_analytics_requests(mon)
        statuses = [
            item["status"] for item in mon["responses"]
            if item["path"].endswith(("/api/v1/analytics", "/api/v1/gc/plan", "/api/v1/docs/audit"))
        ]
        self.assertTrue(statuses)
        self.assertTrue(all(status == 200 for status in statuses), statuses)
        self._assert_clean(mon)

    def _exercise_project_switch(self, page) -> None:
        page.fill('[data-testid="f2-tier-mult-tier_s2"]', "0.5")
        page.wait_for_selector('[data-testid="f2-save-bar"]', state="visible")
        self.assertIn("项目层 1 项", page.locator('[data-testid="f2-save-bar"]').inner_text())
        page.wait_for_selector(f'#f0-project-switcher option[value="{_PROJECT_B}"]', state="attached")
        page.select_option("#f0-project-switcher", _PROJECT_B)
        page.wait_for_selector('[data-testid="f2-save-bar"]', state="detached")
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f2-quorum-reviewers\"]')?.value === '3'")
        self.assertEqual(page.input_value('[data-testid="f2-tier-mult-tier_s2"]'), "")
        self.assertIn(f"project={_PROJECT_B}", page.url)

    def _exercise_viewer_panels(self, page) -> None:
        page.wait_for_selector('[data-testid="f2-viewer-readonly-banner"]', state="visible")
        enabled = self._enabled_controls(page, '[data-testid="f2-strategy-panel"] input, '
                                                   '[data-testid="f2-strategy-panel"] select, '
                                                   '[data-testid="f2-strategy-panel"] button')
        self.assertEqual(enabled, [], f"strategy write controls enabled: {enabled}")
        self._open_panel(page, "f2-nav-pools")
        page.wait_for_selector('[data-testid="f2-pools-readonly-empty"]', state="visible")
        self.assertTrue(page.locator('[data-testid="f2-discover-scan"]').is_disabled())
        self.assertEqual(page.locator('[data-testid="f2-pool-card"]').count(), 0)
        self._open_panel(page, "f2-nav-plugins")
        page.wait_for_selector('[data-testid="f2-plugin-card"]')
        toggles = page.locator('[data-testid="f2-plugin-toggle"]')
        self.assertGreaterEqual(toggles.count(), 1)
        for idx in range(toggles.count()):
            self.assertTrue(toggles.nth(idx).is_disabled())
        self.assertIn("只读视图不可启停插件",
                      page.locator('[data-testid="f2-plugins-panel"]').inner_text())
        self._open_panel(page, "f2-nav-interconnect")
        page.wait_for_selector('[data-testid="f2-devices-list"]', state="visible")
        self.assertIn("只读视图不加载已配对设备列表",
                      page.locator('[data-testid="f2-devices-list"]').inner_text())
        enabled = self._enabled_controls(
            page, '[data-testid="f2-interconnect-panel"] input, '
                  '[data-testid="f2-interconnect-panel"] select, '
                  '[data-testid="f2-interconnect-panel"] button')
        self.assertEqual(enabled, [], f"interconnect write controls enabled: {enabled}")
        self._open_panel(page, "f2-nav-diagnostics")
        page.wait_for_selector('[data-testid="f2-diag-kpi-tasks"]', state="visible")
        page.click('[data-testid="f2-ops-toggle"]')
        page.wait_for_selector('[data-testid="f2-ops-bootstrap"]', state="visible")
        for test_id in ("f2-gc-plan-btn", "f2-gc-apply-btn", "f2-docs-audit-btn",
                        "f2-bootstrap-ingest-btn", "f2-bootstrap-rollback-btn",
                        "f2-bootstrap-trial-id", "f2-bootstrap-reason"):
            self.assertTrue(
                page.locator(f'[data-testid="{test_id}"]').is_disabled(),
                f"{test_id} should be disabled for viewer")

    def _assert_viewer_redacted_summaries(self, page) -> None:
        self._open_panel(page, "f2-nav-interconnect")
        whitelist = page.locator('[data-testid="f2-global-whitelist"]')
        whitelist.locator("summary").click()
        wl_text = whitelist.inner_text()
        self.assertIn("只读视图已脱敏", wl_text)
        self.assertNotIn("本地根目录 0", wl_text)
        self.assertNotIn("当前为空", wl_text)
        self._open_panel(page, "f2-nav-diagnostics")
        page.click('[data-testid="f2-ops-toggle"]')
        bs = page.locator('[data-testid="f2-bootstrap-summary"]')
        bs.wait_for(state="visible")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f2-bootstrap-summary\"]')"
            "?.textContent || '').includes('无待处理')")
        bs_text = bs.inner_text()
        self.assertIn("条目 0", bs_text)
        self.assertIn("observation 0", bs_text)
        page.click('[data-testid="f0-nav-workbench"]')
        pools_kpi = page.locator('[data-testid="f3-kpi-pools"]')
        pools_kpi.wait_for(state="visible")
        page.wait_for_function(
            "() => (document.querySelector('[data-testid=\"f3-kpi-pools\"]')"
            "?.textContent || '').includes('1 / 1')")
        self.assertIn("1 / 1", pools_kpi.inner_text())

    def test_project_switch_clears_unsaved_drafts_and_viewer_readonly_isolation(self) -> None:
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "allowed_import_roots": [str(self.sandbox)],
            "allowed_remote_hosts": ["git.example.com"],
        })
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root_b, {
            "schema": "project-coop-config/1",
            "project_id": _PROJECT_B,
            "quorum_min_reviewers": 3,
            "pool_gates": {_POOL_ID: True},
        }, config_path=self.cfg_b, project_id=_PROJECT_B, key_path=self._owner_key_path)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._exercise_project_switch(page)
        self._assert_clean(mon)
        v_ctx, v_page = self._new_page()
        v_mon = self._monitors(v_page)
        self._open_settings(v_page, role="viewer", project=_PROJECT_B)
        self._exercise_viewer_panels(v_page)
        self._assert_viewer_redacted_summaries(v_page)
        self.assertEqual(self._requests_for(v_mon, "/api/v1/devices"), [])
        forbidden = [
            item for item in v_mon["responses"]
            if item["status"] == 403
            or item["path"].endswith("/api/v1/devices")
        ]
        self.assertEqual(forbidden, [])
        summary_reqs = self._requests_for(v_mon, "/api/v1/control-center/summary")
        self.assertTrue(summary_reqs)
        headers = summary_reqs[-1]["headers"]
        self.assertTrue(headers.get("authorization", "").startswith("Bearer "))
        self.assertNotIn("x-synodx-session-token", headers)
        self._assert_clean(v_mon)

    def _summary_digests(self) -> tuple[str | None, str | None]:
        status, summary = self._http(
            f"/api/v1/control-center/summary?project={_PROJECT_A}")
        self.assertEqual(status, 200, summary)
        return summary.get("project_sha256"), summary.get("global_sha256")

    def _assert_scope_pressed(self, page, expected: str) -> None:
        project = page.locator('[data-testid="f2-write-scope-project"]')
        glob = page.locator('[data-testid="f2-write-scope-global"]')
        project.wait_for(state="visible")
        self.assertEqual(
            project.get_attribute("aria-pressed"),
            "true" if expected == "project" else "false")
        self.assertEqual(
            glob.get_attribute("aria-pressed"),
            "true" if expected == "global" else "false")

    def _select_scope(self, page, scope: str) -> None:
        page.click(f'[data-testid="f2-write-scope-{scope}"]')
        self._assert_scope_pressed(page, scope)
        if scope == "global":
            hint = page.locator('[data-testid="f2-write-scope-global-hint"]')
            hint.wait_for(state="visible")
            self.assertIn("共享字段写入全局默认层", hint.inner_text())

    def _config_request_bodies(self, mon: dict, action: str) -> list[dict]:
        bodies: list[dict] = []
        for rec in self._requests_for(mon, f"/api/v1/config/{action}", method="POST"):
            body = _request_json(rec)
            self.assertIsInstance(body, dict, action)
            bodies.append(body)
        return bodies

    def _preview_config(self, page, mon: dict, scope: str, base_sha: str) -> dict:
        with page.expect_response(
            lambda r: r.url.split("?")[0].endswith("/api/v1/config/preview")
            and r.request.method == "POST"
        ) as info:
            page.click('[data-testid="f2-config-preview"]')
        self.assertEqual(info.value.status, 200)
        result = info.value.json()
        self.assertEqual(result.get("target_scope"), scope)
        self.assertEqual(result.get("base_sha256"), base_sha)
        page.wait_for_selector('[data-testid="f2-preview-dialog"]', state="visible")
        page.wait_for_selector(
            '[data-testid="f2-preview-changed-fields"]', state="visible")
        body = self._config_request_bodies(mon, "preview")[-1]
        self.assertEqual(body.get("target_scope"), scope)
        return body

    def _close_preview_dialog(self, page) -> None:
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="f2-preview-dialog"]', state="detached")

    def _apply_config(self, page, expected_text: str) -> None:
        page.wait_for_selector('[data-testid="f2-config-apply"]', state="visible")
        page.click('[data-testid="f2-config-apply"]')
        page.wait_for_function(
            "(arg) => (document.querySelector('[data-testid=\"f2-save-status\"]')"
            "?.textContent || '').includes(arg)", arg=expected_text)

    def _fill_global_scope_edits(self, page) -> None:
        page.fill('[data-testid="f2-tier-mult-tier_s2"]', "0.65")
        self._open_panel(page, "f2-nav-pools")
        card = page.locator(
            f'[data-testid="f2-pool-card"][data-pool="{_POOL_ID}"]')
        card.wait_for(state="visible")
        auto_call = card.locator('[data-testid="f2-pool-auto-call"]')
        self.assertTrue(auto_call.is_checked())
        auto_call.uncheck()
        model_row = card.locator(
            f'[data-testid="f2-model-row"][data-model-key="{_MODEL_KEY}"]')
        model_row.wait_for(state="visible")
        model_row.locator(
            '[data-testid="f2-model-tier-select"]').select_option("tier_s2")

    def _fill_project_scope_edits(self, page) -> None:
        self._open_panel(page, "f2-nav-strategy")
        page.wait_for_function(
            "() => document.querySelector('[data-testid=\"f2-tier-mult-tier_s2\"]')"
            "?.value === '0.65'")
        page.fill('[data-testid="f2-tier-mult-tier_s2"]', "0.75")
        self._open_panel(page, "f2-nav-pools")
        card = page.locator(
            f'[data-testid="f2-pool-card"][data-pool="{_POOL_ID}"]')
        card.wait_for(state="visible")
        advisory = card.locator('[data-testid="f2-pool-role-ADVISORY"]')
        self.assertTrue(advisory.is_checked())
        advisory.uncheck()

    def _assert_global_shared_patch(self, patch: dict) -> None:
        self.assertIs(type(patch.get("tier_taxonomy_version")), int)
        self.assertEqual(patch["tier_taxonomy_version"], 2)
        self.assertEqual(patch["model_credit_multipliers"]["tier_s2"], 0.65)
        self.assertEqual(patch["model_tier_overrides"][_MODEL_KEY], "tier_s2")
        self.assertFalse(
            patch["pool_model_controls"][_POOL_ID]["default_auto_call"])
        # pool_allowed_roles is project-only per plan §1 / backend scope guard.
        self.assertNotIn("pool_allowed_roles", patch)

    def _assert_project_shared_patch(self, patch: dict) -> None:
        self.assertIs(type(patch.get("tier_taxonomy_version")), int)
        self.assertEqual(patch["tier_taxonomy_version"], 2)
        self.assertEqual(patch["model_credit_multipliers"]["tier_s2"], 0.75)
        roles = patch["pool_allowed_roles"][_POOL_ID]
        self.assertEqual(set(roles), {"EXEC", "REVIEW", "SUP"})
        self.assertNotIn("pool_model_controls", patch)

    def _assert_global_shared_saved(self, project_before: dict, project_sha: str) -> None:
        saved = _read_json(self.global_path)
        self.assertEqual(saved["model_credit_multipliers"]["tier_s2"], 0.65)
        self.assertEqual(saved["model_tier_overrides"][_MODEL_KEY], "tier_s2")
        self.assertFalse(
            saved["pool_model_controls"][_POOL_ID]["default_auto_call"])
        self.assertEqual(saved.get("tier_taxonomy_version"), 2)
        self.assertNotIn("pool_allowed_roles", saved)
        self.assertEqual(_read_json(self.cfg_a), project_before)
        status, summary = self._http(
            f"/api/v1/control-center/summary?project={_PROJECT_A}")
        self.assertEqual(status, 200)
        self.assertEqual(summary.get("project_sha256"), project_sha)
        effective = summary.get("effective_config") or {}
        self.assertEqual(effective["model_credit_multipliers"]["tier_s2"], 0.65)
        self.assertEqual(effective["model_tier_overrides"][_MODEL_KEY], "tier_s2")
        controls = summary.get("effective_pool_model_controls") or {}
        self.assertFalse(controls[_POOL_ID]["default_auto_call"])

    def _assert_project_shared_saved(self, global_before: dict) -> None:
        saved = _read_json(self.cfg_a)
        self.assertEqual(saved["model_credit_multipliers"]["tier_s2"], 0.75)
        roles = saved["pool_allowed_roles"][_POOL_ID]
        self.assertEqual(set(roles), {"EXEC", "REVIEW", "SUP"})
        self.assertEqual(saved.get("tier_taxonomy_version"), 2)
        self.assertEqual(_read_json(self.global_path), global_before)

    def _assert_scope_persisted_after_reload(self, page) -> None:
        page.reload(wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-settings"]')
        page.wait_for_selector('[data-testid="f2-strategy-panel"]')
        self._assert_scope_pressed(page, "project")
        self.assertEqual(
            page.input_value('[data-testid="f2-tier-mult-tier_s2"]'), "0.75")
        self._open_panel(page, "f2-nav-pools")
        card = page.locator(
            f'[data-testid="f2-pool-card"][data-pool="{_POOL_ID}"]')
        card.wait_for(state="visible")
        self.assertFalse(
            card.locator('[data-testid="f2-pool-role-ADVISORY"]').is_checked())
        self.assertFalse(
            card.locator('[data-testid="f2-pool-auto-call"]').is_checked())
        model_select = card.locator(
            f'[data-testid="f2-model-row"][data-model-key="{_MODEL_KEY}"] '
            '[data-testid="f2-model-tier-select"]')
        self.assertEqual(model_select.input_value(), "tier_s2")

    def _assert_global_cas_conflict(
        self, page, mon: dict, stale_global_sha: str
    ) -> None:
        raw = _read_json(self.global_path)
        raw["pool_usage_weights"] = {_POOL_ID: 3}
        _write_json(self.global_path, raw)
        self._select_scope(page, "global")
        self._open_panel(page, "f2-nav-strategy")
        page.fill('[data-testid="f2-tier-mult-tier_s2"]', "0.55")
        page.wait_for_selector('[data-testid="f2-save-bar"]', state="visible")
        page.click('[data-testid="f2-config-apply"]')
        banner = page.locator('[data-testid="f2-cas-conflict"]')
        banner.wait_for(state="visible")
        text = banner.inner_text()
        self.assertIn("全局层", text)
        self.assertIn("config_cas_conflict", text)
        self.assertEqual(page.locator('[data-testid="f2-cas-reload"]').count(), 1)
        apply_body = self._config_request_bodies(mon, "apply")[-1]
        self.assertEqual(apply_body.get("target_scope"), "global")
        self.assertEqual(apply_body.get("expected_sha256"), stale_global_sha)
        statuses = [
            item["status"] for item in mon["responses"]
            if item["path"].endswith("/api/v1/config/apply")
            and item["method"] == "POST"
        ]
        self.assertIn(409, statuses)
        saved = _read_json(self.global_path)
        self.assertEqual(saved["pool_usage_weights"][_POOL_ID], 3)
        self.assertEqual(saved["model_credit_multipliers"]["tier_s2"], 0.65)

    def test_shared_fields_project_and_global_scope_switch_preview_apply_and_cas(self) -> None:
        _seed_model_catalog(self.root_a)
        project_sha, global_sha = self._summary_digests()
        self.assertTrue(project_sha)
        self.assertTrue(global_sha)
        project_before = _read_json(self.cfg_a)
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._assert_scope_pressed(page, "project")
        self._select_scope(page, "global")
        self._fill_global_scope_edits(page)
        bar_text = page.locator('[data-testid="f2-save-bar"]').inner_text()
        self.assertIn("项目层 0 项", bar_text)
        self.assertIn("全局层 3 项", bar_text)
        preview_body = self._preview_config(page, mon, "global", global_sha)
        self.assertEqual(
            len(self._config_request_bodies(mon, "preview")), 1)
        self._assert_global_shared_patch(preview_body["patch"])
        self._close_preview_dialog(page)
        self._apply_config(page, "已保存并生效（全局层）")
        apply_bodies = self._config_request_bodies(mon, "apply")
        self.assertEqual(len(apply_bodies), 1)
        self.assertEqual(apply_bodies[0].get("target_scope"), "global")
        self.assertEqual(apply_bodies[0].get("expected_sha256"), global_sha)
        self._assert_global_shared_patch(apply_bodies[0]["patch"])
        self._assert_global_shared_saved(project_before, project_sha)
        project_sha_after, global_sha_after = self._summary_digests()
        self.assertEqual(project_sha_after, project_sha)
        self.assertNotEqual(global_sha_after, global_sha)
        global_before = _read_json(self.global_path)
        self._select_scope(page, "project")
        self._fill_project_scope_edits(page)
        bar_text = page.locator('[data-testid="f2-save-bar"]').inner_text()
        self.assertIn("项目层 2 项", bar_text)
        self.assertIn("全局层 0 项", bar_text)
        preview_body = self._preview_config(
            page, mon, "project", project_sha_after)
        self.assertEqual(
            len(self._config_request_bodies(mon, "preview")), 2)
        self._assert_project_shared_patch(preview_body["patch"])
        self._close_preview_dialog(page)
        self._apply_config(page, "已保存并生效（项目层）")
        apply_bodies = self._config_request_bodies(mon, "apply")
        self.assertEqual(len(apply_bodies), 2)
        self.assertEqual(apply_bodies[-1].get("target_scope"), "project")
        self.assertEqual(
            apply_bodies[-1].get("expected_sha256"), project_sha_after)
        self._assert_project_shared_patch(apply_bodies[-1]["patch"])
        self._assert_project_shared_saved(global_before)
        self._assert_scope_persisted_after_reload(page)
        _, stale_global_sha = self._summary_digests()
        self.assertEqual(stale_global_sha, global_sha_after)
        self._assert_global_cas_conflict(page, mon, stale_global_sha)
        statuses = [
            item["status"] for item in mon["responses"]
            if item["path"].endswith(
                ("/api/v1/config/preview", "/api/v1/config/apply"))
            and item["method"] == "POST"
        ]
        self.assertEqual(statuses, [200, 200, 200, 200, 409])
        self.assertEqual(mon["external"], [])
        self.assertEqual(mon["pageerror"], [])
        unexpected = [
            msg for msg in mon["console"] if "status of 409" not in msg]
        self.assertEqual(unexpected, [], f"console errors: {unexpected}")

    def _seed_cross_layer_isolation_configs(self) -> None:
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "tier_taxonomy_version": 2,
            "pool_usage_weights": {"pool-alpha": 1.0, "pool-beta": 1.0},
            "model_credit_multipliers": {"tier_s2": 0.65},
        })
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root_a, {
            "schema": "project-coop-config/1",
            "project_id": _PROJECT_A,
            "tier_taxonomy_version": 2,
            "pool_usage_weights": {"pool-alpha": 2.0},
            "pool_gates": {"pool-alpha": False},
            "model_tier_overrides": {"pool-alpha:alpha-1": "tier_s2"},
        }, config_path=self.cfg_a, project_id=_PROJECT_A, key_path=self._owner_key_path)

    def _pool_card(self, page, pool_id: str):
        card = page.locator(
            f'[data-testid="f2-pool-card"][data-pool="{pool_id}"]')
        card.wait_for(state="visible")
        return card

    def _fill_global_beta_pool_edits(self, page) -> None:
        self._open_panel(page, "f2-nav-pools")
        alpha = self._pool_card(page, "pool-alpha")
        self.assertEqual(
            alpha.locator('[data-testid="f2-pool-weight"]').input_value(), "2")
        self.assertFalse(
            alpha.locator('[data-testid="f2-pool-gate-toggle"]').is_checked())
        alpha.locator('[data-testid="f2-pool-inactive-toggle"]').click()
        alpha_model = alpha.locator(
            '[data-testid="f2-model-row"][data-model-key="pool-alpha:alpha-1"]')
        alpha_model.wait_for(state="visible")
        self.assertEqual(
            alpha_model.locator(
                '[data-testid="f2-model-tier-select"]').input_value(),
            "tier_s2")
        beta = self._pool_card(page, "pool-beta")
        beta_model = beta.locator(
            '[data-testid="f2-model-row"][data-model-key="pool-beta:beta-1"]')
        beta_model.wait_for(state="visible")
        weight = beta.locator('[data-testid="f2-pool-weight"]')
        self.assertEqual(weight.input_value(), "1")
        weight.fill("3")
        gate = beta.locator('[data-testid="f2-pool-gate-toggle"]')
        self.assertTrue(gate.is_checked())
        gate.uncheck()
        self.assertEqual(
            alpha.locator('[data-testid="f2-pool-weight"]').input_value(), "2")
        self.assertFalse(
            alpha.locator('[data-testid="f2-pool-gate-toggle"]').is_checked())

    def _assert_mixed_scope_drafts(self, page) -> None:
        bar = page.locator('[data-testid="f2-save-bar"]')
        bar.wait_for(state="visible")
        text = bar.inner_text()
        self.assertIn("项目层 1 项", text)
        self.assertIn("全局层 3 项", text)

    def _assert_cross_layer_apply_requests(self, mon: dict) -> None:
        bodies = self._config_request_bodies(mon, "apply")
        self.assertEqual(len(bodies), 2)
        by_scope = {body.get("target_scope"): body for body in bodies}
        self.assertEqual(set(by_scope), {"project", "global"})
        project_patch = by_scope["project"]["patch"]
        global_patch = by_scope["global"]["patch"]
        self.assertEqual(project_patch, {
            "model_credit_multipliers": {"tier_s2": 0.75},
            "tier_taxonomy_version": 2,
        })
        self.assertEqual(
            global_patch["pool_usage_weights"], {"pool-beta": 3.0})
        self.assertEqual(
            global_patch["model_credit_multipliers"], {"tier_s3": 0.45})
        self.assertEqual(global_patch["pool_gates"], {"pool-beta": False})
        self.assertIs(type(global_patch.get("tier_taxonomy_version")), int)
        self.assertEqual(global_patch["tier_taxonomy_version"], 2)
        self.assertEqual(set(global_patch), {
            "pool_usage_weights",
            "model_credit_multipliers",
            "pool_gates",
            "tier_taxonomy_version",
        })
        serialized = json.dumps(global_patch, sort_keys=True)
        self.assertNotIn("pool-alpha", serialized)
        self.assertNotIn("tier_s2", serialized)
        self.assertTrue(by_scope["project"].get("expected_sha256"))
        self.assertTrue(by_scope["global"].get("expected_sha256"))
        statuses = [
            item["status"] for item in mon["responses"]
            if item["path"].endswith("/api/v1/config/apply")
            and item["method"] == "POST"
        ]
        self.assertEqual(statuses, [200, 200])

    def _assert_cross_layer_saved_files(self) -> None:
        global_saved = _read_json(self.global_path)
        self.assertEqual(global_saved["pool_usage_weights"], {
            "pool-alpha": 1.0, "pool-beta": 3.0})
        self.assertEqual(global_saved["model_credit_multipliers"], {
            "tier_s2": 0.65, "tier_s3": 0.45})
        self.assertNotIn("pool-alpha", global_saved.get("pool_gates") or {})
        self.assertEqual(
            global_saved.get("pool_gates"), {"pool-beta": False})
        self.assertNotIn(
            "pool-alpha", global_saved.get("model_tier_overrides") or {})
        self.assertNotIn("model_tier_overrides", global_saved)
        project_saved = _read_json(self.cfg_a)
        self.assertEqual(
            project_saved["pool_usage_weights"], {"pool-alpha": 2.0})
        self.assertEqual(
            project_saved["model_credit_multipliers"], {"tier_s2": 0.75})
        self.assertIs(project_saved["pool_gates"]["pool-alpha"], False)
        self.assertEqual(
            project_saved["model_tier_overrides"]["pool-alpha:alpha-1"],
            "tier_s2")
        self.assertNotIn("tier_s3", project_saved["model_credit_multipliers"])
        self.assertNotIn("pool-beta", project_saved["pool_gates"])

    def test_cross_layer_mapping_delta_isolation_no_project_leak_into_global(self) -> None:
        _seed_cross_layer_model_catalog(self.root_a)
        self._seed_cross_layer_isolation_configs()
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._assert_scope_pressed(page, "project")
        self.assertEqual(
            page.input_value('[data-testid="f2-tier-mult-tier_s2"]'), "0.65")
        page.fill('[data-testid="f2-tier-mult-tier_s2"]', "0.75")
        self._select_scope(page, "global")
        page.fill('[data-testid="f2-tier-mult-tier_s3"]', "0.45")
        self._fill_global_beta_pool_edits(page)
        self._assert_mixed_scope_drafts(page)
        self._apply_config(page, "已保存并生效（项目层 + 全局层）")
        self._assert_cross_layer_apply_requests(mon)
        self._assert_cross_layer_saved_files()
        self._assert_clean(mon)

    def _seed_pool_model_controls_isolation_configs(self) -> None:
        _write_json(self.global_path, {
            "schema": "user-global-config/1",
            "tier_taxonomy_version": 2,
            "pool_model_controls": {},
        })
        from tests._owner_auth_helper import write_active_test_config
        write_active_test_config(self.root_a, {
            "schema": "project-coop-config/1",
            "project_id": _PROJECT_A,
            "tier_taxonomy_version": 2,
            "pool_model_controls": {
                "pool-alpha": {
                    "denied_models": ["alpha-1", "alpha-proj-only"],
                    "allowed_models": [],
                    "default_auto_call": True,
                },
            },
        }, config_path=self.cfg_a, project_id=_PROJECT_A, key_path=self._owner_key_path)

    @staticmethod
    def _pool_control_editor(card, kind: str):
        return card.locator(
            f'[data-testid="f2-pool-{kind}-input"]').locator("xpath=../..")

    def _expand_pool_advanced(self, page, pool_id: str):
        card = self._pool_card(page, pool_id)
        details = card.locator("details")
        if not details.evaluate("el => el.open"):
            details.locator("summary").click()
        card.locator('[data-testid="f2-pool-denied-input"]').wait_for(state="visible")
        return card

    def _add_pool_denied_model(self, card, model: str) -> None:
        editor = self._pool_control_editor(card, "denied")
        editor.locator('[data-testid="f2-pool-denied-input"]').fill(model)
        editor.locator('[data-testid="f2-pool-denied-add"]').click()
        self.assertIn(model, editor.inner_text())

    def _exercise_scenario_a_global_edit_same_pool(self, page, mon: dict) -> None:
        self._open_panel(page, "f2-nav-pools")
        self._select_scope(page, "global")
        card = self._expand_pool_advanced(page, "pool-alpha")
        editor = self._pool_control_editor(card, "denied")
        self.assertNotIn("alpha-proj-only", editor.inner_text())
        self._add_pool_denied_model(card, "alpha-global-only")
        self._apply_config(page, "已保存并生效（全局层）")
        bodies = self._config_request_bodies(mon, "apply")
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0].get("target_scope"), "global")
        control = bodies[0]["patch"]["pool_model_controls"]["pool-alpha"]
        self.assertEqual(control["denied_models"], ["alpha-global-only"])
        self.assertNotIn("alpha-proj-only", control["denied_models"])
        global_saved = _read_json(self.global_path)
        self.assertEqual(
            global_saved["pool_model_controls"]["pool-alpha"]["denied_models"],
            ["alpha-global-only"])
        project_saved = _read_json(self.cfg_a)
        self.assertEqual(
            project_saved["pool_model_controls"]["pool-alpha"]["denied_models"],
            ["alpha-1", "alpha-proj-only"])

    def _exercise_scenario_b_global_project_lock_after_reload(self, page) -> None:
        page.reload(wait_until="domcontentloaded")
        page.click('[data-testid="f0-nav-settings"]')
        page.wait_for_selector('[data-testid="f2-strategy-panel"]')
        self._open_panel(page, "f2-nav-pools")
        self._select_scope(page, "global")
        card = self._expand_pool_advanced(page, "pool-alpha")
        lock = card.locator('[data-testid="f2-pool-control-global-lock"]')
        lock.wait_for(state="visible")
        self.assertIn("global+project", lock.inner_text())
        self.assertTrue(card.locator('[data-testid="f2-pool-auto-call"]').is_disabled())
        self.assertTrue(card.locator('[data-testid="f2-pool-denied-input"]').is_disabled())
        self.assertTrue(card.locator('[data-testid="f2-pool-allowed-input"]').is_disabled())
        self._select_scope(page, "project")
        lock.wait_for(state="detached")
        self.assertFalse(card.locator('[data-testid="f2-pool-auto-call"]').is_disabled())
        self.assertFalse(card.locator('[data-testid="f2-pool-denied-input"]').is_disabled())
        self.assertFalse(card.locator('[data-testid="f2-pool-allowed-input"]').is_disabled())

    def _exercise_scenario_c_unsaved_draft_isolation(self, page, mon: dict) -> None:
        beta = self._expand_pool_advanced(page, "pool-beta")
        self._add_pool_denied_model(beta, "beta-proj-draft")
        self._select_scope(page, "global")
        beta = self._expand_pool_advanced(page, "pool-beta")
        editor = self._pool_control_editor(beta, "denied")
        self.assertNotIn("beta-proj-draft", editor.inner_text())
        self._add_pool_denied_model(beta, "beta-global-draft")
        self._apply_config(page, "已保存并生效（项目层 + 全局层）")
        bodies = self._config_request_bodies(mon, "apply")
        self.assertEqual(len(bodies), 3)
        by_scope = {body.get("target_scope"): body for body in bodies[-2:]}
        self.assertEqual(set(by_scope), {"project", "global"})
        global_control = (
            by_scope["global"]["patch"]["pool_model_controls"]["pool-beta"])
        project_control = (
            by_scope["project"]["patch"]["pool_model_controls"]["pool-beta"])
        self.assertEqual(global_control["denied_models"], ["beta-global-draft"])
        self.assertEqual(project_control["denied_models"], ["beta-proj-draft"])
        self.assertNotIn("beta-proj-draft", global_control["denied_models"])
        self.assertNotIn("beta-global-draft", project_control["denied_models"])
        global_saved = _read_json(self.global_path)
        self.assertEqual(
            global_saved["pool_model_controls"]["pool-beta"]["denied_models"],
            ["beta-global-draft"])
        project_saved = _read_json(self.cfg_a)
        self.assertEqual(
            project_saved["pool_model_controls"]["pool-beta"]["denied_models"],
            ["beta-proj-draft"])

    def _exercise_project_denied_model_stays_folded_in_global_scope(self, page) -> None:
        self._open_panel(page, "f2-nav-pools")
        self._assert_scope_pressed(page, "project")
        card = self._pool_card(page, "pool-alpha")
        model_row = card.locator(
            '[data-testid="f2-model-row"][data-model-key="pool-alpha:alpha-1"]')
        toggle = card.locator('[data-testid="f2-pool-inactive-toggle"]')
        toggle.wait_for(state="visible")
        self.assertEqual(model_row.count(), 0)
        self.assertIn("1", toggle.inner_text())
        self._select_scope(page, "global")
        card = self._pool_card(page, "pool-alpha")
        toggle = card.locator('[data-testid="f2-pool-inactive-toggle"]')
        toggle.wait_for(state="visible")
        self.assertEqual(model_row.count(), 0)
        self._expand_pool_advanced(page, "pool-alpha")
        editor = self._pool_control_editor(card, "denied")
        self.assertNotIn("alpha-1", editor.inner_text())
        toggle.click()
        model_row.wait_for(state="visible")
        self.assertEqual(model_row.count(), 1)
        toggle.click()
        model_row.wait_for(state="detached")
        self.assertEqual(model_row.count(), 0)

    def test_pool_model_controls_same_pool_cross_layer_isolation_and_global_project_lock(
        self,
    ) -> None:
        _seed_cross_layer_model_catalog(self.root_a)
        self._seed_pool_model_controls_isolation_configs()
        _ctx, page = self._new_page()
        mon = self._monitors(page)
        self._open_settings(page)
        self._exercise_project_denied_model_stays_folded_in_global_scope(page)
        self._exercise_scenario_a_global_edit_same_pool(page, mon)
        self._exercise_scenario_b_global_project_lock_after_reload(page)
        self._exercise_scenario_c_unsaved_draft_isolation(page, mon)
        self._assert_clean(mon)


if __name__ == "__main__":
    unittest.main()
