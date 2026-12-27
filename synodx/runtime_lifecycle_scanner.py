"""Unified runtime lifecycle scan; unverifiable entries fail closed into `unknown_protected`."""

import ctypes
import hashlib
import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from .runtime_gc_policy import evaluate_gc_eligibility, normalize_runtime_gc_policy

RUNTIME_LIFECYCLE_SCHEMA = "runtime-lifecycle-scan/1"
_STATE_HINTS = {"active_in_flight": "in_flight_active",
                "resumable_dirty_or_unmerged": "resume_dirty_worktree",
                "resumable_open_request": "continue_open_request",
                "unknown_protected": "reconcile_unknown_state"}
# REVIEW-1 r3 Blocker-01: only an explicit completed/merged assertion is terminal;
# bare non-past-tense phrases ("快进合入"/"合入本地") never close a request alone.
# REVIEW-1 r4/r5 Blocker-01: a same-clause negative lookahead after every Chinese
# 合入 keeps pre-merge phrases (合入前检查/合入本地 main 前检查/合入准备 ...)
# from ever reading as a merge.
_NO_MOD = r"(?![^\n，。；;（）()]{0,16}(?:前|准备|检查|评审|审核|审批|确认|门禁|验证|测试|预检|条件|方案|计划|草案|申请|请求))"
_TERMINAL_RE = re.compile(
    rf"已接收并(?:本地)?快进合入{_NO_MOD}|已(?:本地)?快进合入{_NO_MOD}|已(?:在)?本地(?:主线)?(?:快进)?合入{_NO_MOD}|"
    rf"已完成[^\n，。；;]{{0,24}}(?:快进)?合入{_NO_MOD}|已合入{_NO_MOD}|"
    rf"按用户[^\n，。；;]{{0,20}}(?:指示|授权)快进合入{_NO_MOD}|"
    rf"(?:已通过|全部通过|全席通过)[^\n。；;]{{0,80}}[，,\s]快进合入本地{_NO_MOD}|"
    rf"(?:已通过|全部通过|全席通过)[^\n。；;]{{0,80}}[，,\s]合入本地{_NO_MOD}|"
    r"\bmerged_to_local_main\b|\bmerged_to_main(?:_\w+)?\b|\bclosed\b"
)
# SUP2-M01 / REVIEW-1 Blocker-01: negated or pending phrasing is never terminal.
# Bare "尚未" is deliberately excluded: real merged docs say "尚未推送至远端".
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
# REVIEW-1 r3 Blocker-01: negation/pending/plan prefixes span any number of
# characters and commas before a merge/close word (no 10-char window or clause
# punctuation blind spot). The lookahead keeps real merged-doc disclaimers such
# as "未推送/未发布/未同步" from ever looking unresolved.
_CN_NEGATED_MERGE_RE = re.compile(
    r"(?:没有|并未|还未|还没|暂未|尚未|未|待|等待|计划|准备|即将|预计|打算|拟|不|非)"
    r"(?!推送|发布|同步|上传|部署|外部|远端|阻断|影响|改变|动|含|变|改|误)"
    r"[^\n]*?(?:快进合入|合入本地|本地快进合入|合入\s*`?main|合入主线|合入|关闭|结束)"
)
# Cross-clause English negation/pending: the prefix may be separated from the
# merge verb by other words on the same line.
_EN_NEGATED_MERGE_RE = re.compile(
    r"\b(?:not|never|no|without|pending|planned|awaiting|to\s+be|ready\s+for)\b"
    r"[^\n]*?\b(?:merged|closed|ff|fast[- ]?forward)\b"
)
_ZERO_BLOCKER_RE = re.compile(r"(?:\b0|zero)[_\s-]+block(?:er|ers|ing)?\b", re.I)
_BLOCK_RE = re.compile(r"\bblock(?:ed|er|ers|ing)?\b", re.I)
_STATUS_LINE_LIMIT = 40
_STORE_RE = re.compile(r"\.(?:sqlite3?|db)$|^outbox$", re.I)
# Only an explicit leading status field counts; table rows and prose are ignored.
_STATUS_PREFIX_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:当前状态|状态|status)(?:\*\*)?\s*[:：]", re.I)
_SUPERSEDED_RE = re.compile(r"superseded_by[`*'\"]*\s*[:：]\s*(\S*)", re.I)
# REVIEW-1 Blocker-01: an explicit self-supersede declaration is a verdict even
# when it is a plain sentence rather than an _STATUS_PREFIX_RE status line.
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

