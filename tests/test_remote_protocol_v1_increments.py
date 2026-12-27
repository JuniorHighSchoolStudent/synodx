"""Contract tests for Remote Control Protocol v1 minimal increments."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from synodx.interfaces.api.api_mobile_feed_routes import MOBILE_FEED_SCHEMA
from synodx.interfaces.dashboard.dashboard_server import make_dashboard_server
from synodx.policy.lifecycle.device_pairing_policy import complete_device_pairing, create_pairing_challenge
from synodx.storage.ledgers.event_stream_cursor import EventCursorBuffer, NOTIFY_SUMMARY_EVENT_TYPES, sanitize_notify_summary
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn
from synodx.orchestration.scheduler.owner_intent_gateway import submit_owner_help_request
from synodx.interfaces.remote.public_tunnel_manager import PublicTunnelManager, TUNNEL_PROVIDERS, detect_tunnel_providers


def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class MobileFeedRouteTests(unittest.TestCase):
    def _start_server(
        self, root: Path, *, pairing: bool = False, allowed_projects=None,
    ):
        ledger = root / ".synodx" / "paired-devices.json"
        server, token = make_dashboard_server(
            root, port=0, enable_device_pairing=pairing,
            device_ledger_path=ledger, registry_path=root / ".synodx" / "registry.json",
        )
        if allowed_projects is not None:
            server.coop_state["allowed_project_ids"] = list(allowed_projects)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, token, ledger

    def test_mobile_feed_aggregates_inbox_and_turns_for_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "demo-proj"
            root.mkdir()
            submit_owner_help_request(
                root, work_ref="WP-1", role_id="EXEC-E2",
                title="需要确认发布", question="是否允许合入？",
            )
            create_task_turn(
                root, prompt="修复登录校验", mode="work",
                initial_status="awaiting_approval",
            )
            create_task_turn(root, prompt="检查日志", mode="ask", initial_status="queued")
            server, _thread, token, _ledger = self._start_server(root)
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                status, body = _http_get(
                    f"{base}/api/v1/mobile/feed?project={root.name}",
                    headers={"X-Synodx-Session-Token": token},
                )
            finally:
                server.shutdown()
                server.server_close()

            self.assertEqual(status, 200, body)
            self.assertEqual(body["schema"], MOBILE_FEED_SCHEMA)
            self.assertEqual(body["project_id"], root.name)
            self.assertTrue(body["host_id"])
            self.assertIn(":", body["latest_cursor"])
            kinds = {item["kind"] for item in body["pending_approvals"]}
            self.assertEqual(kinds, {"help_request", "turn_approval"})
            self.assertEqual(len(body["active_tasks"]), 2)
            self.assertNotIn("redacted", body)

    def test_mobile_feed_enforces_auth_viewer_redaction_and_allowed_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "secret-proj"
            root.mkdir()
            submit_owner_help_request(
                root, work_ref="WP-2", role_id="EXEC-E1",
                title="机密标题", question="包含敏感问题内容",
            )
            create_task_turn(
                root, prompt="机密提示词", mode="work",
                initial_status="awaiting_approval",
            )
            server, _thread, _token, ledger = self._start_server(
                root, pairing=True, allowed_projects=[root.name],
            )
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                unauth_status, _ = _http_get(f"{base}/api/v1/mobile/feed")
                self.assertEqual(unauth_status, 403)

                chg = create_pairing_challenge(ledger, role="viewer", endpoint_url=base)
                paired = complete_device_pairing(
                    ledger, challenge_id=chg["challenge_id"],
                    one_time_code=chg["one_time_code"], device_label="phone-viewer",
                )
                auth_headers = {"Authorization": f"Bearer {paired['device_token']}"}
                status, body = _http_get(f"{base}/api/v1/mobile/feed", headers=auth_headers)
                self.assertEqual(status, 200, body)
                self.assertTrue(body["viewer"])
                self.assertTrue(body["redacted"])
                dumped = json.dumps(body, ensure_ascii=False)
                self.assertNotIn("机密标题", dumped)
                self.assertNotIn("包含敏感问题内容", dumped)
                self.assertNotIn("机密提示词", dumped)
                for item in body["pending_approvals"]:
                    self.assertNotIn("approval_digest", item)

                denied_status, denied_body = _http_get(
                    f"{base}/api/v1/mobile/feed?project=other-project",
                    headers=auth_headers,
                )
                self.assertEqual(denied_status, 403)
                self.assertEqual(denied_body["error"]["code"], "project_access_denied")
            finally:
                server.shutdown()
                server.server_close()


class NotifySummaryCursorTests(unittest.TestCase):
    def test_four_critical_events_attach_whitelisted_sanitized_notify_summary(self):
        buf = EventCursorBuffer(epoch_id="ep-notify")
        required_keys = {
            "severity", "project_id", "title", "summary",
            "action_kind", "target_id", "deep_link_fragment",
        }
        for event_type in sorted(NOTIFY_SUMMARY_EVENT_TYPES):
            env = buf.append_event(
                event_type,
                {
                    "project_id": "synodx",
                    "target_id": "id-42",
                    "title": f"Alert ```py\nprint(1)\n``` Bearer tok_secret12345",
                    "summary": r"diff --git a/x.py b/x.py\nC:\Users\dev\secret.env sk-abcdefghijkl",
                    "extra_forbidden": "must-not-leak",
                },
            )
            self.assertIn("notify_summary", env)
            summary = env["notify_summary"]
            self.assertEqual(set(summary.keys()), required_keys)
            rendered = json.dumps(summary, ensure_ascii=False)
            for leaked in ("print(1)", "tok_secret12345", "diff --git", "secret.env", "sk-abcdefghijkl", "must-not-leak"):
                self.assertNotIn(leaked, rendered)
            self.assertTrue(summary["deep_link_fragment"].startswith("#/"))

        non_critical = buf.append_event("config_updated", {"applied": True})
        self.assertNotIn("notify_summary", non_critical)

    def test_sanitize_notify_summary_defaults_and_fragment_guard(self):
        cleaned = sanitize_notify_summary("turn_awaiting_approval", {
            "turn_id": "turn-9",
            "deep_link_fragment": "javascript:alert(1)",
            "notify_summary": {"severity": "invalid", "action_kind": "invalid"},
        })
        self.assertEqual(cleaned["severity"], "action_required")
        self.assertEqual(cleaned["action_kind"], "turn_approval")
        self.assertEqual(cleaned["deep_link_fragment"], "#/approvals/turn-9")


class TailscaleServeTunnelTests(unittest.TestCase):
    def test_tailscale_serve_distinct_from_funnel_and_builds_serve_cmd(self):
        self.assertIn("tailscale_serve", TUNNEL_PROVIDERS)
        self.assertIn("tailscale_funnel", TUNNEL_PROVIDERS)
        providers = {p["id"]: p for p in detect_tunnel_providers(which_fn=lambda n: f"/usr/bin/{n}")}
        self.assertEqual(providers["tailscale_serve"]["exposure"], "private_tailnet")
        self.assertTrue(providers["tailscale_serve"]["phone_app_required"])
        self.assertEqual(providers["tailscale_funnel"]["exposure"], "public_internet")
        self.assertFalse(providers["tailscale_funnel"]["phone_app_required"])

        seen = []

        class _Proc:
            pid = 456
            running = True

            def poll(self):
                return None if self.running else 0

            def terminate(self):
                self.running = False

            def wait(self, timeout=None):
                return 0

        def _spawn(provider, argv, port):
            proc = _Proc()
            seen.append((provider, argv, port))
            return proc, "https://dev-box.tailnet.ts.net"

        mgr = PublicTunnelManager(spawner=_spawn, which_fn=lambda n: n)
        status = mgr.start("tailscale_serve", local_port=8765)
        self.assertTrue(status["active"])
        self.assertEqual(status["provider"], "tailscale_serve")
        self.assertEqual(seen[-1][1], ["tailscale", "serve", "8765"])
        mgr.stop()


if __name__ == "__main__":
    unittest.main()
