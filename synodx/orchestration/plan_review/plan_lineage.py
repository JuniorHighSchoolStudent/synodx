"""Fail-closed Git lineage verification from a parent anchor to the current HEAD."""

from __future__ import annotations

from synodx.runtime.execution.process_env_policy import runtime_timeout
import hashlib
import os
import re
import stat
import subprocess
import unicodedata
from collections.abc import Mapping
from pathlib import Path

INHERITANCE_CRITERION = "synodx:parent-scope/disjoint-linear-v1"
_OID_RE = re.compile(r"[0-9a-f]{40}")
_OID_BYTES_RE = re.compile(rb"[0-9a-f]{40}")
_MODE_RE = re.compile(r"[0-7]{6}")
_MAX_COMMITS = 256
_REGULAR_MODES = frozenset({"100644", "100755"})
_MODE_ERRORS = {"120000": "symlink_mode_forbidden", "160000": "gitlink_mode_forbidden", "040000": "directory_not_allowed"}
_ZERO_OID = "0" * 40
_FORBIDDEN_PATH_CHARS = frozenset("*?[]{}:")
_RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)})
_ENV_POP_KEYS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_EXTERNAL_DIFF", "GIT_GRAFT_FILE",
                 "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE")
_GIT_ENV_OVERRIDES = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_CONFIG_NOSYSTEM": "1",
                      "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
                      "GIT_PAGER": "cat", "GIT_LITERAL_PATHSPECS": "1"}