def _classify_evidence_class(path: Path, entry_id: str, is_worktree: bool,
                             linked_request_id: str | None = None,
                             *, store: bool | None = None, allow_unlinked: bool = False,
                             allowed_classes: tuple = ()) -> str:
    """Store detection walks only when `store` is unknown; a traversal error fails closed."""
    failed = []
    if store is None:
        # Always prefix so a shallow root can be walked into >MAX_PATH descendants;
        # use the prefixed path for both the dir check and the walk (same as `_stats`).
        scan_path = Path(_win_long_path(path, always_prefix=True))
        if scan_path.is_symlink() or not scan_path.is_dir():
            store = bool(_STORE_RE.search(path.name))
        else:
            store = any(_STORE_RE.search(name) for _base, dirs, names in os.walk(
                scan_path, followlinks=False, onerror=failed.append)
                for name in (*dirs, *names))
    if failed:
        # A traversal error wins over any store hit: fail closed before reclaimability.
        return "unknown"
    if store:
        if (linked_request_id is None and allow_unlinked
                and "legacy_unlinked_store" in allowed_classes):
            return "legacy_unlinked_store"
        return "persistent_store"
    if is_worktree:
        return "merged_worktree"
    if any(hint in name for name in entry_id.lower().split("/") for hint in ("log", "probe")):
        return "diagnostic_log"
    if linked_request_id is None:
        return "scratch_runtime" if allow_unlinked else "unknown"
    return "scratch_runtime"

def _superseded_marker(lines) -> bool:
    """An explicit `superseded_by` key or a status line's 被替代 never turns terminal.

    Prose such as `首轮被替代回执原件` in a non-status bullet is historical narration,
    not a supersede verdict, so only status lines may carry 被替代/superseded. An
    explicit self-declaration ("本请求已被替代") is a verdict wherever it appears.
    """
    for line in lines[:_STATUS_LINE_LIMIT]:
        found = _SUPERSEDED_RE.search(line)
        if found and found.group(1).strip("*`'\"").lower() not in _EMPTY_SUPERSEDED:
            return True
        if _STATUS_PREFIX_RE.match(line) and any(
                hint in line.lower() for hint in ("被替代", "superseded")):
            return True
        if _SELF_SUPERSEDED_RE.search(line):
            return True
    return False

def _has_unresolved_marker(lowered: str) -> bool:
    """Negations and real blockers stay unresolved; `0 Blocker` does not block closure."""
    if any(marker in lowered for marker in _UNRESOLVED_MARKERS):
        return True
    if _CN_NEGATED_MERGE_RE.search(lowered) or _EN_NEGATED_MERGE_RE.search(lowered):
        return True
    cleaned = _ZERO_BLOCKER_RE.sub("", lowered)
    return _BLOCK_RE.search(cleaned) is not None

def _file_mtime(path: Path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _request_terminal(project_root: Path, request_id: str | None):
    """A present `result.json` is authoritative: any defect is non-terminal, never `result.md`."""
    if request_id is None:
        return None, None
    base = project_root / "coordination" / "requests" / request_id
    json_path, md_path, result_md = base / "result.json", base / "result.md", False
    if json_path.exists():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = None
        if (not isinstance(data, Mapping) or data.get("request_id") != request_id
                or data.get("superseded_by") or "status" not in data or "terminal_at" not in data):
            return False, None
        status, stamp = str(data["status"]), data["terminal_at"]
    else:
        try:
            lines = md_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError: return None, None
        result_md = True
        if _superseded_marker(lines[:_STATUS_LINE_LIMIT]): return False, None
        found = [line for line in lines[:_STATUS_LINE_LIMIT] if _STATUS_PREFIX_RE.match(line)]
        if not found: return None, None
        lowered = [line.lower() for line in found]
        verdicts = {_TERMINAL_RE.search(line) is not None for line in lowered}
        if verdicts != {True} or any(_has_unresolved_marker(line) for line in lowered):
            return False, None
        status = stamp = found[0]
    lowered = status.lower()
    if _has_unresolved_marker(lowered) or not _TERMINAL_RE.search(lowered):
        return False, None
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool): return True, float(stamp)
    match = _TS_RE.search(str(stamp or ""))
    if match is None: return True, _file_mtime(md_path) if result_md else None
    iso = f"{match.group(1)}T{match.group(2) or '00:00:00'}{match.group(3) or '+00:00'}"
    try:
        return True, datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError: return True, _file_mtime(md_path) if result_md else None

