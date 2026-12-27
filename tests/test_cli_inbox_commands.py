"""Exercise the `inbox` CLI subcommand end to end."""

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.interfaces.cli.cli_commands import execute_product_subcommand, register_product_subcommands
from synodx.orchestration.mobile.mobile_task_turn_store import create_task_turn, list_task_turns, update_task_turn


class InboxCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.proj_a = self.root / "alpha"
        self.proj_b = self.root / "beta"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.state = self.root / "state"
        self.ledger = self.root / "fanout-ledger.json"
        parser = argparse.ArgumentParser()
        register_product_subcommands(parser.add_subparsers(dest="command", required=True))
        self.parser = parser

    def run_cli(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = execute_product_subcommand(self.parser.parse_args(argv))
        text = output.getvalue().strip()
        return code, (json.loads(text) if text else None)

    def spec_payload(self, fanout_id="fanout-001", revision="rev-1"):
        return {
            "fanout_id": fanout_id,
            "revision": revision,
            "summary_owner": "coordinator",
            "items": [
                {
                    "item_id": "alpha-ask",
                    "project_root": str(self.proj_a),
                    "prompt": "summarize alpha status",
                    "mode": "ask",
                    "assistant_role": {
                        "role_id": "assistant-alpha",
                        "summary": "reports alpha state",
                        "allowed_modes": ["ask"],
                    },
                },
                {
                    "item_id": "beta-ask",
                    "project_root": str(self.proj_b),
                    "prompt": "summarize beta status",
                    "mode": "ask",
                    "assistant_role": {
                        "role_id": "assistant-beta",
                        "summary": "reports beta state",
                        "allowed_modes": ["ask"],
                    },
                },
            ],
        }

    def write_spec(self, name="spec.json", **payload):
        path = self.root / name
        path.write_text(json.dumps(self.spec_payload(**payload)), encoding="utf-8")
        return path

    def propose(self, output_name="proposal.json", **payload):
        spec = self.write_spec(**payload)
        output = self.root / output_name
        code, body = self.run_cli(
            "inbox", "fanout-propose", "--spec", str(spec), "--output", str(output))
        self.assertEqual((code, body), (0, None))
        return output

    def submit(self, proposal, *extra):
        return self.run_cli(
            "inbox", "fanout-submit", "--proposal", str(proposal),
            "--ledger", str(self.ledger), *extra)

    def test_show_orders_needs_me_then_running_then_queued(self):
        failed = create_task_turn(self.proj_b, prompt="beta failed")
        update_task_turn(self.proj_b, failed["turn_id"], {"status": "failed"})
        running = create_task_turn(self.proj_a, prompt="alpha running")
        update_task_turn(self.proj_a, running["turn_id"], {"status": "running"})
        create_task_turn(self.proj_a, prompt="alpha queued")
        output = self.root / "inbox.json"
        code, printed = self.run_cli(
            "inbox", "show", "--project", str(self.proj_a), "--project", str(self.proj_b),
            "--limit-per-project", "10", "--output", str(output))
        self.assertEqual((code, printed), (0, None))
        body = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(body["schema"], "needs-me-inbox/1")
        self.assertEqual([item["bucket"] for item in body["items"]],
                         ["needs_me", "running", "queued"])
        self.assertEqual(body["counts"]["total"], 3)
        self.assertEqual({item["project_root"] for item in body["items"]},
                         {str(self.proj_a.resolve()), str(self.proj_b.resolve())})

    def test_show_uses_explicit_state_dir(self):
        create_task_turn(self.proj_a, prompt="alpha queued", state_dir=self.state)
        code, body = self.run_cli(
            "inbox", "show", "--project", str(self.proj_a), "--state-dir", str(self.state))
        self.assertEqual(code, 0)
        self.assertEqual([item["bucket"] for item in body["items"]], ["queued"])

    def test_fanout_propose_emits_validated_proposal(self):
        proposal = json.loads(self.propose().read_text(encoding="utf-8"))
        self.assertEqual(proposal["schema"], "coordinator-fanout-proposal/1")
        self.assertEqual(proposal["fanout_id"], "fanout-001")
        self.assertEqual([item["item_id"] for item in proposal["items"]],
                         ["alpha-ask", "beta-ask"])
        self.assertEqual({item["canonical_root"] for item in proposal["items"]},
                         {self.proj_a.resolve().as_posix(),
                          self.proj_b.resolve().as_posix()})

    def test_fanout_propose_rejects_missing_project_as_json_error(self):
        payload = self.spec_payload()
        payload["items"][0]["project_root"] = str(self.root / "missing")
        spec = self.root / "bad-spec.json"
        spec.write_text(json.dumps(payload), encoding="utf-8")
        code, body = self.run_cli("inbox", "fanout-propose", "--spec", str(spec))
        self.assertEqual(code, 2)
        self.assertEqual(body["schema"], "inbox-cli-error/1")
        self.assertEqual(body["code"], "project_root_missing")

    def test_fanout_submit_queues_turns_and_replays_idempotently(self):
        proposal = self.propose()
        code, first = self.submit(proposal)
        self.assertEqual(code, 0)
        self.assertFalse(first["idempotent_replay"])
        self.assertEqual(first["summary"]["status"], "queued")
        self.assertEqual(len(first["turn_mappings"]), 2)
        for root in (self.proj_a, self.proj_b):
            turns = list_task_turns(root)
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0]["fanout_id"], "fanout-001")
            self.assertEqual(turns[0]["revision"], "rev-1")
            self.assertEqual(turns[0]["status"], "queued")
        code, replay = self.submit(proposal)
        self.assertEqual(code, 0)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual([row["turn_id"] for row in replay["turn_mappings"]],
                         [row["turn_id"] for row in first["turn_mappings"]])
        for root in (self.proj_a, self.proj_b):
            self.assertEqual(len(list_task_turns(root)), 1)

    def test_fanout_submit_corrupt_ledger_fails_closed_with_exit_2(self):
        proposal = self.propose()
        self.ledger.write_bytes(b"{broken")
        code, body = self.submit(proposal)
        self.assertEqual(code, 2)
        self.assertEqual(body["schema"], "inbox-cli-error/1")
        self.assertEqual(body["code"], "fanout_ledger_corrupt")
        self.assertEqual(self.ledger.read_bytes(), b"{broken")

    def test_architecture_catalog_matches_catalog_module_count(self):
        root = Path(__file__).resolve().parent.parent
        result = audit_architecture_catalog_and_imports(root)
        pkg = root / "synodx"
        expected_count = len([p for p in pkg.rglob("*.py") if not any(
            part.startswith(".") or part in {"__pycache__", "dashboard_static"}
            for part in p.relative_to(pkg).parts[:-1])])
        self.assertTrue(result["aligned"], result)
        self.assertEqual(result["unmapped_modules"], [])
        self.assertEqual(result["dependency_violations"], [])
        self.assertEqual(result["total_modules"], expected_count)


if __name__ == "__main__":
    unittest.main()
