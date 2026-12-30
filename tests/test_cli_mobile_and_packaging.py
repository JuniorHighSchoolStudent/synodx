"""End-to-end pair, relay, and packaging checks."""
import argparse
import contextlib
import io
import json
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import urlopen

from synodx.interfaces.cli import cli
from synodx.interfaces.remote.e2ee_blind_relay import BLIND_ENVELOPE_SCHEMA, has_mobile_crypto
from synodx.interfaces.remote.qr_matrix_svg import render_qr_ansi, render_qr_svg
from synodx.interfaces.governance.verification import KNOWN_CLI_SUBCOMMANDS

ROOT = Path(__file__).resolve().parent.parent


class MobileCliAndPackagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _run(self, argv):
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = cli.main([str(part) for part in argv])
        text = stdout.getvalue()
        return code, json.loads(text) if text.strip() else None

    def _pair(self, action, ledger, *extra):
        return self._run([
            'pair', action, '--project', self.root, '--ledger-path', ledger, *extra,
        ])

    def test_pair_challenge_svg_complete_devices_revoke_and_replay(self):
        ledger = self.root / 'paired-devices.json'
        svg = self.root / 'pair.svg'
        code, challenge = self._pair(
            'challenge', ledger, '--svg-out', svg, '--role', 'operator', '--ttl', '90',
        )
        self.assertEqual(code, 0)
        self.assertEqual(svg.read_text(encoding='utf-8'), render_qr_svg(challenge['qr_payload']))
        self.assertEqual(challenge['qr_ansi'], render_qr_ansi(challenge['qr_payload']))
        self.assertEqual(challenge['role'], 'operator')
        done = self._pair(
            'complete', ledger, '--challenge-id', challenge['challenge_id'],
            f"--code={challenge['one_time_code']}", '--label', 'peer-device',
        )
        self.assertEqual((done[0], done[1]['device_label'], done[1]['role']), (0, 'peer-device', 'operator'))
        replay = self._pair(
            'complete', ledger, '--challenge-id', challenge['challenge_id'],
            f"--code={challenge['one_time_code']}",
        )
        self.assertEqual(replay[0], 2)
        self.assertEqual(replay[1]['ok'], False)
        self.assertEqual(replay[1]['code'], 'pairing_challenge_consumed')
        listed = self._pair('devices', ledger)
        self.assertEqual(listed[0], 0)
        self.assertEqual(listed[1]['devices'][0]['device_id'], done[1]['device_id'])
        revoked = self._pair('revoke', ledger, '--device-id', done[1]['device_id'])
        self.assertEqual((revoked[0], revoked[1]['revoked']), (0, True))

    def test_pair_no_ansi_output_file_and_missing_revoke(self):
        ledger = self.root / 'ledger.json'
        out = self.root / 'challenge.json'
        code = cli.main([
            'pair', 'challenge', '--project', str(self.root), '--ledger-path', str(ledger),
            '--no-ansi', '--output', str(out),
        ])
        body = json.loads(out.read_text(encoding='utf-8'))
        self.assertEqual(code, 0)
        self.assertNotIn('qr_ansi', body)
        self.assertEqual(body['role'], 'owner')
        self.assertEqual(body['endpoint_url'], 'http://127.0.0.1:8765')
        missing = self._pair('revoke', ledger, '--device-id', 'dev-missing')
        self.assertEqual((missing[0], missing[1]['ok'], missing[1]['code']), (2, False, 'device_not_found'))

    def test_relay_status_keygen_and_fail_closed(self):
        code, status = self._run(['relay', 'status'])
        self.assertEqual(code, 0)
        self.assertEqual(status['ok'], True)
        self.assertEqual(status['mobile_crypto_available'], has_mobile_crypto())
        self.assertEqual(status['envelope_schema'], BLIND_ENVELOPE_SCHEMA)
        code, keys = self._run(['relay', 'keygen'])
        if has_mobile_crypto():
            self.assertEqual(code, 0)
            self.assertTrue(keys['private_key'])
            self.assertTrue(keys['public_key'])
            self.assertNotEqual(keys['private_key'], keys['public_key'])
        else:
            self.assertEqual(code, 2)
            self.assertEqual(keys['ok'], False)
            self.assertEqual(keys['code'], 'capability_missing')
        with patch('synodx.interfaces.remote.e2ee_blind_relay._FORCE_DISABLE_CRYPTO', True):
            blocked_code, blocked = self._run(['relay', 'keygen'])
        self.assertEqual(blocked_code, 2)
        self.assertEqual(blocked['ok'], False)
        self.assertEqual(blocked['code'], 'capability_missing')
        self.assertTrue(blocked['message'])

    def test_relay_serve_blind_once_binds_then_closes(self):
        code, body = self._run([
            'relay', 'serve-blind', '--host', '127.0.0.1', '--port', '0',
            '--max-queue', '4', '--once',
        ])
        self.assertEqual(code, 0)
        self.assertEqual(body['ok'], True)
        self.assertEqual(body['mode'], 'zero_knowledge_blind_relay')
        self.assertTrue(body['relay_url'].startswith('http://127.0.0.1:'))
        self.assertFalse(body['relay_url'].endswith(':0'))
        with self.assertRaises(URLError):
            urlopen(body['relay_url'] + '/relay/v1/health', timeout=2)

    def test_pyproject_optional_mobile_crypto_keeps_base_empty(self):
        payload = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
        project = payload['project']
        self.assertEqual(project['dependencies'], [])
        extra = project['optional-dependencies']['mobile-crypto']
        self.assertEqual(extra, ['cryptography>=43.0'])

    def test_known_cli_subcommands_match_live_parser(self):
        actions = [action for action in cli.parser()._actions
                   if isinstance(action, argparse._SubParsersAction)]
        self.assertEqual(len(actions), 1)
        live = set(actions[0].choices)
        self.assertEqual(set(KNOWN_CLI_SUBCOMMANDS), live)
        self.assertEqual(len(KNOWN_CLI_SUBCOMMANDS), 32)
        self.assertEqual(len(live), 32)
        self.assertIn('lookback', live)
        self.assertIn('audit-wave', live)
        self.assertIn('pair', live)
        self.assertIn('relay', live)
        self.assertIn('voice', live)


if __name__ == '__main__':
    unittest.main()
