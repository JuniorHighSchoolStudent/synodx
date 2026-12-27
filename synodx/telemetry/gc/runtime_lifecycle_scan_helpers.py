"""Extracted submodule ``runtime_lifecycle_scan_helpers`` from ``runtime_lifecycle_scanner.py``."""

import ctypes
import hashlib
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path


RUNTIME_LIFECYCLE_SCHEMA = "runtime-lifecycle-scan/1"


_STATE_HINTS = {"active_in_flight": "in_flight_active",
                "resumable_dirty_or_unmerged": "resume_dirty_worktree",
                "resumable_open_request": "continue_open_request",
                "unknown_protected": "reconcile_unknown_state"}


_NO_MOD = r"(?![^\n，。；;（）()]{0,16}(?:前|准备|检查|评审|审核|审批|确认|门禁|验证|测试|预检|条件|方案|计划|草案|申请|请求))"


_TERMINAL_RE = re.compile(
    rf"已接收并(?:本地)?快进合入{_NO_MOD}|已(?:本地)?快进合入{_NO_MOD}|已(?:在)?本地(?:主线)?(?:快进)?合入{_NO_MOD}|"
    rf"已完成[^\n，。；;]{{0,24}}(?:快进)?合入{_NO_MOD}|已合入{_NO_MOD}|"
    rf"按用户[^\n，。；;]{{0,20}}(?:指示|授权)快进合入{_NO_MOD}|"
    rf"(?:已通过|全部通过|全席通过)[^\n。；;]{{0,80}}[，,\s]快进合入本地{_NO_MOD}|"
    rf"(?:已通过|全部通过|全席通过)[^\n。；;]{{0,80}}[，,\s]合入本地{_NO_MOD}|"
    r"\bmerged_to_local_main\b|\bmerged_to_main(?:_\w+)?\b|\bclosed\b"
)


_UNRESOLVED_MARKERS = (
    "未接收", "待审", "在研", "not closed", "not merged", "unmerged",
    "未合入", "未关闭", "未结束",
    "待合入", "尚未合入", "尚未快进", "暂未合入", "暂未快进", "准备合入",
    "即将合入", "即将快进", "拟合入", "拟快进", "计划合入", "待快进",
    "未完成", "待闭环", "in_progress", "candidate_frozen",
    "ready_for_local_main_ff", "待办", "未闭环",
    # REVIEW-1 r4 Blocker-01: compound pre-merge phrases are never terminal.
    # Bare nouns (检查/测试/计划 ...) are deliberately absent: real merged docs
    # legitimately mention them, so only a 合入-prefixed compound is unresolve.
    "合入前", "合入前检查", "合入准备", "合入检查", "合入评审", "合入审核", "合入审批",
    "合入确认", "合入门禁", "合入验证", "合入测试", "合入预检", "合入条件",
    "合入方案", "合入计划", "合入草案", "合入申请", "合入请求",
    # REVIEW-1 r5 Blocker-01 / WP-R6-SEAL: complete pending/unapproved guards.
    "等待用户授权", "等待授权", "等待批准", "等待确认", "等待验收",
    "尚未获批", "尚未批准", "尚未授权", "尚未通过", "尚未验收",
    "未获批", "未批准", "未授权",
    "待批准", "待授权", "待验收", "待确认",
)


_CN_NEGATED_MERGE_RE = re.compile(
    r"(?:没有|并未|还未|还没|暂未|尚未|未|待|等待|计划|准备|即将|预计|打算|拟|不|非)"
    r"(?!推送|发布|同步|上传|部署|外部|远端|阻断|影响|改变|动|含|变|改|误)"
    r"[^\n]*?(?:快进合入|合入本地|本地快进合入|合入\s*`?main|合入主线|合入|关闭|结束)"
)


_EN_NEGATED_MERGE_RE = re.compile(
    r"\b(?:not|never|no|without|pending|planned|awaiting|to\s+be|ready\s+for)\b"
    r"[^\n]*?\b(?:merged|closed|ff|fast[- ]?forward)\b"
)