def _git(cwd: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_GIT_TIMEOUT_SEC)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None

def _git_facts(project_root: Path, path: Path, base_ref: str) -> dict:
    head = _git(path, "rev-parse", "HEAD")
    status = _git(path, "--no-optional-locks", "status", "--porcelain")
    count = _git(project_root, "rev-list", "--count", f"{base_ref}..{head.strip()}") if head and head.strip() else None
    if head is None or status is None or count is None or not count.strip().isdigit():
        return {**_EMPTY_FACTS, "git_inspect_ok": False}
    stamp = (_git(path, "log", "-1", "--format=%ct") or "").strip()
    return {"git_inspect_ok": True, "head_commit_ts": float(stamp) if stamp.isdigit() else None,
            "dirty_count": sum(1 for line in status.splitlines() if line.strip()),
            "unmerged_commits": int(count.strip()), "worktree_head": head.strip(),
            "fingerprint_body": "\x1f".join(
                (head.strip(), _git(path, "rev-parse", "HEAD^{tree}") or "", status))}

def _path_under(path: Path, parent: Path) -> bool:
    """Resolved containment including equality; an unresolvable path fails closed."""
    try:
        resolved = path.resolve()
        return resolved == parent or parent in resolved.parents
    except OSError:
        return True

def discover_external_worktrees(project_root: Path, *, base_ref: str = "HEAD") -> list[dict]:
    """Read-only inventory of registered worktrees outside the project's runtime tree.

    These are reported for resume/cleanup guidance only; they are never merged into
    `entries` or `gc_candidates`, so `gc apply` stays confined to coordination/.runtime.
    """
    root = Path(project_root).resolve()
    listing = _git(root, "--no-optional-locks", "worktree", "list", "--porcelain")
    if listing is None:
        return []
    runtime_wt = (root / "coordination" / ".runtime" / "worktrees").resolve()
    found, stanza = [], {}
    for raw in (*listing.splitlines(), ""):
        line = raw.strip()
        if not line:
            if stanza.get("worktree"):
                found.append(stanza)
            stanza = {}
            continue
        key, _, value = line.partition(" ")
        if key in ("worktree", "HEAD", "branch", "detached", "prunable"):
            stanza[key] = value.strip()
    result = []
    for item in found:
        wt_path = Path(item["worktree"])
        if wt_path.resolve() == root or _path_under(wt_path, runtime_wt):
            continue
        row = {"path": str(wt_path), "head": item.get("HEAD"),
               "branch": item.get("branch"), "detached": "detached" in item,
               "prunable": "prunable" in item}
        if not wt_path.exists():
            row.update(lifecycle_state="missing_prunable",
                       resume_hint="prune_missing_worktree",
                       cleanup_command="git worktree prune")
        else:
            facts = _git_facts(root, wt_path, base_ref)
            if not facts["git_inspect_ok"]:
                row.update(lifecycle_state="unknown_protected",
                           resume_hint="reconcile_unknown_state")
            elif facts["dirty_count"] > 0 or facts["unmerged_commits"] > 0:
                row.update(lifecycle_state="resumable_dirty_or_unmerged",
                           resume_hint="resume_dirty_worktree")
            else:
                row.update(lifecycle_state="reclaimable_clean_worktree", resume_hint=None,
                           cleanup_command=f'git worktree remove "{wt_path}"')
        result.append(row)
    return result

