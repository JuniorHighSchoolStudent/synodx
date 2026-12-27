"""Tests for squad preset policy, dual-CAS locking, HTTP routes, and UI drawer."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

from synodx.arch_layer_catalog import audit_architecture_catalog_and_imports
import synodx.dashboard_preset_routes as preset_routes
from synodx.dashboard_preset_ui import get_preset_ui_client_js
from synodx.dashboard_server import make_dashboard_server
from synodx.dashboard_simple_mode import HIDDEN_GOVERNANCE_PANELS
from synodx.dashboard_ui_assets import render_dashboard_html
from synodx.device_pairing_policy import (
    complete_device_pairing,
    create_pairing_challenge,
)
from synodx.layered_config_manager import (
    GLOBAL_ONLY_CONFIG_FIELDS,
    PROJECT_COOP_CONFIG_SCHEMA,
    PROJECT_ONLY_CONFIG_FIELDS,
    GLOBAL_USER_CONFIG_SCHEMA,
    LayeredConfigError,
    _GOVERNANCE_DIGEST_KEYS,
    apply_config_patch,
    load_effective_config,
    preview_config_patch,
)
from synodx.squad_preset_policy import (
    ALLOWED_FEASIBILITY_REASONS,
    TIER_RANK,
    SquadPresetPolicyError,
    analyze_preset_governance_impact,
    compute_preset_field_diffs,
    detect_active_preset,
    list_squad_presets,
    resolve_preset_patch,
    sanitize_feasibility_reason,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FORBIDDEN_BRAND_TOKENS = (
    "openai", "anthropic", "claude", "gemini", "codex", "deepseek",
    "qwen", "glm", "minimax", "kimi", "moonshot", "mistral", "llama",
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _feasible_candidates() -> list[dict]:
    rows: list[dict] = []
    for idx, fam in enumerate(("fam-a", "fam-b"), start=1):
        pool = f"pool-exec-{idx}"
        model = f"model-exec-{idx}"
        rows.append({
            "profile_id": f"{pool}::{model}",
            "runtime_id": pool,
            "model_id": model,
            "exact_model_id": model,
            "permission_set_id": "verified_isolated_worktree_write",
            "origin_family": fam,
            "backend_pool_id": pool,
            "model_source": "official",
            "tier": "tier_e1",
            "evidence_tier": "verified_isolated_write",
            "handshake_passed": True,
            "available": True,
            "quota_exhausted": False,
            "expires_at": 100,
            "credit_multiplier": 0.0,
        })
    for idx, fam in enumerate(("fam-c", "fam-d", "fam-e", "fam-f", "fam-g"), start=1):
        pool = f"pool-audit-{idx}"
        model = f"model-audit-{idx}"
        rows.append({
            "profile_id": f"{pool}::{model}",
            "runtime_id": pool,
            "model_id": model,
            "exact_model_id": model,
            "permission_set_id": "readonly_zero_shell_zero_write",
            "origin_family": fam,
            "backend_pool_id": pool,
            "model_source": "official",
            "tier": "tier_s1",
            "evidence_tier": "verified_readonly_invocation",
            "handshake_passed": True,
            "available": True,
            "quota_exhausted": False,
            "expires_at": 100,
            "credit_multiplier": 0.5,
        })
    return rows


def _http_json(port: int, method: str, path: str, *,
               body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        return err.code, json.loads(raw) if raw else {}


class TestSquadPresetPolicyAndDualCAS(unittest.TestCase):
    """Unit tests for Layer 2 pure preset policy and dual-CAS locking."""

    def test_ast_purity_zero_brand_and_catalog_aligned(self) -> None:
        policy_path = _REPO_ROOT / "synodx" / "squad_preset_policy.py"
        source = policy_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(policy_path))
        stdlib = getattr(sys, "stdlib_module_names", frozenset())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    self.assertIn(root_mod, stdlib, f"Non-stdlib import: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "Relative import forbidden in Layer 2 pure policy")
                root_mod = (node.module or "").split(".")[0]
                self.assertIn(root_mod, stdlib, f"Non-stdlib import: {node.module}")
        lowered = source.lower()
        for token in _FORBIDDEN_BRAND_TOKENS:
            self.assertNotIn(token, lowered, f"Forbidden brand token found: {token}")
        audit = audit_architecture_catalog_and_imports(_REPO_ROOT)
        self.assertTrue(audit["aligned"], audit)
        self.assertEqual(audit["unmapped_modules"], [])
        self.assertEqual(audit["dependency_violations"], [])

    def test_presets_project_only_and_disabled_pool_not_reopened(self) -> None:
        for preset in list_squad_presets():
            keys = set(preset["patch"].keys())
            self.assertTrue(keys <= PROJECT_ONLY_CONFIG_FIELDS)
            self.assertFalse(keys & GLOBAL_ONLY_CONFIG_FIELDS)
            self.assertNotIn("pool_gates", keys)
            self.assertNotIn("pool_usage_weights", keys)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            g_path = Path(tmp) / "global.json"
            p_path = root / "coordination" / "project-config.json"
            _write_json(g_path, {
                "schema": GLOBAL_USER_CONFIG_SCHEMA,
                "pool_gates": {"pool-disabled": {"enabled": False, "reason": "maintenance"}},
            })
            view = load_effective_config(root, global_config_path=g_path, project_config_path=p_path)
            patch = resolve_preset_patch("strict_governance")
            applied = apply_config_patch(
                root, patch, target_scope="project",
                expected_sha256=view["project_sha256"],
                expected_effective_digest=view["effective_digest"],
                global_config_path=g_path, project_config_path=p_path,
            )
            eff = applied["effective_config"]["effective"]
            self.assertFalse(eff["pool_gates"]["pool-disabled"]["enabled"])
            self.assertEqual(detect_active_preset(eff), "strict_governance")

    def test_observe_audit_preserves_review_and_does_not_false_block(self) -> None:
        eff = {
            "mode": "active",
            "cost_balance_mode": "weighted_then_cost",
            "quorum_min_reviewers": 3,
            "quorum_min_supervisors": 2,
            "require_plan_review": True,
            "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1", "EXTRA": "custom_unknown"},
            "session_rotation_policy": {"enabled": True, "max_turns": 20},
        }
        patch = resolve_preset_patch("observe_audit")
        impact = analyze_preset_governance_impact(
            eff, patch, governance_digest_keys=_GOVERNANCE_DIGEST_KEYS,
        )
        self.assertIn("mode", impact["governance_downgrade_fields"])
        self.assertIn("session_rotation_policy", impact["governance_downgrade_fields"])
        self.assertNotIn("require_plan_review", impact["governance_downgrade_fields"])
        self.assertTrue(impact["requires_governance_confirmation"])
        self.assertTrue(impact["requires_owner_elevation"])
        srp_diff = next(d for d in impact["field_diffs"] if d["field"] == "session_rotation_policy")
        self.assertEqual(srp_diff["after"], {"enabled": False, "max_turns": 20})

    def test_audit_role_min_tiers_key_merge_and_downgrade_blocking(self) -> None:
        eff = {
            "mode": "observe",
            "audit_role_min_tiers": {"REVIEW": "tier_s", "SUP": "tier_s1", "SECURITY": "tier_s"},
        }
        patch = resolve_preset_patch("balanced_delivery")
        diffs = compute_preset_field_diffs(eff, patch)
        tier_diff = next(d for d in diffs if d["field"] == "audit_role_min_tiers")
        self.assertEqual(
            tier_diff["after"],
            {"REVIEW": "tier_s1", "SUP": "tier_s1", "SECURITY": "tier_s"},
        )
        for bad_patch in (
            {"audit_role_min_tiers": {"REVIEW": "tier_s2"}},
            {"audit_role_min_tiers": {"SUP": None}},
            {"audit_role_min_tiers": {"SUP": "tier_unknown"}},
            {"audit_role_min_tiers": None},
        ):
            with self.assertRaises(SquadPresetPolicyError) as ctx:
                analyze_preset_governance_impact(
                    eff, bad_patch, governance_digest_keys=_GOVERNANCE_DIGEST_KEYS,
                )
            self.assertEqual(ctx.exception.code, "preset_tier_downgrade_forbidden")
        self.assertEqual(dict(TIER_RANK), {"tier_s1": 3, "tier_s": 2, "tier_s2": 1})

    def test_sanitize_feasibility_reason_allowlist(self) -> None:
        self.assertEqual(sanitize_feasibility_reason("  INSUFFICIENT_REVIEWERS "), "insufficient_reviewers")
        self.assertIn("ok", ALLOWED_FEASIBILITY_REASONS)
        for leaked in (
            "gemini-2.5-pro", "pool-glm-4", "gpt-5.2", "/etc/passwd",
            "C:\\Users\\secret\\config.json", "", None, 123, "unknown_custom_reason",
        ):
            self.assertEqual(
                sanitize_feasibility_reason(leaked),
                "quorum_feasibility_unavailable",
            )

    def test_dual_cas_drift_blocks_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            g_path = Path(tmp) / "global.json"
            p_path = root / "coordination" / "project-config.json"
            _write_json(g_path, {"schema": GLOBAL_USER_CONFIG_SCHEMA, "dashboard_port": 8765})
            _write_json(p_path, {"schema": PROJECT_COOP_CONFIG_SCHEMA, "mode": "observe"})
            preview = preview_config_patch(
                root, resolve_preset_patch("balanced_delivery"),
                target_scope="project", global_config_path=g_path, project_config_path=p_path,
            )
            before_bytes = p_path.read_bytes()
            apply_config_patch(
                root, {"dashboard_port": 8777}, target_scope="global",
                expected_sha256=load_effective_config(
                    root, global_config_path=g_path, project_config_path=p_path
                )["global_sha256"],
                global_config_path=g_path, project_config_path=p_path,
            )
            with self.assertRaises(LayeredConfigError) as ctx:
                apply_config_patch(
                    root, resolve_preset_patch("balanced_delivery"),
                    target_scope="project",
                    expected_sha256=preview["base_sha256"],
                    expected_effective_digest=preview["base_effective_digest"],
                    global_config_path=g_path, project_config_path=p_path,
                )
            self.assertEqual(ctx.exception.code, "effective_config_drifted")
            self.assertEqual(p_path.read_bytes(), before_bytes)

    def test_concurrent_dual_lock_global_and_project_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            g_path = Path(tmp) / "global.json"
            p_path = root / "coordination" / "project-config.json"
            _write_json(g_path, {"schema": GLOBAL_USER_CONFIG_SCHEMA, "dashboard_port": 8765})
            _write_json(p_path, {"schema": PROJECT_COOP_CONFIG_SCHEMA, "mode": "observe"})
            outcomes: list[str] = []
            for idx in range(6):
                view = load_effective_config(
                    root, global_config_path=g_path, project_config_path=p_path,
                )
                barrier = threading.Barrier(2)
                errors: dict[str, Exception] = {}
                results: dict[str, dict] = {}
                target_preset = "balanced_delivery" if idx % 2 == 0 else "observe_audit"

                def _run_global(port_val: int, exp_sha: str | None) -> None:
                    try:
                        barrier.wait(timeout=5.0)
                        results["global"] = apply_config_patch(
                            root, {"dashboard_port": port_val}, target_scope="global",
                            expected_sha256=exp_sha,
                            global_config_path=g_path, project_config_path=p_path,
                        )
                    except Exception as exc:  # pragma: no cover - asserted below
                        errors["global"] = exc

                def _run_project(preset_name: str, exp_sha: str | None, exp_dig: str) -> None:
                    try:
                        barrier.wait(timeout=5.0)
                        results["project"] = apply_config_patch(
                            root, resolve_preset_patch(preset_name), target_scope="project",
                            expected_sha256=exp_sha,
                            expected_effective_digest=exp_dig,
                            global_config_path=g_path, project_config_path=p_path,
                        )
                    except Exception as exc:
                        errors["project"] = exc

                t_global = threading.Thread(
                    target=_run_global, args=(8766 + idx, view["global_sha256"]),
                )
                t_project = threading.Thread(
                    target=_run_project,
                    args=(target_preset, view["project_sha256"], view["effective_digest"]),
                )
                t_global.start()
                t_project.start()
                t_global.join(timeout=10.0)
                t_project.join(timeout=10.0)
                self.assertFalse(t_global.is_alive(), "Deadlock detected in global writer thread")
                self.assertFalse(t_project.is_alive(), "Deadlock detected in project writer thread")
                self.assertNotIn("global", errors)
                self.assertIn("global", results)
                if "project" in errors:
                    err = errors["project"]
                    self.assertIsInstance(err, LayeredConfigError)
                    self.assertEqual(err.code, "effective_config_drifted")
                    outcomes.append("drifted")
                else:
                    self.assertIn("project", results)
                    outcomes.append("applied")
            final_view = load_effective_config(
                root, global_config_path=g_path, project_config_path=p_path,
            )
            self.assertEqual(final_view["effective"]["dashboard_port"], 8771)
            self.assertEqual(len(outcomes), 6)


class TestSquadPresetRoutesAndUI(unittest.TestCase):
    """End-to-end HTTP route, RBAC, SSE redaction, and Simple Mode UI tests."""

    def _start_server(self, tmp: str, *, project_cfg: dict | None = None,
                      candidates: list | None = None,
                      enable_pairing: bool = False):
        root = Path(tmp) / "proj"
        root.mkdir(exist_ok=True)
        g_path = Path(tmp) / "global.json"
        p_path = root / "coordination" / "project-config.json"
        _write_json(g_path, {"schema": GLOBAL_USER_CONFIG_SCHEMA})
        if project_cfg is not None:
            _write_json(p_path, {"schema": PROJECT_COOP_CONFIG_SCHEMA, **project_cfg})
        cand_path = None
        if candidates is not None:
            cand_path = Path(tmp) / "candidates.json"
            _write_json(cand_path, candidates)
        ledger = Path(tmp) / "devices.json"
        server, token = make_dashboard_server(
            root, 0, global_config_path=g_path, project_config_path=p_path,
            candidates_path=cand_path, enable_device_pairing=enable_pairing,
            device_ledger_path=ledger,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, token, root, g_path, p_path, ledger

    def _pair_role(self, ledger: Path, role: str) -> str:
        ch = create_pairing_challenge(
            ledger, role=role, endpoint_url="http://127.0.0.1:8765", ttl_sec=60,
        )
        done = complete_device_pairing(
            ledger, challenge_id=ch["challenge_id"],
            one_time_code=ch["one_time_code"], device_label=f"dev-{role}",
        )
        return done["device_token"]

    def test_fresh_project_none_sha_and_invalid_cas_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, token, _root, _g, _p, _ledger = self._start_server(
                tmp, project_cfg=None, candidates=_feasible_candidates(),
            )
            try:
                port = server.server_port
                hdr = {"X-Synodx-Session-Token": token}
                st, prev = _http_json(
                    port, "POST", "/api/v1/presets/preview",
                    body={"preset_id": "balanced_delivery"}, headers=hdr,
                )
                self.assertEqual(st, 200)
                self.assertIsNone(prev["expected_sha256"])
                self.assertEqual(prev["quorum_feasibility"]["status"], "feasible")
                st_bad, err_bad = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "balanced_delivery",
                        "expected_sha256": "   ",
                        "expected_effective_digest": prev["expected_effective_digest"],
                        "confirm_governance_change": True,
                    },
                    headers=hdr,
                )
                self.assertEqual(st_bad, 400)
                self.assertEqual(err_bad["error"], "expected_sha256_required")
                st_ok, applied = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "balanced_delivery",
                        "expected_sha256": None,
                        "expected_effective_digest": prev["expected_effective_digest"],
                        "confirm_governance_change": True,
                    },
                    headers=hdr,
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(applied["active_preset"], "balanced_delivery")
            finally:
                server.shutdown()
                server.server_close()

    def test_confirmation_symmetry_and_custom_downgrade_rbac(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, token, _root, _g, _p, ledger = self._start_server(
                tmp,
                project_cfg={
                    "mode": "active",
                    "quorum_min_reviewers": 3,
                    "quorum_min_supervisors": 2,
                    "require_plan_review": True,
                    "session_rotation_policy": {"enabled": True},
                },
                candidates=_feasible_candidates(),
                enable_pairing=True,
            )
            try:
                port = server.server_port
                owner_hdr = {"X-Synodx-Session-Token": token}
                op_hdr = {"Authorization": f"Bearer {self._pair_role(ledger, 'operator')}"}
                st, prev = _http_json(
                    port, "POST", "/api/v1/presets/preview",
                    body={"preset_id": "observe_audit"}, headers=owner_hdr,
                )
                self.assertEqual(st, 200)
                self.assertTrue(prev["requires_governance_confirmation"])
                st_op, err_op = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "observe_audit",
                        "expected_sha256": prev["expected_sha256"],
                        "expected_effective_digest": prev["expected_effective_digest"],
                        "confirm_governance_change": True,
                    },
                    headers=op_hdr,
                )
                self.assertEqual(st_op, 403)
                self.assertEqual(err_op["error"], "owner_required")
                st_409, err_409 = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "observe_audit",
                        "expected_sha256": prev["expected_sha256"],
                        "expected_effective_digest": prev["expected_effective_digest"],
                    },
                    headers=owner_hdr,
                )
                self.assertEqual(st_409, 409)
                self.assertEqual(err_409["error"], "governance_change_confirmation_required")
                st_ok, _ = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "observe_audit",
                        "expected_sha256": prev["expected_sha256"],
                        "expected_effective_digest": prev["expected_effective_digest"],
                        "confirm_governance_change": True,
                    },
                    headers=owner_hdr,
                )
                self.assertEqual(st_ok, 200)
                _, prev_up = _http_json(
                    port, "POST", "/api/v1/presets/preview",
                    body={"preset_id": "balanced_delivery"}, headers=owner_hdr,
                )
                st_up_409, err_up = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "balanced_delivery",
                        "expected_sha256": prev_up["expected_sha256"],
                        "expected_effective_digest": prev_up["expected_effective_digest"],
                    },
                    headers=owner_hdr,
                )
                self.assertEqual(st_up_409, 409)
                self.assertEqual(err_up["error"], "governance_change_confirmation_required")
            finally:
                server.shutdown()
                server.server_close()

    def test_infeasible_unknown_quorum_sse_redaction_and_selector_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, token, _root, _g, _p, _ledger = self._start_server(
                tmp, project_cfg={"mode": "observe"}, candidates=[],
            )
            try:
                port = server.server_port
                hdr = {"X-Synodx-Session-Token": token}
                st_cf, err_cf = _http_json(
                    port, "POST", "/api/v1/presets/preview?project=proj-a",
                    body={"preset_id": "observe_audit", "project_id": "proj-b"}, headers=hdr,
                )
                self.assertEqual(st_cf, 400)
                self.assertEqual(err_cf["error"], "project_selector_conflict")
                st, prev = _http_json(
                    port, "POST", "/api/v1/presets/preview",
                    body={"preset_id": "balanced_delivery"}, headers=hdr,
                )
                self.assertEqual(st, 200)
                self.assertEqual(prev["quorum_feasibility"]["status"], "infeasible")
                self.assertFalse(prev["quorum_feasibility"]["feasible"])
                st_409, err_409 = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "balanced_delivery",
                        "expected_sha256": prev["expected_sha256"],
                        "expected_effective_digest": prev["expected_effective_digest"],
                        "confirm_governance_change": True,
                    },
                    headers=hdr,
                )
                self.assertEqual(st_409, 409)
                self.assertEqual(err_409["error"], "infeasible_quorum_confirmation_required")
                st_ok, res = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={
                        "preset_id": "balanced_delivery",
                        "expected_sha256": prev["expected_sha256"],
                        "expected_effective_digest": prev["expected_effective_digest"],
                        "confirm_governance_change": True,
                        "acknowledge_infeasible_quorum": True,
                    },
                    headers=hdr,
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(res["infeasible_quorum_acknowledged"])
                buf = server.coop_state["cursor_buffer"]
                events = buf.resume_from_cursor(f"{buf.epoch_id}:0")["events"]
                preset_events = [e for e in events if e.get("event_type") == "preset_applied"]
                self.assertTrue(preset_events)
                payload = preset_events[-1]["payload"]
                self.assertIn(payload["feasibility_reason"], ALLOWED_FEASIBILITY_REASONS)
                self.assertNotIn("pool", json.dumps(payload).lower())
            finally:
                server.shutdown()
                server.server_close()

    def test_unknown_quorum_and_viewer_rbac_and_simple_mode_panels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, token, _root, _g, _p, ledger = self._start_server(
                tmp, project_cfg={"mode": "observe"}, candidates=None, enable_pairing=True,
            )
            try:
                port = server.server_port
                owner_hdr = {"X-Synodx-Session-Token": token}
                viewer_hdr = {"Authorization": f"Bearer {self._pair_role(ledger, 'viewer')}"}
                st_get, data = _http_json(port, "GET", "/api/v1/presets", headers=viewer_hdr)
                self.assertEqual(st_get, 200)
                self.assertTrue(data["read_only"])
                self.assertTrue(data["redacted"])
                self.assertNotIn("project_root", json.dumps(data))
                st_v1, _ = _http_json(
                    port, "POST", "/api/v1/presets/preview",
                    body={"preset_id": "observe_audit"}, headers=viewer_hdr,
                )
                st_v2, _ = _http_json(
                    port, "POST", "/api/v1/presets/apply",
                    body={"preset_id": "observe_audit", "expected_sha256": None, "expected_effective_digest": "x"},
                    headers=viewer_hdr,
                )
                self.assertEqual(st_v1, 403)
                self.assertEqual(st_v2, 403)
                st_p, prev = _http_json(
                    port, "POST", "/api/v1/presets/preview",
                    body={"preset_id": "observe_audit"}, headers=owner_hdr,
                )
                self.assertEqual(st_p, 200)
                self.assertEqual(prev["quorum_feasibility"]["status"], "unknown")
                self.assertFalse(prev["quorum_feasibility"]["feasible"])
                st_unk, err_unk = _http_json(
                    port, "POST", "/api/v1/presets/preview",
                    body={"preset_id": "nonexistent"}, headers=owner_hdr,
                )
                self.assertEqual(st_unk, 400)
                self.assertEqual(err_unk, {"error": "unknown_squad_preset"})
            finally:
                server.shutdown()
                server.server_close()
        html = render_dashboard_html("tok-1", "demo-proj")
        for panel_id in HIDDEN_GOVERNANCE_PANELS:
            self.assertIn(f'data-panel-id="{panel_id}"', html)
        self.assertIn('id="simple-safety-alerts"', html)
        self.assertIn('id="workbench-decision-bar"', html)
        self.assertIn('id="preset-drawer-trigger"', html)
        self.assertIn('id="preset-drawer-dialog"', html)
        self.assertIn('"/api/v1/presets"', html)

    def test_m1_ui_preview_sequence_and_project_race_guards(self) -> None:
        js = get_preset_ui_client_js()
        self.assertIn("var previewSeq = 0;", js)
        self.assertIn("var seq = ++previewSeq;", js)
        self.assertIn("var reqProject = currentProjectId();", js)
        self.assertIn(
            "seq !== previewSeq || state.selectedPreset !== presetId || currentProjectId() !== reqProject",
            js,
        )
        self.assertIn("state.preview && state.preview.preset_id === state.selectedPreset", js)
        self.assertGreaterEqual(js.count("++previewSeq;"), 4)

    def test_m2_preview_split_read_drift_returns_409_and_retries_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, token, _root, _g, _p, _ledger = self._start_server(
                tmp, project_cfg={"mode": "observe"}, candidates=_feasible_candidates(),
            )
            try:
                port = server.server_port
                hdr = {"X-Synodx-Session-Token": token}
                real_preview = preset_routes.preview_dashboard_config
                calls = {"n": 0}

                def _always_drifted(*args, **kwargs):
                    calls["n"] += 1
                    res = dict(real_preview(*args, **kwargs))
                    res["base_effective_digest"] = "drifted-digest-always"
                    return res

                with mock.patch.object(preset_routes, "preview_dashboard_config", side_effect=_always_drifted):
                    st_409, err_409 = _http_json(
                        port, "POST", "/api/v1/presets/preview",
                        body={"preset_id": "balanced_delivery"}, headers=hdr,
                    )
                self.assertEqual(st_409, 409)
                self.assertEqual(err_409, {"error": "effective_config_drifted"})
                self.assertEqual(calls["n"], 3)

                retry_calls = {"n": 0}

                def _drift_once(*args, **kwargs):
                    retry_calls["n"] += 1
                    res = dict(real_preview(*args, **kwargs))
                    if retry_calls["n"] == 1:
                        res["base_effective_digest"] = "drifted-digest-once"
                    return res

                with mock.patch.object(preset_routes, "preview_dashboard_config", side_effect=_drift_once):
                    st_ok, ok_data = _http_json(
                        port, "POST", "/api/v1/presets/preview",
                        body={"preset_id": "balanced_delivery"}, headers=hdr,
                    )
                self.assertEqual(st_ok, 200)
                self.assertEqual(retry_calls["n"], 2)
                self.assertNotEqual(ok_data["expected_effective_digest"], "drifted-digest-once")
            finally:
                server.shutdown()
                server.server_close()

    def test_http_409_preset_tier_downgrade_forbidden_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, token, root, g_path, p_path, _ledger = self._start_server(
                tmp,
                project_cfg={
                    "mode": "observe",
                    "audit_role_min_tiers": {"REVIEW": "tier_s1", "SUP": "tier_s1"},
                },
                candidates=_feasible_candidates(),
            )
            try:
                port = server.server_port
                hdr = {"X-Synodx-Session-Token": token}
                view = load_effective_config(
                    root, global_config_path=g_path, project_config_path=p_path,
                )
                with mock.patch(
                    "synodx.dashboard_preset_routes.resolve_preset_patch",
                    return_value={
                        "mode": "active",
                        "audit_role_min_tiers": {"REVIEW": "tier_s"},
                    },
                ):
                    st_prev, err_prev = _http_json(
                        port, "POST", "/api/v1/presets/preview",
                        body={"preset_id": "balanced_delivery"}, headers=hdr,
                    )
                    self.assertEqual(st_prev, 409)
                    self.assertEqual(err_prev, {"error": "preset_tier_downgrade_forbidden"})
                    st_apply, err_apply = _http_json(
                        port, "POST", "/api/v1/presets/apply",
                        body={
                            "preset_id": "balanced_delivery",
                            "expected_sha256": view["project_sha256"],
                            "expected_effective_digest": view["effective_digest"],
                            "confirm_governance_change": True,
                        },
                        headers=hdr,
                    )
                    self.assertEqual(st_apply, 409)
                    self.assertEqual(err_apply, {"error": "preset_tier_downgrade_forbidden"})
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
