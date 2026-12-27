"""本地优先语音口述接入的行为测试。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.orchestration.scheduler.voice_input_intake import ALLOWED_VOICE_SOURCES, MAX_AUDIO_BYTES, MAX_TRANSCRIPT_CHARS, VOICE_INTAKE_SCHEMA, VoiceCapabilityError, clean_oral_transcript, default_voice_ledger_path, detect_local_stt_backends, list_voice_blurt_intakes, save_voice_blurt_intake, transcribe_local_audio_bytes

_SEEN: dict = {}


class _ModuleSpec:
    origin = r"C:\mods\faster_whisper\__init__.py"


def _which_known(name: str):
    found = {"whisper-cpp": r"C:\tools\whisper-cpp.exe", "whisper": r"C:\tools\whisper.exe"}
    return found.get(name)


def _ok_runner(temp_path, locale):
    _SEEN["path"] = temp_path
    _SEEN["locale"] = locale
    _SEEN["exists"] = os.path.isfile(temp_path)
    _SEEN["size"] = os.path.getsize(temp_path)
    return "呃，um, like, enum_token!!"


def _boom_runner(temp_path, _locale):
    _SEEN["path"] = temp_path
    raise RuntimeError("stt-failed")


def _save_worker(root: Path, index: int, errors: list) -> None:
    try:
        save_voice_blurt_intake(
            root, raw_transcript=f"并发 {index} enum_token", source="manual_transcript",
        )
    except Exception as exc:
        errors.append(repr(exc))


def _worktree_pollution(root: Path) -> list[str]:
    found = []
    for current, _dirs, files in os.walk(root):
        for name in files:
            rel = Path(current, name).relative_to(root).as_posix()
            if rel == ".git" or rel.startswith(".git/"):
                continue
            found.append(rel)
    return found


class VoiceInputIntakeTests(unittest.TestCase):
    def test_clean_preserves_raw_and_strips_fillers(self) -> None:
        raw = "  呃，嗯 啊，那个，就是说 Um, uh, like, enum_token 与 max_um!!\r\n好啊，token_uh_id  "
        result = clean_oral_transcript(raw, locale="zh-CN")
        cleaned = result["cleaned_text"]
        self.assertEqual(result["raw_transcript"], raw)
        self.assertEqual(result["locale"], "zh-CN")
        self.assertTrue(result["changed"])
        self.assertEqual(cleaned, "enum_token 与 max_um!\n好啊，token_uh_id")
        self.assertNotIn("\r", cleaned)
        self.assertNotRegex(cleaned, r"\bum\b")
        self.assertNotRegex(cleaned, r"\buh\b")
        kept = clean_oral_transcript("I like this enum_token")
        self.assertIn("like", kept["cleaned_text"])
        self.assertIn("enum_token", kept["cleaned_text"])

    def test_clean_never_blanks_technical_content(self) -> None:
        exact = clean_oral_transcript("enum_token")
        self.assertEqual(exact["cleaned_text"], "enum_token")
        self.assertFalse(exact["changed"])
        self.assertEqual(exact["raw_transcript"], "enum_token")
        fillers = "呃，嗯，啊"
        fallback = clean_oral_transcript(fillers)
        self.assertEqual(fallback["raw_transcript"], fillers)
        self.assertEqual(fallback["cleaned_text"], fillers)
        self.assertNotEqual(fallback["cleaned_text"], "")
        spaced = clean_oral_transcript("enum_token    max_um")
        self.assertEqual(spaced["cleaned_text"], "enum_token max_um")
        self.assertTrue(spaced["changed"])
        with self.assertRaises(VoiceCapabilityError) as blank:
            clean_oral_transcript("   ")
        self.assertEqual(blank.exception.code, "invalid_voice_input")
        self.assertEqual(blank.exception.status_code, 400)
        with self.assertRaises(VoiceCapabilityError) as too_long:
            clean_oral_transcript("a" * (MAX_TRANSCRIPT_CHARS + 1))
        self.assertEqual(too_long.exception.status_code, 400)

    def test_error_status_defaults(self) -> None:
        missing = VoiceCapabilityError("capability_missing")
        oversized = VoiceCapabilityError("audio_too_large")
        invalid = VoiceCapabilityError("invalid_voice_input")
        self.assertEqual(missing.status_code, 501)
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(invalid.status_code, 400)
        self.assertIsInstance(missing, RuntimeError)

    def test_detect_and_missing_backend_fails_closed(self) -> None:
        with patch("synodx.orchestration.scheduler.voice_input_intake.shutil.which", side_effect=_which_known), patch(
            "synodx.orchestration.scheduler.voice_input_intake.importlib.util.find_spec", return_value=_ModuleSpec(),
        ):
            found = detect_local_stt_backends()
        names = [item["name"] for item in found["backends"]]
        self.assertEqual(names, ["whisper-cpp", "whisper", "faster_whisper"])
        self.assertEqual(found["backends"][0]["kind"], "cli")
        self.assertEqual(found["backends"][2]["kind"], "module")
        self.assertTrue(found["available"])
        self.assertTrue(found["local_only"])
        self.assertFalse(found["cloud_upload"])
        self.assertFalse(found["tiers"][0]["requires_https"])
        self.assertTrue(found["tiers"][2]["available"])
        with patch("synodx.orchestration.scheduler.voice_input_intake.shutil.which", return_value=None), patch(
            "synodx.orchestration.scheduler.voice_input_intake.importlib.util.find_spec", return_value=None,
        ):
            quiet = detect_local_stt_backends()
            self.assertFalse(quiet["available"])
            self.assertFalse(quiet["tiers"][2]["available"])
            with self.assertRaises(VoiceCapabilityError) as ctx:
                transcribe_local_audio_bytes(b"\x1a\x45\xdf\xa3")
        self.assertEqual(ctx.exception.code, "capability_missing")
        self.assertEqual(ctx.exception.status_code, 501)
        self.assertIn("never uploaded", str(ctx.exception))

    def test_transcribe_rejects_empty_and_oversized_payloads(self) -> None:
        with self.assertRaises(VoiceCapabilityError) as empty:
            transcribe_local_audio_bytes(b"")
        self.assertEqual(empty.exception.code, "invalid_audio_payload")
        self.assertEqual(empty.exception.status_code, 400)
        with self.assertRaises(VoiceCapabilityError) as wrong:
            transcribe_local_audio_bytes("not-bytes")
        self.assertEqual(wrong.exception.status_code, 400)
        with self.assertRaises(VoiceCapabilityError) as huge:
            transcribe_local_audio_bytes(b"x" * 32, max_bytes=8)
        self.assertEqual(huge.exception.code, "audio_too_large")
        self.assertEqual(huge.exception.status_code, 413)
        self.assertGreater(MAX_AUDIO_BYTES, 8)

    def test_transcribe_runner_cleans_text_and_removes_temp(self) -> None:
        _SEEN.clear()
        with patch("synodx.orchestration.scheduler.voice_input_intake.shutil.which", return_value=None), patch(
            "synodx.orchestration.scheduler.voice_input_intake.importlib.util.find_spec", return_value=None,
        ):
            result = transcribe_local_audio_bytes(
                b"webm-bytes", filename="clip.webm", locale="en-US", runner=_ok_runner,
            )
        self.assertTrue(_SEEN["exists"])
        self.assertEqual(_SEEN["size"], len(b"webm-bytes"))
        self.assertEqual(_SEEN["locale"], "en-US")
        self.assertFalse(os.path.exists(_SEEN["path"]))
        self.assertTrue(result["ok"])
        self.assertEqual(result["backend"], "injected_runner")
        self.assertTrue(result["local_only"])
        self.assertFalse(result["cloud_upload"])
        self.assertEqual(result["raw_transcript"], "呃，um, like, enum_token!!")
        self.assertEqual(result["cleaned_text"], "enum_token!")
        self.assertEqual(result["locale"], "en-US")
        _SEEN.clear()
        with self.assertRaises(RuntimeError):
            transcribe_local_audio_bytes(b"abc", runner=_boom_runner)
        self.assertFalse(os.path.exists(_SEEN["path"]))

    def test_ledger_git_repo_has_no_worktree_pollution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            record = save_voice_blurt_intake(
                root, raw_transcript="  呃，enum_token!!  ", source="keyboard_dictation",
                context_refs=("  ref-a  ", "", "ref-b"), target_help_id=" help-1 ",
                stt_backend="local",
            )
            ledger = root / ".git" / "synodx" / "mobile_sync" / "voice_intakes.json"
            self.assertEqual(default_voice_ledger_path(root), ledger)
            self.assertTrue(ledger.is_file())
            self.assertEqual(_worktree_pollution(root), [])
            self.assertFalse((root / ".synodx").exists())
            self.assertEqual(record["schema"], VOICE_INTAKE_SCHEMA)
            self.assertEqual(record["raw_transcript"], "  呃，enum_token!!  ")
            self.assertEqual(record["cleaned_text"], "enum_token!")
            self.assertEqual(record["context_refs"], ["ref-a", "ref-b"])
            self.assertEqual(record["target_help_id"], "help-1")
            self.assertTrue(record["created_at"].endswith("Z"))
            self.assertTrue(record["local_only"])
            self.assertFalse(record["cloud_upload"])
            self.assertIn(record["source"], ALLOWED_VOICE_SOURCES)
            listed = list_voice_blurt_intakes(root, limit=20)
            self.assertEqual(listed[0]["intake_id"], record["intake_id"])

    def test_gitfile_resolution_and_non_git_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work, gitdir = base / "work", base / "real-git"
            work.mkdir()
            gitdir.mkdir()
            (work / ".git").write_text("gitdir: ../real-git\n", encoding="utf-8")
            resolved = default_voice_ledger_path(work)
            expected = (gitdir / "synodx" / "mobile_sync" / "voice_intakes.json").resolve()
            self.assertEqual(resolved, expected)
            save_voice_blurt_intake(work, raw_transcript="gitdir enum_token")
            self.assertTrue(expected.is_file())
            self.assertEqual(_worktree_pollution(work), [])
            loose = base / "loose"
            loose.mkdir()
            loose_ledger = loose / ".synodx" / "mobile_sync" / "voice_intakes.json"
            self.assertEqual(default_voice_ledger_path(loose), loose_ledger)
            save_voice_blurt_intake(loose, raw_transcript="loose enum_token", source="local_stt")
            self.assertTrue(loose_ledger.is_file())

    def test_list_order_limit_and_unknown_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            saved = []
            for index in range(3):
                saved.append(save_voice_blurt_intake(root, raw_transcript=f"顺序 {index} enum_token"))
            newest = list_voice_blurt_intakes(root, limit=2)
            self.assertEqual([item["intake_id"] for item in newest], [saved[2]["intake_id"], saved[1]["intake_id"]])
            self.assertEqual(len(list_voice_blurt_intakes(root, limit=0)), 1)
            self.assertEqual(len(list_voice_blurt_intakes(root, limit=500)), 3)
            with self.assertRaises(VoiceCapabilityError) as ctx:
                save_voice_blurt_intake(root, raw_transcript="enum_token", source="remote_upload")
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(ctx.exception.code, "invalid_voice_source")

    def test_concurrent_saves_and_ledger_bound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            errors: list = []
            threads = [threading.Thread(target=_save_worker, args=(root, index, errors)) for index in range(12)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            listed = list_voice_blurt_intakes(root, limit=100)
            self.assertEqual(len(listed), 12)
            self.assertEqual(len({item["intake_id"] for item in listed}), 12)
            texts = {item["raw_transcript"] for item in listed}
            self.assertEqual(texts, {f"并发 {index} enum_token" for index in range(12)})
            ledger = default_voice_ledger_path(root)
            self.assertTrue(str(ledger).replace("\\", "/").endswith(".git/synodx/mobile_sync/voice_intakes.json"))
            self.assertEqual(_worktree_pollution(root), [])
            payload = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], VOICE_INTAKE_SCHEMA)
            for extra in range(190):
                save_voice_blurt_intake(root, raw_transcript=f"extra {extra} enum_token")
            stored = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(len(stored["intakes"]), 200)
            self.assertEqual(stored["intakes"][-1]["raw_transcript"], "extra 189 enum_token")


if __name__ == "__main__":
    unittest.main()