class _Reject(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise _Reject(code)


def _require_regular_mode(mode: str) -> None:
    _require(mode in _REGULAR_MODES, _MODE_ERRORS.get(mode, "invalid_file_mode"))


def _run_git(root: Path, args: list[str], failure: str = "git_command_failed") -> bytes:
    env = {key: value for key, value in os.environ.items() if key not in _ENV_POP_KEYS}
    env.update(_GIT_ENV_OVERRIDES)
    command = ["git", "--no-replace-objects", "-C", str(root), "-c", "core.quotepath=false", *args]
    try:
        proc = subprocess.run(command, capture_output=True, timeout=runtime_timeout("GIT_LINEAGE"), env=env, check=False)
    except subprocess.TimeoutExpired:
        raise _Reject("git_timeout") from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise _Reject("git_unavailable") from None
    if proc.returncode != 0:
        raise _Reject(failure)
    return proc.stdout


def _normalize_rel_path(raw) -> str | None:
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        return None
    if "\x00" in raw or "\\" in raw or raw.startswith("/") or raw.endswith("/"):
        return None
    if any(ch in _FORBIDDEN_PATH_CHARS or ord(ch) < 32 for ch in raw):
        return None
    for segment in raw.split("/"):
        if (not segment or segment in (".", "..") or segment != segment.strip()
                or segment.casefold() == ".git"):
            return None
        if segment.endswith(".") or segment.split(".", 1)[0].upper() in _RESERVED_NAMES:
            return None
        if unicodedata.normalize("NFC", segment) != segment:
            return None
    return raw


def _normalize_path_list(raw, *, container_code: str) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise _Reject(container_code)
    result: list[str] = []
    folded: dict[str, str] = {}
    for item in raw:
        norm = _normalize_rel_path(item)
        if norm is None:
            raise _Reject("invalid_path")
        key = norm.casefold()
        if key in folded:
            raise _Reject("duplicate_path" if folded[key] == norm else "path_case_alias")
        folded[key] = norm
        result.append(norm)
    return tuple(result)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        return os.name == "nt" and bool(getattr(os.lstat(path), "st_file_attributes", 0) & 0x400)
    except (OSError, ValueError):
        return True


def _check_fs_path(root: Path, rel: str) -> None:
    try:
        if not (root / rel).resolve(strict=False).is_relative_to(root.resolve()):
            raise _Reject("path_outside_root")
        current = root
        parts = rel.split("/")
        for index, part in enumerate(parts):
            if not (current.exists() or current.is_symlink()):
                return
            if _is_link_or_reparse(current):
                raise _Reject("path_link_or_reparse_forbidden")
            if not current.is_dir():
                raise _Reject("path_parent_not_directory")
            with os.scandir(current) as entries:
                matches = [entry for entry in entries if entry.name.casefold() == part.casefold()]
            if not matches:
                return
            if len(matches) > 1 or matches[0].name != part:
                raise _Reject("path_case_alias")
            entry_path = Path(matches[0].path)
            if _is_link_or_reparse(entry_path):
                raise _Reject("path_link_or_reparse_forbidden")
            mode = os.lstat(entry_path).st_mode
            if index == len(parts) - 1:
                if stat.S_ISDIR(mode):
                    raise _Reject("directory_not_allowed")
                if not stat.S_ISREG(mode):
                    raise _Reject("invalid_path_type")
                return
            if not stat.S_ISDIR(mode):
                raise _Reject("path_parent_not_directory")
            current = entry_path
    except (OSError, ValueError):
        raise _Reject("path_unavailable") from None


def _read_commit(root: Path, sha: str) -> dict:
    raw = _run_git(root, ["cat-file", "commit", sha], "commit_unparseable")
    if hashlib.sha1(f"commit {len(raw)}\0".encode("ascii") + raw).hexdigest() != sha:
        raise _Reject("commit_unparseable")
    head, separator, _body = raw.partition(b"\n\n")
    if not separator:
        raise _Reject("commit_unparseable")
    tree = None
    parents: list[str] = []
    for line in head.split(b"\n"):
        if line.startswith(b" "):
            continue
        if line.startswith(b"tree "):
            value = line[5:]
            if tree is not None or not _OID_BYTES_RE.fullmatch(value):
                raise _Reject("commit_unparseable")
            tree = value.decode("ascii")
        elif line.startswith(b"parent "):
            value = line[7:]
            if not _OID_BYTES_RE.fullmatch(value):
                raise _Reject("commit_unparseable")
            parents.append(value.decode("ascii"))
        elif b" " not in line:
            raise _Reject("commit_unparseable")
    if tree is None:
        raise _Reject("commit_unparseable")
    return {"tree": tree, "parents": parents}


def _resolve_commit(root: Path, revision: str, failure: str) -> str:
    raw = _run_git(root, ["rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"], failure)
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise _Reject(failure) from None
    if not _OID_RE.fullmatch(value):
        raise _Reject(failure)
    return value


def _check_repository(root: Path) -> None:
    raw = _run_git(root, ["rev-parse", "--show-toplevel"], "not_a_git_repository")
    try:
        top = Path(raw.decode("utf-8").strip()).resolve()
    except (OSError, UnicodeDecodeError, ValueError):
        raise _Reject("git_output_unparseable") from None
    if top != root.resolve():
        raise _Reject("root_not_repository_toplevel")
    for key, code in (("GIT_GRAFT_FILE", "grafts_forbidden"), ("GIT_SHALLOW_FILE", "shallow_history_forbidden")):
        env_path = os.environ.get(key)
        _require(not env_path or not os.path.lexists(env_path), code)
    for git_path, code in (("info/grafts", "grafts_forbidden"), ("shallow", "shallow_history_forbidden")):
        out = _run_git(root, ["rev-parse", "--git-path", git_path], "git_repository_unavailable")
        try:
            path = Path(out.decode("utf-8").strip())
        except (UnicodeDecodeError, ValueError):
            raise _Reject("git_output_unparseable") from None
        if not path.is_absolute():
            path = root / path
        _require(not os.path.lexists(path), code)
    raw = _run_git(root, ["rev-parse", "--is-shallow-repository"], "git_repository_unavailable")
    if raw.decode("ascii", "replace").strip().lower() == "true":
        raise _Reject("shallow_history_forbidden")


def _check_tree(root: Path, commit: str, paths: tuple[str, ...]) -> None:
    args = ["ls-tree", "-z", "--full-tree", commit, "--", *paths]
    raw = _run_git(root, args, "git_tree_failed")
    if raw and not raw.endswith(b"\0"):
        raise _Reject("git_tree_unparseable")
    for entry in raw.split(b"\0")[:-1]:
        meta, sep, encoded = entry.partition(b"\t")
        if not sep:
            raise _Reject("git_tree_unparseable")
        mode, kind, oid = meta.decode("ascii").split(" ")
        if not _OID_RE.fullmatch(oid) or encoded.decode("utf-8") not in paths:
            raise _Reject("git_tree_unparseable")
        if kind == "tree":
            raise _Reject("directory_not_allowed")
        if kind == "commit":
            raise _Reject("gitlink_mode_forbidden")
        _require(kind == "blob", "git_tree_unparseable")
        _require_regular_mode(mode)


def _validate_input_paths(root: Path, base: str, head: str, paths: tuple[str, ...], write_set: tuple[str, ...]) -> None:
    scope = set(write_set)
    if not set(paths).issubset(scope):
        raise _Reject("path_outside_write_set")
    folded = {rel.casefold() for rel in scope}
    if len(folded) != len(scope):
        raise _Reject("path_case_alias")
    for rel in scope:
        if any(parent.as_posix().casefold() in folded for parent in Path(rel).parents):
            raise _Reject("path_conflict")
        _check_fs_path(root, rel)
    for commit in dict.fromkeys((base, head)):
        _check_tree(root, commit, write_set)


def _parse_raw_diff(raw: bytes) -> list[tuple[str, str, str, str, str, str]]:
    if raw == b"":
        return []
    tokens = raw.split(b"\0")
    _require(tokens[-1] == b"" and (len(tokens) - 1) % 2 == 0, "git_diff_unparseable")
    entries = []
    for index in range(0, len(tokens) - 1, 2):
        meta_token = tokens[index]
        _require(meta_token.startswith(b":"), "git_diff_unparseable")
        try:
            meta = meta_token[1:].decode("ascii")
            path = tokens[index + 1].decode("utf-8")
        except UnicodeDecodeError:
            raise _Reject("path_unparseable") from None
        parts = meta.split(" ")
        _require(len(parts) == 5, "git_diff_unparseable")
        old_mode, new_mode, old_oid, new_oid, status = parts
        _require(_MODE_RE.fullmatch(old_mode) is not None
                 and _MODE_RE.fullmatch(new_mode) is not None, "git_diff_unparseable")
        _require(_OID_RE.fullmatch(old_oid) is not None
                 and _OID_RE.fullmatch(new_oid) is not None, "git_diff_unparseable")
        entries.append((old_mode, new_mode, old_oid, new_oid, status, path))
    return entries


def _validate_mode_entry(old_mode: str, new_mode: str, old_oid: str, new_oid: str, status: str) -> None:
    for mode in (old_mode, new_mode):
        if mode != "000000":
            _require_regular_mode(mode)
    _require(status in ("A", "D", "M"), "unsupported_diff_status")
    if status == "A":
        valid = old_mode == "000000" and old_oid == _ZERO_OID and new_mode != "000000" and new_oid != _ZERO_OID
    elif status == "D":
        valid = new_mode == "000000" and new_oid == _ZERO_OID and old_mode != "000000" and old_oid != _ZERO_OID
    else:
        valid = old_mode != "000000" and new_mode != "000000" and old_oid != _ZERO_OID and new_oid != _ZERO_OID
    _require(valid, "git_diff_unparseable")
    _require(status != "M" or old_mode == new_mode, "mode_change_forbidden")


def _check_entries(
    entries, child_set: set[str], child_folded: dict[str, str], scope_set: set[str],
    scope_folded: dict[str, str], seen_folded: dict[str, str], read_only,
) -> None:
    for old_mode, new_mode, old_oid, new_oid, status, path in entries:
        _validate_mode_entry(old_mode, new_mode, old_oid, new_oid, status)
        if _normalize_rel_path(path) != path:
            raise _Reject("invalid_changed_path")
        key = path.casefold()
        for mapping in (child_folded, scope_folded, seen_folded):
            known = mapping.get(key)
            _require(known is None or known == path, "path_case_alias")
        seen_folded[key] = path
        _require(path not in child_set or read_only is True, "child_write_set_changed")
        _require(path in scope_set, "unapproved_path_changed")


def _walk_lineage(root: Path, base: str, head: str) -> list[tuple[str, str]]:
    chain: list[tuple[str, str]] = []
    seen: set[str] = set()
    current = head
    while current != base:
        _require(current not in seen, "commit_cycle")
        seen.add(current)
        _require(len(chain) < _MAX_COMMITS, "commit_limit_exceeded")
        info = _read_commit(root, current)
        parents = info["parents"]
        _require(len(parents) <= 1, "merge_commit_forbidden")
        _require(bool(parents), "base_not_ancestor")
        chain.append((current, info["tree"]))
        current = parents[0]
    chain.reverse()
    return chain


def _tree_digest(entries: list[tuple[str, str]]) -> str:
    return hashlib.sha256("".join(f"{sha} {tree}\n" for sha, tree in entries).encode("ascii")).hexdigest()


def _verify(root, anchor, paths, read_only) -> dict:
    if not isinstance(anchor, Mapping):
        raise _Reject("invalid_anchor")
    base_raw = anchor.get("base_commit")
    if not isinstance(base_raw, str) or not _OID_RE.fullmatch(base_raw):
        raise _Reject("invalid_base_commit")
    write_set = _normalize_path_list(anchor.get("write_set"), container_code="invalid_write_set")
    criteria_raw = anchor.get("acceptance_criteria")
    if not isinstance(criteria_raw, (list, tuple)) or not all(isinstance(item, str) for item in criteria_raw):
        raise _Reject("invalid_acceptance_criteria")
    child_paths = _normalize_path_list(paths, container_code="invalid_paths")
    try:
        root_path = Path(root).resolve()
    except (OSError, TypeError, ValueError):
        raise _Reject("root_unavailable") from None
    if not root_path.is_dir():
        raise _Reject("root_unavailable")
    _check_repository(root_path)
    head = _resolve_commit(root_path, "HEAD", "head_unresolved")
    if _resolve_commit(root_path, base_raw, "base_commit_unresolved") != base_raw:
        raise _Reject("base_commit_unresolved")
    base_info = _read_commit(root_path, base_raw)
    _validate_input_paths(root_path, base_raw, head, child_paths, write_set)
    if head == base_raw:
        return {
            "ok": True, "base_commit": base_raw, "execution_head": head,
            "commit_count": 0, "tree_sha256": _tree_digest([(base_raw, base_info["tree"])]),
        }
    if INHERITANCE_CRITERION not in criteria_raw:
        raise _Reject("base_commit_changed")
    chain = _walk_lineage(root_path, base_raw, head)
    child_set, scope_set = set(child_paths), set(write_set)
    child_folded = {item.casefold(): item for item in child_paths}
    scope_folded = {item.casefold(): item for item in write_set}
    seen_folded: dict[str, str] = {}
    previous = base_raw
    for commit, _tree in chain:
        raw = _run_git(root_path, [
            "diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-abbrev",
            "--no-commit-id", "--no-ext-diff", "--no-textconv", previous, commit,
        ], "git_diff_failed")
        _check_entries(
            _parse_raw_diff(raw), child_set, child_folded, scope_set,
            scope_folded, seen_folded, read_only,
        )
        previous = commit
    return {
        "ok": True, "base_commit": base_raw, "execution_head": head,
        "commit_count": len(chain),
        "tree_sha256": _tree_digest([(base_raw, base_info["tree"]), *chain]),
    }


def verify_plan_lineage(root, anchor, paths, *, read_only=False) -> dict:
    """Verify linear parent-baseline lineage and approved-scope commit changes."""
    try:
        return _verify(root, anchor, paths, read_only)
    except _Reject as rejection:
        return {"ok": False, "code": rejection.code}
    except Exception:
        return {"ok": False, "code": "verification_error"}
