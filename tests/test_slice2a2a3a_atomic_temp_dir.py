"""Slice 2A-2a-3A tests: optional temp_dir on io_primitives.atomic_write_bytes."""

from __future__ import annotations

import errno
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synodx.runtime import io_primitives


class Slice2A2a3AAtomicTempDirTests(unittest.TestCase):
    """AC-1 & AC-2 for atomic_write_bytes(..., temp_dir=...)."""

    def test_ac1_default_and_explicit_temp_dir_actual_temp_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_dir = root / "out"
            stage_dir = root / "stage"
            seen_parents: list[Path] = []
            real_mkstemp = tempfile.mkstemp

            def _spy_mkstemp(*args, **kwargs):
                fd, name = real_mkstemp(*args, **kwargs)
                seen_parents.append(Path(name).parent.resolve())
                return fd, name

            with mock.patch.object(io_primitives.tempfile, "mkstemp", side_effect=_spy_mkstemp):
                default_target = target_dir / "default.bin"
                io_primitives.atomic_write_bytes(default_target, b"hello-default")
                self.assertEqual(default_target.read_bytes(), b"hello-default")
                self.assertEqual(seen_parents[-1], target_dir.resolve())

                staged_target = target_dir / "staged.bin"
                io_primitives.atomic_write_bytes(
                    staged_target, b"hello-staged", prefix=".wave-pub-", temp_dir=stage_dir,
                )
                self.assertEqual(staged_target.read_bytes(), b"hello-staged")
                self.assertEqual(seen_parents[-1], stage_dir.resolve())

            self.assertEqual(list(stage_dir.iterdir()), [])
            self.assertEqual(sorted(p.name for p in target_dir.iterdir()), ["default.bin", "staged.bin"])

    def test_ac2_empty_temp_dir_and_regular_file_rejected_before_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_dir = root / "never-created"
            for bad in ("", "   "):
                with self.subTest(temp_dir=bad):
                    with self.assertRaisesRegex(ValueError, "temp_dir_empty"):
                        io_primitives.atomic_write_bytes(
                            missing_dir / "x.bin", b"data", temp_dir=bad,
                        )
                    self.assertFalse(missing_dir.exists())

            reg_file = root / "not-a-dir"
            reg_file.write_text("file", encoding="utf-8")
            with self.assertRaises(OSError):
                io_primitives.atomic_write_bytes(missing_dir / "y.bin", b"data", temp_dir=reg_file)
            self.assertFalse(missing_dir.exists())

    def test_ac2_exdev_cleans_staged_temp_and_propagates_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "out" / "final.bin"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"original")
            stage_dir = root / "stage"

            with (
                mock.patch.object(
                    io_primitives.os, "replace",
                    side_effect=OSError(errno.EXDEV, "Invalid cross-device link"),
                ),
                self.assertRaises(OSError) as ctx,
            ):
                io_primitives.atomic_write_bytes(
                    target, b"replacement", prefix=".wave-pub-", temp_dir=stage_dir,
                )
            self.assertEqual(ctx.exception.errno, errno.EXDEV)
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(list(stage_dir.iterdir()), [])
            self.assertEqual([p.name for p in target.parent.iterdir()], ["final.bin"])


if __name__ == "__main__":
    unittest.main()