def compute_entry_fingerprint(project_root: Path, entry_id: str, path: Path, *,
                              is_worktree: bool, head_sha: str | None = None,
                              max_hash_files: int = _MAX_HASH_FILES) -> str | None:
    """Content-level fingerprint; `None` when the hash cap blocks a full binding."""
    path = Path(path)
    if is_worktree:
        body = "\x1f".join((head_sha or "", _git(path, "rev-parse", "HEAD^{tree}") or "",
                            _git(path, "--no-optional-locks", "status", "--porcelain") or ""))
    else:
        body = _stats(path, max_hash_files=max_hash_files).get("content_sha256")
    if body is None: return None
    return hashlib.sha256(
        f"{Path(project_root).resolve()}\x1f{entry_id}\x1f{body}".encode("utf-8")).hexdigest()

def _build_entry(project_root: Path, path: Path, entry_id: str, request_ids: set,
                 policy: Mapping, base_ref: str, requests_readable: bool,
                 max_hash_files: int, measure: tuple[int, int] | None = None,
                 store: bool | None = None) -> dict:
    """Deep entry, or a bounded fast one when `measure` is `(file_count, size_bytes)`."""
    linked = next((part for part in reversed(entry_id.split("/")) if part in request_ids), None)
    kind = ("worktree" if entry_id.startswith("worktrees/") else
            "runtime_dir" if path.is_dir() and not path.is_symlink() else "runtime_file")
    is_worktree = not path.is_symlink() and (kind == "worktree" or (path / ".git").exists())
    if measure is None:
        stats = _stats(path, content=not is_worktree, max_hash_files=max_hash_files)
        facts = (_git_facts(project_root, path, base_ref) if is_worktree else dict(_EMPTY_FACTS))
    else:
        stats = {"size_bytes": measure[1], "file_count": measure[0], "mtime_ns": 0, "content_sha256": None}
        facts = {**_EMPTY_FACTS, "git_inspect_ok": None}
    terminal, terminal_ts = _request_terminal(project_root, linked)
    if linked is None and policy["allow_unlinked_runtime_dirs"] is True:
        mtime_ts = stats["mtime_ns"] / 1e9
        terminal_ts = (max(mtime_ts, facts["head_commit_ts"] or 0.0)
                       if is_worktree else mtime_ts)
    body = facts["fingerprint_body"] if is_worktree else stats["content_sha256"]
    entry = {"entry_id": entry_id, "rel_path": path.relative_to(project_root).as_posix(),
             "kind": kind, **stats, "last_modified_ts": stats["mtime_ns"] / 1e9,
             "linked_request_id": linked, "request_terminal": terminal, **facts,
             "is_symlink": path.is_symlink(), "is_worktree": is_worktree,
             "hold_active": _hold_active(entry_id, path, policy),
             "lock_active": _lock_active(path, path.is_symlink()), "terminal_ts": terminal_ts,
             "fingerprint_capped": measure is None and not is_worktree and body is None,
             "evidence_class": _classify_evidence_class(
                 path, entry_id, is_worktree, linked, store=store,
                 allow_unlinked=policy["allow_unlinked_runtime_dirs"] is True,
                 allowed_classes=policy["allowed_evidence_classes"])}
    if measure is not None and is_worktree:
        # A bounded fast scan cannot inspect git; the entry stays protected, never guessed.
        entry["lifecycle_state"], entry["state_reason"] = (
            "unknown_protected", "git_inspection_skipped_fast_mode")
    else:
        entry["lifecycle_state"], entry["state_reason"] = _classify(
            entry, policy, requests_readable)
    entry["target_fingerprint"] = (None if body is None else hashlib.sha256(
        f"{project_root}\x1f{entry_id}\x1f{body}".encode("utf-8")).hexdigest())
    return entry

def _classify(entry: Mapping, policy: Mapping, requests_readable: bool) -> tuple[str, str]:
    """First matching objective fact wins; the fallthrough is `reclaimable_terminal`."""
    checks = (
        (not requests_readable, "unknown_protected", "requests_dir_unreadable"),
        (entry["is_symlink"], "unknown_protected", "symlink_not_followed"),
        (entry["hold_active"], "protected_by_policy_or_hold", "hold_active"),
        (entry["entry_id"].split("/")[0] in policy["protected_subdirs"],
         "protected_by_policy_or_hold", "protected_subdir"),
        # B-01: an unverifiable fingerprint is `unknown_protected`, ahead of class policy.
        (entry["fingerprint_capped"], "unknown_protected", "fingerprint_cap_exceeded"),
        (entry["evidence_class"] not in policy["allowed_evidence_classes"],
         "protected_by_policy_or_hold", "evidence_class_not_reclaimable"),
        (entry["lock_active"] == "unknown", "unknown_protected", "lock_state_unknown"),
        (entry["lock_active"] is True, "active_in_flight", "live_lock_or_pid"),
        (entry["is_worktree"] and entry["git_inspect_ok"] is False,
         "unknown_protected", "git_inspection_failed"),
        (entry["is_worktree"] and (entry["dirty_count"] or entry["unmerged_commits"]),
         "resumable_dirty_or_unmerged", "dirty_or_unmerged"),
        (entry["linked_request_id"] and entry["request_terminal"] is not True,
         "resumable_open_request", "open_request"),
        (entry["linked_request_id"] is None and policy["allow_unlinked_runtime_dirs"] is not True,
         "unknown_protected", "unclassified_unlinked_entry"),
        (entry["is_worktree"] and not policy["allow_worktree_prune"],
         "protected_by_policy_or_hold", "worktree_prune_disabled"),
    )
    return next(((state, reason) for hit, state, reason in checks if hit),
                ("reclaimable_terminal", "terminal_or_orphan"))

def _runtime_health(entries, candidates, resumable_count, norm: Mapping) -> dict:
    """Aggregate real per-entry metrics; one definition shared by deep and fast scans."""
    total_bytes, total_files = (sum(e[key] for e in entries) for key in ("size_bytes", "file_count"))
    over_size = total_bytes > norm["max_runtime_mb"] * 1048576
    over_files = total_files > norm["max_runtime_files"]
    return {"total_bytes": total_bytes, "total_files": total_files,
            "reclaimable_bytes": sum(entry["size_bytes"] for entry in candidates),
            "reclaimable_count": len(candidates), "resumable_count": resumable_count,
            "exceeds_size_limit": over_size, "exceeds_file_limit": over_files,
            "bloat_warning": over_size or over_files or bool(candidates)}

def _classify_all(entries, norm: Mapping, scanned_at: float):
    """One eligibility pass per entry, then the three projections both scans consume."""
    for entry in entries:
        entry["gc_eligible"], entry["gc_reason"] = evaluate_gc_eligibility(
            entry, None, scanned_at, normalized_policy=norm)
    return ([{**entry, "resume_hint": _STATE_HINTS[entry["lifecycle_state"]]}
             for entry in entries if entry["lifecycle_state"] in _STATE_HINTS],
            [dict(entry) for entry in entries if entry["gc_eligible"]],
            [{**entry, "block_reason": entry["gc_reason"]}
             for entry in entries if not entry["gc_eligible"]])

def scan_runtime_lifecycle(project_root: Path, *, policy: Mapping | None = None,
                           now_ts: float | None = None, base_ref: str = "HEAD",
                           max_hash_files: int = _MAX_HASH_FILES) -> dict:
    root = Path(project_root).resolve()
    norm = normalize_runtime_gc_policy(policy)
    scanned_at = time.time() if now_ts is None else float(now_ts)
    request_ids, requests_readable = _request_ids(root)
    errors = []
    entries = [_build_entry(root, path, entry_id, request_ids, norm, base_ref,
                            requests_readable, max_hash_files)
               for entry_id, path in _iter_entries(root / "coordination" / ".runtime", errors)]
    external = discover_external_worktrees(root, base_ref=base_ref)
    if errors:
        # A complete scan that could not read every entry reports `None`, never zeros.
        return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": str(root),
                "scanned_at": scanned_at, "policy": norm, "resumable_items": [],
                "gc_candidates": [], "protected_items": [], "entries": entries,
                "external_worktrees": external,
                "runtime_health": {**_unknown_health(entries, None, "unknown_read_error"),
                                   "fast_mode": False, "deep_scan_skipped": False}}
    resumable, candidates, protected = _classify_all(entries, norm, scanned_at)
    health = {**_runtime_health(entries, candidates, len(resumable), norm),
              "protected_count": len(protected), "fast_mode": False,
              "metrics_status": "complete"}
    return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": str(root), "scanned_at": scanned_at,
            "policy": norm, "runtime_health": health, "resumable_items": resumable,
            "gc_candidates": candidates, "protected_items": protected, "entries": entries,
            "external_worktrees": external}

def _unknown_health(entries, bound: int | None, status: str) -> dict:
    """`None` metrics, never fabricated zeros, for a budget overrun or a read error."""
    return {"top_level_entry_count": len(entries), "file_budget": bound,
            "total_bytes": None, "total_files": None, "reclaimable_bytes": None,
            "reclaimable_count": None, "resumable_count": None, "fast_mode": True,
            "deep_scan_skipped": True, "bloat_warning": True, "metrics_status": status}

def _measure_entry(path: Path, budget: list[int], cap: int | None = None):
    """`(files, size, store, failed, capped)`; visits spend one shared-budget unit.

    With `cap`, one extra child is drawn so an over-cap directory is detectable while
    the loop over remaining top-level siblings continues (anti-starvation).
    """
    scan_path = Path(_win_long_path(path, always_prefix=True))
    files, size, pending, store = 0, 0, [scan_path], bool(_STORE_RE.search(path.name))
    visits = 0
    while pending:
        budget[0] -= 1
        if budget[0] < 0:
            return files, size, store, False, False
        visits += 1
        if cap is not None and visits > cap:
            return files, size, store, False, True
        node = pending.pop()
        try:
            is_dir = node.is_dir()
            store = store or bool(_STORE_RE.search(node.name))
            if not is_dir:
                files, size = files + 1, size + node.lstat().st_size
            elif not node.is_symlink():
                children = budget if cap is None else [cap - visits + 1]
                pending.extend(sorted(_take(node, children), key=lambda item: item.name))
        except OSError:
            return files, size, store, True, False
    return files, size, store, False, False

def _fast_scan(root: Path, norm: Mapping, budget: int):
    """Shared top budget plus a per-entry cap; returns `(entries, status, over_budget, skipped)`.

    A single over-cap directory no longer aborts the sibling walk: it is recorded as
    protected/unknown and `over_budget` keeps the aggregate metrics fail-closed.
    Protected subtrees are measured against a private ceiling so they cannot spend
    the shared fast budget or starve siblings; one over that ceiling becomes a
    minimal marker whose bytes stay `None` rather than a fabricated zero.
    """
    request_ids, readable, errors = *_request_ids(root), []
    entries, remaining, skipped = [], [budget], []
    entry_cap = max(1, budget // 4) if budget >= 8 else None
    over_budget = False
    for entry_id, path in _iter_entries(root / "coordination" / ".runtime", errors, remaining):
        protected = entry_id.split("/")[0] in norm["protected_subdirs"]
        local = [entry_cap + 1] if entry_cap is not None else [budget + 1]
        files, size, store, failed, capped = _measure_entry(
            path, local if protected else remaining, entry_cap)
        if failed:
            return entries, "unknown_read_error", over_budget, skipped
        if protected and (capped or local[0] < 0):
            entry = _build_entry(root, path, entry_id, request_ids, norm, "HEAD",
                                 readable, _MAX_HASH_FILES, measure=(0, 0), store=False)
            entry.update(lifecycle_state="protected_by_policy_or_hold",
                         state_reason="protected_subdir", size_bytes=None, file_count=None,
                         fast_scan_skipped=True)
            skipped.append(entry_id)
            entries.append(entry)
            continue
        if not protected and remaining[0] < 0:
            # Global budget spent: return before recording a half-measured entry.
            return entries, "unknown_budget_exceeded", over_budget, skipped
        if capped:
            # Per-entry cap only; keep walking siblings so resumables survive.
            over_budget = True
        entry = _build_entry(root, path, entry_id, request_ids, norm, "HEAD",
                             readable, _MAX_HASH_FILES, measure=(files, size), store=store)
        if capped:
            entry["lifecycle_state"], entry["state_reason"] = (
                ("protected_by_policy_or_hold", "protected_subdir") if protected
                else ("unknown_protected", "fast_budget_exceeded"))
        entries.append(entry)
    if remaining[0] < 0 or over_budget:
        return entries, "unknown_budget_exceeded", over_budget, skipped
    return ((entries, "unknown_read_error", over_budget, skipped) if errors
            else (entries, None, False, skipped))

def _fast_complete_health(entries, eligible, resumable, protected, skipped,
                          bound: int, norm: Mapping) -> dict:
    """Unified complete fast health; protected bloat never warns on non-protected data.

    Bloat is judged strictly on non-protected entries whether or not a protected tree
    was skipped. Skipped protected trees keep `None` totals (never fabricated zeros);
    a scan with no skipped tree publishes the real totals.
    """
    non_protected = [
        entry for entry in entries
        if entry.get("size_bytes") is not None
        and entry["entry_id"].split("/")[0] not in norm["protected_subdirs"]
        and entry.get("lifecycle_state") != "protected_by_policy_or_hold"
    ]
    non_protected_bytes = sum(entry["size_bytes"] for entry in non_protected)
    non_protected_files = sum(entry["file_count"] for entry in non_protected)
    over_size = non_protected_bytes > norm["max_runtime_mb"] * 1024 * 1024
    over_files = non_protected_files > norm["max_runtime_files"]
    if skipped:
        total_bytes, total_files = None, None
        deep_scan_skipped = True
        metrics_status = "complete_excluding_protected"
        protected_subdirs_skipped = sorted(skipped)
    else:
        total_bytes = sum(entry["size_bytes"] for entry in entries)
        total_files = sum(entry["file_count"] for entry in entries)
        deep_scan_skipped = False
        metrics_status = "complete"
        protected_subdirs_skipped = []
    return {
        "top_level_entry_count": len(entries), "file_budget": bound,
        "total_bytes": total_bytes, "total_files": total_files,
        "non_protected_bytes": non_protected_bytes,
        "non_protected_files": non_protected_files,
        "reclaimable_bytes": sum(entry["size_bytes"] for entry in eligible
                                 if entry.get("size_bytes") is not None),
        "reclaimable_count": len(eligible), "resumable_count": len(resumable),
        "protected_count": len(protected),
        "exceeds_size_limit": over_size, "exceeds_file_limit": over_files,
        "bloat_warning": over_size or over_files or bool(eligible),
        "fast_mode": True, "deep_scan_skipped": deep_scan_skipped,
        "metrics_status": metrics_status,
        "protected_subdirs_skipped": protected_subdirs_skipped,
    }

def summarize_runtime_lifecycle(project_root: Path, *, policy: Mapping | None = None,
                                max_resumable_preview: int = 10, fast_mode: bool = True,
                                fast_file_budget: int = _FAST_FILE_BUDGET) -> dict:
    """Bounded summary; fast mode really scans up to `fast_file_budget` visited nodes.

    `metrics_status` is ``complete`` with real totals, or ``unknown_budget_exceeded`` /
    ``unknown_read_error`` with ``None`` metrics and ``bloat_warning`` set; never zeros.
    """
    root, now = Path(project_root).resolve(), time.time()
    limit = max(0, int(max_resumable_preview))
    if fast_mode:
        norm, bound = normalize_runtime_gc_policy(policy), max(1, int(fast_file_budget))
        entries, status, over_budget, skipped = _fast_scan(root, norm, bound)
        resumable, truncated = [], False
        if status:
            health = _unknown_health(entries, bound, status)
            if over_budget:
                resumable, _, _ = _classify_all(entries, norm, now)
                truncated = True
        else:
            resumable, eligible, protected = _classify_all(entries, norm, now)
            health = _fast_complete_health(
                entries, eligible, resumable, protected, skipped, bound, norm)
            truncated = len(resumable) > limit
        items = resumable[:limit]
        preview = [{key: item.get(key) for key in _PREVIEW_FIELDS} for item in items]
        return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": str(root), "scanned_at": now,
                "policy": norm, "runtime_health": health, "resumable_items": items,
                "resumable_preview": preview, "resumable_truncated": truncated}
    scan = scan_runtime_lifecycle(root, policy=policy)
    items, limit = scan["resumable_items"], max(0, int(max_resumable_preview))
    preview = [{key: item.get(key) for key in _PREVIEW_FIELDS} for item in items[:limit]]
    return {"schema": RUNTIME_LIFECYCLE_SCHEMA, "project_root": scan["project_root"],
            "scanned_at": scan["scanned_at"], "runtime_health": scan["runtime_health"],
            "resumable_preview": preview, "resumable_truncated": len(items) > limit}
