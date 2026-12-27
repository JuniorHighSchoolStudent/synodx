"""CLI checks for quick-connect pairing and local voice intake."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.interfaces.cli import cli
from synodx.interfaces.governance.arch_layer_catalog import audit_architecture_catalog_and_imports
from synodx.interfaces.governance.verification import KNOWN_CLI_SUBCOMMANDS


class VoiceAndQuickConnectCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _run(self, argv):
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = cli.main([str(part) for part in argv])
        text = stdout.getvalue()
        return code, json.loads(text) if text.strip() else None

    def test_pair_quick_connect_scan_url_needs_no_install(self):
        ledger = self.root / 'paired-devices.json'
        svg = self.root / 'pair.svg'
        code, body = self._run([
            'pair', 'quick-connect', '--project', self.root, '--ledger-path', ledger,
            '--endpoint-url', 'http://192.168.1.10:8765', '--no-ansi', '--svg-out', svg,
        ])
        self.assertEqual(code, 0)
        self.assertIs(body['install_required'], False)
        self.assertNotIn('qr_ansi', body)
        cid, token = body['challenge_id'], body['one_time_code']
        expected = f'http://192.168.1.10:8765/?pair_cid={cid}&pair_code={token}#view-mobile'
        self.assertEqual(body['scan_url'], expected)
        self.assertEqual(svg.read_text(encoding='utf-8'), body['qr_svg'])

    def test_pair_quick_connect_rejects_bad_port_and_short_ttl(self):
        ledger = self.root / 'ledger.json'
        common = ['pair', 'quick-connect', '--project', self.root, '--ledger-path', ledger,
                  '--endpoint-url', 'http://192.168.1.10:8765', '--no-ansi']
        bad_port = self._run([*common, '--port', '0'])
        self.assertEqual(bad_port[0], 2)
        self.assertEqual(bad_port[1]['ok'], False)
        self.assertEqual(bad_port[1]['code'], 'invalid_quick_connect')
        short_ttl = self._run([*common, '--ttl', '1'])
        self.assertEqual(short_ttl[0], 2)
        self.assertEqual(short_ttl[1]['code'], 'invalid_pairing_ttl')

    def test_voice_capabilities_intake_submit_help_and_list(self):
        code, caps = self._run(['voice', 'capabilities'])
        self.assertEqual(code, 0)
        self.assertIn('available', caps)
        self.assertIs(caps['local_only'], True)
        self.assertIs(caps['cloud_upload'], False)
        self.assertIsInstance(caps['backends'], list)
        code, saved = self._run([
            'voice', 'intake', '--project', self.root, '--submit-help',
            '--text', '呃 那个 帮我检查构建', '--context-ref', 'build-log',
        ])
        self.assertEqual(code, 0)
        self.assertEqual(saved['raw_transcript'], '呃 那个 帮我检查构建')
        self.assertEqual(saved['cleaned_text'], '帮我检查构建')
        self.assertEqual(saved['context_refs'], ['build-log'])
        self.assertEqual(saved['help_request']['question'], '帮我检查构建')
        self.assertTrue(str(saved['help_request']['help_id']).startswith('hlp-'))
        code, listed = self._run(['voice', 'list', '--project', self.root, '--limit', '20'])
        self.assertEqual(code, 0)
        self.assertEqual(listed['intakes'][0]['intake_id'], saved['intake_id'])
        self.assertEqual(listed['intakes'][0]['cleaned_text'], '帮我检查构建')

    def test_voice_transcribe_fails_closed_without_local_stt(self):
        audio = self.root / 'clip.webm'
        audio.write_bytes(b'\x1a\x45\xdf\xa3not-a-real-model')
        missing = {'available': False, 'backends': [], 'local_only': True, 'cloud_upload': False}
        target = 'synodx.orchestration.scheduler.voice_input_intake.detect_local_stt_backends'
        with patch(target, return_value=missing):
            code, body = self._run([
                'voice', 'transcribe', '--audio-file', audio, '--locale', 'zh-CN',
            ])
        self.assertEqual(code, 2)
        self.assertIs(body['ok'], False)
        self.assertEqual(body['code'], 'capability_missing')
        self.assertTrue(body['message'])

    def test_architecture_catalog_counts_voice_modules(self):
        root = Path(__file__).resolve().parent.parent
        result = audit_architecture_catalog_and_imports(root)
        self.assertTrue(result['aligned'], result)
        self.assertEqual(result['unmapped_modules'], [])
        self.assertEqual(result['dependency_violations'], [])
        self.assertGreaterEqual(result['total_modules'], 238)
        self.assertEqual(len(KNOWN_CLI_SUBCOMMANDS), 31)
        self.assertIn('voice', KNOWN_CLI_SUBCOMMANDS)


if __name__ == '__main__':
    unittest.main()
