"""Layer 3: layered-config 的原子替换与 WAL/fencing 持久化。

自 ``layered_config_manager`` 抽出，保持原语义不变：仓库内目标经 fenced WAL 提交，仓库外
目标走原子替换；``.git`` 内提交受限时回退原子替换。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from synodx.storage.fencing.fenced_workspace_commit import FencedEpochCoordinator, FencingError


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _atomic_replace(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".cfg-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _fenced_write(root: Path, journal: Path, rel_path: str, content: bytes) -> None:
    coord = FencedEpochCoordinator(journal_dir=journal)
    work_ref, claim_id = "layered-config", "layered-config-claim"
    epoch = coord.reserve_next_inactive_epoch(work_ref, claim_id)
    try:
        coord.write_file(root, journal, work_ref=work_ref, claim_id=claim_id, epoch=epoch,
                         rel_path=rel_path, content_bytes=content)
    finally:
        coord.revoke_token(work_ref, qualified_stop_proven=True)


def _journal_for(t_path: Path, journal_dir) -> Path:
    if journal_dir is None:
        return t_path.parent / ".runtime" / "config_wal"
    return Path(journal_dir)


def persist_config_scope(root: Path, t_path: Path, content: bytes, journal_dir) -> None:
    """仓库内目标经 fenced WAL 提交，仓库外或 ``.git`` 受限时原子替换。"""
    if not _inside(root, t_path):
        _atomic_replace(t_path, content)
        return
    resolved = root.resolve()
    rel = t_path.resolve().relative_to(resolved)
    journal = _journal_for(t_path, journal_dir)
    try:
        _fenced_write(resolved, journal, rel.as_posix(), content)
    except FencingError:
        if ".git" not in rel.parts:
            raise
        _atomic_replace(t_path, content)
