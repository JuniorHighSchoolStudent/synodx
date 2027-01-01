"""隔离样例的路径守卫：根目录创建、相对路径检查、摘要与原子 JSON 写入。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path, PureWindowsPath

MARKER = '.synodx-sample'
_SUBDIRS = ('.runtime', 'workspace', 'evidence', 'archives', 'backups', 'scratch')


def _is_reparse_point(path):
    """path（经 lstat）是否为符号链接或 Windows 重解析点（junction 等）。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
    if os.name == 'nt':
        try:
            attrs = os.lstat(path).st_file_attributes
        except (OSError, AttributeError):
            return False
        return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    return False


def _reject_reparse_chain(path):
    """path 自身或任一祖先为符号链接/junction（reparse point）时拒绝。"""
    current = Path(path)
    while True:
        if _is_reparse_point(current):
            raise ValueError('symlink or junction in path')
        parent = current.parent
        if parent == current:
            break
        current = parent


def is_reparse_point(path) -> bool:
    """公共只读守卫：判断 path 自身是否为符号链接或 Windows 重解析点。"""
    return bool(_is_reparse_point(path))


def reject_reparse_chain(path) -> None:
    """公共守卫：path 自身或任一祖先为 reparse point 时抛 ValueError。"""
    _reject_reparse_chain(path)


def canonical_absolute(path):
    """原始 reparse 检查后以 resolve(strict=False).as_posix() 作为规范字符串。

    Windows 仅接受本地盘符绝对路径，盘符统一大写，拒绝 UNC 与设备路径；
    其余组件拼写保留 resolve 返回原样，不整体 lower/casefold。
    """
    target = Path(path).absolute()
    _reject_reparse_chain(target)
    resolved = target.resolve(strict=False)
    if os.name == 'nt':
        drive = resolved.drive
        if len(drive) != 2 or drive[1] != ':' or not drive[0].isalpha():
            raise ValueError(
                'only local drive-letter absolute Windows paths are supported')
        return drive[0].upper() + ':' + resolved.as_posix()[2:]
    return resolved.as_posix()


def _require_clean_root(root):
    if not root.is_absolute():
        raise ValueError('root must be absolute')
    _reject_reparse_chain(root)
    if not (root / MARKER).exists():
        raise ValueError('root marker missing')


def create_root(path):
    target = Path(path).absolute()
    _reject_reparse_chain(target)
    if target.exists():
        if not target.is_dir():
            raise ValueError('target exists and is not a directory')
        if any(target.iterdir()):
            raise ValueError('directory is not empty')
    else:
        target.mkdir(parents=True)
    (target / MARKER).write_text('synodx-sample\n', encoding='utf-8')
    for directory in _SUBDIRS:
        (target / directory).mkdir(exist_ok=True)
    return target


def checked(root, relative):
    root = Path(root).absolute()
    _require_clean_root(root)

    text = os.fspath(relative)
    if not text:
        raise ValueError('empty path rejected')
    if PureWindowsPath(text).drive:
        raise ValueError('drive-letter path rejected')
    rel = Path(text)
    if rel.is_absolute():
        raise ValueError('absolute path rejected')
    parts = rel.parts
    if not parts or '..' in parts:
        raise ValueError('dot or parent traversal rejected')

    target = root.joinpath(*parts)
    current = root
    for part in parts:
        current = current / part
        if _is_reparse_point(current):
            raise ValueError(f'symlink or junction in path: {part}')
        if not current.exists():
            break
    return target


def git_root(path):
    """向上寻找真实 Git 工作树根（.git 目录或文件）；不调用 shell。"""
    current = Path(path).absolute()
    for candidate in (current, *current.parents):
        if (candidate / '.git').exists():
            return candidate
    return None


def resolve_git_common_dir(project_root) -> Path | None:
    """解析 Git common-dir（兼容普通仓库与 linked worktree），失败返回 None。"""
    root = Path(project_root)
    git_entry = root / '.git'
    if git_entry.is_dir():
        return git_entry
    if not git_entry.is_file():
        return None
    try:
        line = git_entry.read_text(encoding='utf-8').splitlines()[0].strip()
    except (OSError, UnicodeError, IndexError):
        return None
    if not line.lower().startswith('gitdir:'):
        return None
    raw_git_dir = line[7:].strip()
    if not raw_git_dir:
        return None
    try:
        target = Path(raw_git_dir)
        git_dir = (target if target.is_absolute() else root / target).resolve(strict=False)
        common_file = git_dir / 'commondir'
        if common_file.is_file():
            common_lines = common_file.read_text(encoding='utf-8').splitlines()
            common_raw = next((item.strip() for item in common_lines if item.strip()), '')
            if common_raw:
                common_target = Path(common_raw)
                common_dir = (
                    common_target if common_target.is_absolute() else git_dir / common_target
                ).resolve(strict=False)
                if common_dir.is_dir():
                    return common_dir
        if git_dir.is_dir():
            return git_dir
    except (OSError, UnicodeError, ValueError):
        return None
    return None


def resolve_project_runtime_dir(project_root) -> Path:
    """返回项目运行时目录：Git common-dir 下的 synodx，或回退到 .synodx。"""
    root = Path(project_root)
    common = resolve_git_common_dir(root)
    return common / 'synodx' if common is not None else root / '.synodx'


def project_checked(root, relative):
    """正式 project execution 根的相对路径守卫：无 sample marker，仍拒 reparse。

    仅由受核 execution-root/permit 进入；要求 root 落在真实 Git 工作树内，
    且相对路径无盘符/绝对段/父级穿越；不放宽旧 sample ``checked``。
    """
    root = Path(root).absolute()
    _reject_reparse_chain(root)
    if git_root(root) is None:
        raise ValueError('execution root is not a git worktree')
    text = os.fspath(relative)
    if not text:
        raise ValueError('empty path rejected')
    if PureWindowsPath(text).drive:
        raise ValueError('drive-letter path rejected')
    rel = Path(text)
    if rel.is_absolute():
        raise ValueError('absolute path rejected')
    parts = rel.parts
    if not parts or '..' in parts:
        raise ValueError('dot or parent traversal rejected')
    target = root.joinpath(*parts)
    current = root
    for part in parts:
        current = current / part
        if _is_reparse_point(current):
            raise ValueError(f'symlink or junction in path: {part}')
        if not current.exists():
            break
    return target


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value, *, exclusive=False):
    path = Path(path).absolute()
    _reject_reparse_chain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':')).encode('utf-8')
    if exclusive:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
        fd = os.open(path, flags, 0o666)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + '.',
                               suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def win_long_path(path: Path, *, always_prefix: bool = False) -> str:
    r"""Win32 `\\?\` form for resolved paths near MAX_PATH; other platforms unchanged.

    `always_prefix` forces the prefix even for short roots so a shallow root can be
    walked recursively into >MAX_PATH descendants without losing the passthrough.
    """
    if os.name != "nt":
        return str(path)
    raw = os.path.abspath(str(path))
    if raw.startswith("\\\\?\\"):
        return raw
    if not always_prefix and len(raw) < 240:
        return str(path)
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw
