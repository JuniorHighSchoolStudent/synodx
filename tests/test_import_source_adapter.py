import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from synodx.import_source_adapter import (
    IMPORT_SOURCE_SCAN_SCHEMA,
    SENSITIVE_PATH_PATTERNS,
    UNKNOWN_BUILTIN_SOURCES,
    UnknownImportSourceAdapter,
    get_import_source_adapter,
    is_sensitive_relative_path,
    is_within_recent_days,
    is_within_root_no_symlink_escape,
    list_import_source_adapters,
    register_import_source_adapter,
    resolve_canonical_repo_identity,
    scan_import_sources,
)

_GIT_ENV = {
    **os.environ, "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                   text=True, encoding="utf-8", errors="replace", env=_GIT_ENV)


def _link_directory(target, link):
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True)
        if done.returncode == 0:
            return "junction"
    return None


class SensitivePathTests(unittest.TestCase):
    def test_sensitive_segments_match(self):
        cases = (
            ".credentials.json", "daemon-auth-2.json", "client_secret.txt", "token.json",
            "id_rsa_key.pem", "settings.json", "settings.json.backup", "config.toml",
            "state.sqlite3", ".env", ".env.local", "memories", "attachments/photo.png",
            "paste-cache/entry", "file-history/item", "shell-snapshots/snap",
            "telemetry/events", "cap_sid", "dictation-history/1",
            "transcription-history.jsonl", "nested/AUTH.lock", "backup\\Token.json",
        )
        for rel_path in cases:
            with self.subTest(rel_path=rel_path):
                self.assertTrue(is_sensitive_relative_path(rel_path))

    def test_benign_and_empty_paths(self):
        for rel_path in ("projects/abc/session-uuid.jsonl", "session_index.jsonl",
                         "sessions/2026/12/13/rollout-1.jsonl", "history/readme.md"):
            with self.subTest(rel_path=rel_path):
                self.assertFalse(is_sensitive_relative_path(rel_path))
        self.assertFalse(is_sensitive_relative_path(""))
        self.assertIn("*.sqlite*", SENSITIVE_PATH_PATTERNS)


class SymlinkEscapeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "root"
        self.outside = self.base / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("x", encoding="utf-8")
        (self.root / "inside.txt").write_text("y", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "child.txt").write_text("z", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_containment_without_links(self):
        self.assertTrue(is_within_root_no_symlink_escape(self.root, self.root))
        self.assertTrue(is_within_root_no_symlink_escape(self.root, self.root / "inside.txt"))
        self.assertTrue(is_within_root_no_symlink_escape(
            self.root, self.root / "sub" / "child.txt"))
        self.assertFalse(is_within_root_no_symlink_escape(
            self.root, self.outside / "secret.txt"))
        self.assertFalse(is_within_root_no_symlink_escape(
            self.root, self.root / ".." / "outside" / "secret.txt"))

    def test_escaping_link_rejected(self):
        link = self.root / "escape"
        if _link_directory(self.outside, link) is None:
            self.skipTest("host forbids directory symlinks and junctions")
        self.assertFalse(is_within_root_no_symlink_escape(self.root, link / "secret.txt"))

    def test_inside_link_allowed(self):
        link = self.root / "inner"
        if _link_directory(self.root / "sub", link) is None:
            self.skipTest("host forbids directory symlinks and junctions")
        self.assertTrue(is_within_root_no_symlink_escape(self.root, link / "child.txt"))


class RepoIdentityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        (self.repo / "README.md").write_text("init\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-q", "-m", "init")

    def tearDown(self):
        self._tmp.cleanup()

    def test_repo_and_worktree_share_git_common_dir(self):
        worktree = self.base / "wt"
        _git(self.repo, "worktree", "add", "--detach", str(worktree), "HEAD")
        main = resolve_canonical_repo_identity(self.repo)
        linked = resolve_canonical_repo_identity(worktree)
        self.assertTrue(main["exists"])
        self.assertEqual(main["pointer_status"], "valid")
        self.assertEqual(Path(main["canonical_root"]), self.repo.resolve())
        self.assertEqual(Path(main["worktree_root"]), self.repo.resolve())
        self.assertTrue(linked["exists"])
        self.assertEqual(Path(linked["canonical_root"]), worktree.resolve())
        self.assertEqual(Path(linked["worktree_root"]), worktree.resolve())
        self.assertEqual(Path(linked["git_common_dir"]), Path(main["git_common_dir"]))

    def test_missing_path_reports_pointer_missing(self):
        expected = {
            "exists": False, "canonical_root": None, "git_common_dir": None,
            "worktree_root": None, "pointer_status": "pointer_missing",
        }
        self.assertEqual(resolve_canonical_repo_identity(None), expected)
        self.assertEqual(resolve_canonical_repo_identity(""), expected)
        self.assertEqual(resolve_canonical_repo_identity(self.base / "absent"), expected)

    def test_non_git_directory_is_valid_pointer_without_git(self):
        plain = self.base / "plain"
        plain.mkdir()
        identity = resolve_canonical_repo_identity(plain)
        self.assertTrue(identity["exists"])
        self.assertEqual(identity["pointer_status"], "valid")
        self.assertIsNone(identity["git_common_dir"])
        self.assertIsNone(identity["worktree_root"])


class RecentDaysTests(unittest.TestCase):
    now = 1_800_000_000.0

    def _iso(self, offset_days):
        moment = datetime.fromtimestamp(self.now + offset_days * 86400, tz=timezone.utc)
        return moment.isoformat().replace("+00:00", "Z")

    def test_iso_bounds(self):
        self.assertTrue(is_within_recent_days(self._iso(-5), now_ts=self.now))
        self.assertTrue(is_within_recent_days(self._iso(-30), now_ts=self.now))
        self.assertFalse(is_within_recent_days(self._iso(-31), now_ts=self.now))
        self.assertFalse(is_within_recent_days(self._iso(1), now_ts=self.now))

    def test_unix_timestamps_and_naive_iso(self):
        self.assertTrue(is_within_recent_days(int(self.now - 86400), now_ts=self.now))
        self.assertFalse(is_within_recent_days(self.now - 40 * 86400, now_ts=self.now))
        naive = datetime.fromtimestamp(self.now - 86400, tz=timezone.utc).replace(tzinfo=None)
        self.assertTrue(is_within_recent_days(naive.isoformat(), now_ts=self.now))

    def test_invalid_or_empty_values(self):
        for value in (None, "", "   ", "not-a-date", True, {}):
            with self.subTest(value=value):
                self.assertFalse(is_within_recent_days(value, now_ts=self.now))
        self.assertFalse(is_within_recent_days(0.0, now_ts=self.now))


class UnknownAdapterTests(unittest.TestCase):
    def test_builtin_unknown_sources_registered(self):
        listed = {entry["source_id"] for entry in list_import_source_adapters()}
        self.assertTrue(set(UNKNOWN_BUILTIN_SOURCES) <= listed)
        for source_id in UNKNOWN_BUILTIN_SOURCES:
            adapter = get_import_source_adapter(source_id)
            self.assertIsInstance(adapter, UnknownImportSourceAdapter)
            self.assertEqual(adapter.capability_state, "unknown")
        with tempfile.TemporaryDirectory() as directory:
            result = scan_import_sources(home_dir=Path(directory))
        scanned = {entry["source_id"] for entry in result["sources"]}
        self.assertTrue(set(UNKNOWN_BUILTIN_SOURCES) <= scanned)

    def test_unknown_scan_is_honest_and_unregistered_does_not_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            result = scan_import_sources(
                home_dir=Path(directory), sources=("orca", "no-such-tool"))
        self.assertEqual(result["schema"], IMPORT_SOURCE_SCAN_SCHEMA)
        self.assertEqual(result["recent_days"], 30)
        known, unregistered = result["sources"]
        self.assertEqual(known["source_id"], "orca")
        self.assertEqual(known["capability_state"], "unknown")
        for key in ("projects", "sessions", "allowlist_paths", "excluded_entries"):
            self.assertEqual(known[key], [])
        self.assertIsNone(known["format_fingerprint"])
        self.assertIsNone(known["cli_version"])
        self.assertEqual(unregistered["source_id"], "no-such-tool")
        self.assertEqual(unregistered["capability_state"], "unknown")
        self.assertEqual(unregistered["status"], "unregistered")


class _RecordingAdapter:
    capability_state = "supported"

    def __init__(self, source_id):
        self.source_id = source_id
        self.calls = []

    def scan(self, home_dir=None, recent_days=30, now_ts=None):
        self.calls.append({"home_dir": home_dir, "recent_days": recent_days, "now_ts": now_ts})
        return {
            "source_id": self.source_id, "capability_state": "supported",
            "source_root": str(home_dir), "format_fingerprint": "recording/1",
            "cli_version": "1.2.3", "allowlist_paths": ["sessions"],
            "excluded_entries": [], "projects": [{"name": "demo"}],
            "sessions": [{"session_id": "s-1"}],
        }


class CustomAdapterTests(unittest.TestCase):
    def test_register_and_scan_custom_adapter(self):
        source_id = "test-recording-source"
        adapter = _RecordingAdapter(source_id)
        register_import_source_adapter(source_id, adapter)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            result = scan_import_sources(
                home_dir=home, sources=(source_id,), recent_days=7, now_ts=123.0)
        entry = result["sources"][0]
        self.assertEqual(entry["capability_state"], "supported")
        self.assertEqual(entry["format_fingerprint"], "recording/1")
        self.assertEqual(entry["sessions"], [{"session_id": "s-1"}])
        self.assertEqual(adapter.calls[-1], {"home_dir": home, "recent_days": 7, "now_ts": 123.0})

    def test_register_without_overwrite_keeps_existing_adapter(self):
        source_id = "test-keep-custom-source"
        original = _RecordingAdapter(source_id)
        replacement = _RecordingAdapter(source_id)
        register_import_source_adapter(source_id, original)
        register_import_source_adapter(source_id, replacement, overwrite=False)
        self.assertIs(get_import_source_adapter(source_id), original)
        register_import_source_adapter(source_id, replacement, overwrite=True)
        self.assertIs(get_import_source_adapter(source_id), replacement)


class AllowlistSpecTests(unittest.TestCase):
    def test_unknown_adapter_has_no_snapshot_spec(self):
        adapter = UnknownImportSourceAdapter("orca")
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(adapter.allowlist_spec(Path(directory)), (None, ()))


if __name__ == "__main__":
    unittest.main()