_ZERO_BLOCKER_RE = re.compile(r"(?:\b0|zero)[_\s-]+block(?:er|ers|ing)?\b", re.I)


_BLOCK_RE = re.compile(r"\bblock(?:ed|er|ers|ing)?\b", re.I)


_STATUS_LINE_LIMIT = 40


_STORE_RE = re.compile(r"\.(?:sqlite3?|db)$|^outbox$", re.I)


_STATUS_PREFIX_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:当前状态|状态|status)(?:\*\*)?\s*[:：]", re.I)


_SUPERSEDED_RE = re.compile(r"superseded_by[`*'\"]*\s*[:：]\s*(\S*)", re.I)


_SELF_SUPERSEDED_RE = re.compile(
    r"(?:本请求|本记录|本候选|当前请求|当前记录|当前候选)[^\n。；;]*?"
    r"(?:被替代|已被[^\n。；;]*?替代)")


_EMPTY_SUPERSEDED = {"", "none", "null", "无", "n/a"}


_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?))?(Z|[+-]\d{2}:?\d{2})?")


_PREVIEW_FIELDS = ("entry_id", "rel_path", "kind", "linked_request_id", "lifecycle_state",
                   "state_reason", "resume_hint")


_EMPTY_FACTS = dict.fromkeys(("git_inspect_ok", "dirty_count", "unmerged_commits",
                              "head_commit_ts", "worktree_head", "fingerprint_body"))


_GIT_TIMEOUT_SEC, _MAX_HASH_FILES, _FAST_FILE_BUDGET = 30, 50000, 2000


_CONTENT_HASH_FILE_CAP = 200


_PROCESS_QUERY_LIMITED_INFORMATION, _STILL_ACTIVE = 0x1000, 259


def probe_pid_liveness(pid: int) -> str:
    """Tri-state PID liveness: `alive` / `dead` / `unknown`; never guess dead."""
    if type(pid) is not int or pid <= 0:
        return "unknown"
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError as exc:
            if isinstance(exc, ProcessLookupError):
                return "dead"
            return "alive" if isinstance(exc, PermissionError) else "unknown"
        return "alive"
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype, kernel.CloseHandle.argtypes = ctypes.c_void_p, (ctypes.c_void_p,)
    kernel.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # 87 = no such PID; 5 ACCESS_DENIED proves nothing.
        return "dead" if kernel.GetLastError() == 87 else "unknown"
    code = ctypes.c_ulong()
    try:
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return "unknown"
        return "alive" if code.value == _STILL_ACTIVE else "dead"
    finally:
        kernel.CloseHandle(handle)


def _take(path: Path, budget: list[int] | None = None):
    """Streaming `os.scandir`; the shared budget stops enumeration at `budget + 1` entries."""
    with os.scandir(path) as it:
        for entry in it:
            if budget is not None:
                budget[0] -= 1
                if budget[0] < 0:
                    return
            yield Path(entry.path)


def _iter_entries(runtime_root: Path, errors: list | None = None,
                  budget: list[int] | None = None):
    """Runtime entries; only a missing root is silently empty, unreadable ones are recorded."""
    ordered = lambda items: sorted(items, key=lambda item: item.name)
    try:
        children = ordered(_take(runtime_root, budget))
    except FileNotFoundError:
        return
    except OSError:
        if errors is not None: errors.append(runtime_root)
        return
    for child in children:
        if child.name != "worktrees" or child.is_symlink() or not child.is_dir():
            yield child.name, child
            continue
        try:
            nested = ordered(_take(child, budget))
        except FileNotFoundError:
            nested = []
        except OSError:
            if errors is not None: errors.append(child)
            yield child.name, child
            continue
        yield from ((f"worktrees/{item.name}", item) for item in nested)


def _win_long_path(path: Path, *, always_prefix: bool = False) -> str:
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


def _sha256_file(path: Path):
    """`None` on any read failure: an unreadable file never gets a placeholder hash."""
    try:
        return hashlib.sha256(Path(_win_long_path(path)).read_bytes()).hexdigest()
    except OSError:
        return None


def _content_digest(path: Path, rows: list, content: bool, max_hash_files: int):
    """Full content hash up to `_CONTENT_HASH_FILE_CAP`; above it a metadata tree fingerprint.

    `None` over `max_hash_files` keeps the fail-closed `fingerprint_cap_exceeded` path.
    """
    if not content or len(rows) > max_hash_files:
        return None
    if len(rows) <= _CONTENT_HASH_FILE_CAP:
        digests = [_sha256_file(path / rel) for rel, _info in rows]
        if None in digests:
            # One unreadable file fails the whole aggregate; never hash a partial body.
            return None
        body = "\x1f".join(f"{rel}\x1f{info.st_size}\x1f{digest}"
                           for (rel, info), digest in zip(rows, digests))
        return hashlib.sha256(body.encode("utf-8")).hexdigest()
    body = "".join(f"{rel}\0{info.st_size}\0{info.st_mtime_ns}\n" for rel, info in rows)
    return "meta-v1:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def _stats(path: Path, *, content: bool = True, max_hash_files: int = _MAX_HASH_FILES) -> dict:
    scan_path = Path(_win_long_path(path, always_prefix=True))
    try:
        top = scan_path.lstat()
    except OSError:
        return {"size_bytes": 0, "file_count": 0, "mtime_ns": 0, "content_sha256": "-"}
    if not stat.S_ISDIR(top.st_mode) or scan_path.is_symlink():
        return {"size_bytes": top.st_size, "file_count": 1, "mtime_ns": top.st_mtime_ns,
                "content_sha256": _sha256_file(scan_path) if content else "-"}
    rows, failed = [], []
    for base, _dirs, names in os.walk(scan_path, followlinks=False, onerror=failed.append):
        for name in names:
            full = Path(base) / name
            try:
                rows.append((full.relative_to(scan_path).as_posix(), full.lstat()))
            except OSError as exc:
                failed.append(exc)
    rows.sort()
    digest = _content_digest(scan_path, rows, content, max_hash_files) if content else "-"
    if failed:
        # Any traversal or `lstat` failure yields `None`, never an incomplete fingerprint.
        digest = None
    return {"size_bytes": sum(info.st_size for _, info in rows), "file_count": len(rows),
            "mtime_ns": max([top.st_mtime_ns, *(i.st_mtime_ns for _, i in rows)]),
            "content_sha256": digest}


def _lock_active(path: Path, is_symlink: bool):
    locks = []
    if not is_symlink and path.is_dir():
        try:
            locks = [child for child in path.iterdir()
                     if child.suffix in (".pid", ".lock") or child.name == ".lock"]
        except OSError:
            return "unknown"
    elif not is_symlink and path.suffix in (".pid", ".lock"):
        locks = [path]
    try:
        states = [probe_pid_liveness(int(lock.read_text(
            encoding="utf-8", errors="ignore").strip())) for lock in locks]
    except (OSError, ValueError):
        return "unknown"
    return "unknown" if "unknown" in states else any(s == "alive" for s in states)


def _hold_active(entry_id: str, path: Path, policy: Mapping) -> bool:
    if entry_id in policy["hold_ids"] or entry_id.split("/")[-1] in policy["hold_ids"]:
        return True
    try:
        return not path.is_symlink() and (path / ".gc-hold").exists()
    except OSError:
        return True


def _request_ids(project_root: Path) -> tuple[set, bool]:
    path = project_root / "coordination" / "requests"
    try:
        return {item.name for item in path.iterdir() if item.is_dir()}, True
    except OSError:
        return (set(), False) if path.exists() else (set(), True)
