"""Content-addressed MCP packages and a per-installation atomic activation record."""
from __future__ import annotations

import base64
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import time

from synodx import PACKAGE_ROOT
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, win_long_path
from synodx.storage.ledgers.store_locked_json import atomic_write_json, canonical_digest, locked_file

STATE_SCHEMA = "synodx-mcp-release/1"


class ReleaseError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise ReleaseError(code)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def release_home():
    # Never derive executable locations from a caller's project or config.
    install = os.path.normcase(str(PACKAGE_ROOT.resolve()))
    root = Path.home() / ".synodx" / "mcp-releases" / _sha(install.encode())[:24]
    root = Path(win_long_path(root, always_prefix=True))
    reject_reparse_chain(root)
    return root


def _package_member(name):
    parts = PurePosixPath(name).parts
    _require(parts and parts[0] == "synodx" and PurePosixPath(name).as_posix() == name
             and not any(part in ("", ".", "..") or ":" in part or "\\" in part for part in parts),
             "invalid_package_member")
    return (name.endswith(".py") or name == "synodx/interfaces/governance/supervisor-agent.md"
            or name.startswith("synodx/dashboard_static/"))


def _git(root, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    result = subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                            input=data, capture_output=True, env=env, timeout=30)
    _require(result.returncode == 0, "mcp_source_unavailable")
    return result.stdout


def _git_package(root):
    # Read one commit, even if another terminal checks out a different revision.
    commit = _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
    listing = _git(root, "ls-tree", "-rz", commit, "--", "synodx")
    files = []
    for record in listing.split(b"\0"):
        if not record:
            continue
        header, raw_name = record.split(b"\t", 1)
        mode, kind, oid = header.split()
        _require(mode in (b"100644", b"100755") and kind == b"blob", "invalid_package_member")
        name = raw_name.decode("utf8")
        if _package_member(name):
            files.append((name, oid))
    raw = _git(root, "cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid in files))
    offset = 0
    contents = {}
    for name, expected in files:
        end = raw.index(b"\n", offset)
        oid, kind, length = raw[offset:end].split()
        _require(kind == b"blob" and oid == expected, "invalid_source_object")
        offset = end + 1
        size = int(length)
        contents[name] = raw[offset:offset + size]
        offset += size
        _require(raw[offset:offset + 1] == b"\n", "invalid_source_object")
        offset += 1
    return contents, "git:" + commit


def _wheel_package(root):
    dist = metadata.distribution("synodx")
    _require(Path(dist.locate_file("synodx")).resolve() == PACKAGE_ROOT.resolve(), "untrusted_install")
    contents = {}
    for entry in dist.files or ():
        name = entry.as_posix()
        if not name.startswith("synodx/") or not _package_member(name):
            continue
        target = Path(win_long_path(root / name))
        reject_reparse_chain(target)
        data = target.read_bytes()
        checksum = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        _require(entry.hash and entry.hash.mode == "sha256" and entry.hash.value == checksum
                 and entry.size == len(data), "invalid_wheel_record")
        contents[name] = data
    return contents, "wheel:" + dist.version


def _identity(digests):
    _require("synodx/__init__.py" in digests and "synodx/interfaces/remote/mcp_worker.py" in digests,
             "mcp_package_incomplete")
    storage = {name: value for name, value in digests.items() if name.startswith("synodx/storage/")}
    _require(storage, "mcp_package_incomplete")
    return canonical_digest(digests), canonical_digest(storage)


def _materialized(root):
    reject_reparse_chain(root)
    digests = {}
    for parent, dirs, files in os.walk(root, onerror=_walk_error):
        for name in dirs:
            _require(not is_reparse_point(Path(parent) / name), "invalid_release_link")
        for name in files:
            path = Path(parent) / name
            info = path.lstat()
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                     and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                     "invalid_release_file")
            digests[path.relative_to(root).as_posix()] = _sha(path.read_bytes())
    return _identity(digests)


def _walk_error(exc):
    raise ReleaseError("release_unreadable") from exc


def checked_path(home, version):
    _require(isinstance(version, str) and re.fullmatch("[a-f0-9]{64}", version), "invalid_release_id")
    path = home / version
    _require(_materialized(path)[0] == version, "mcp_release_corrupt")
    return path


def _install_directory(stage, path):
    """Transient Windows sharing failures occur before any candidate code runs."""
    for delay in (0.01, 0.02, 0.04, 0.08, 0.16, None):
        try:
            stage.rename(path)
            return
        except OSError as exc:
            if path.is_dir():
                # A concurrent publisher may have installed the same bytes. Caller rehashes them.
                return
            if not isinstance(exc, PermissionError):
                raise ReleaseError("mcp_stage_failed") from exc
            if delay is None:
                raise ReleaseError("mcp_stage_locked") from exc
            time.sleep(delay)


def _candidate(home, source):
    root = PACKAGE_ROOT.parent
    if source is not None:
        version = source["release_id"]
        origin = source["origin"]
        path = home / version
        actual, storage = _materialized(path)
        _require(actual == version, "mcp_release_corrupt")
    else:
        contents, origin = _git_package(root) if (root / ".git").exists() else _wheel_package(root)
        version, storage = _identity({name: _sha(data) for name, data in contents.items()})
        path = home / version
        if not path.exists():
            with tempfile.TemporaryDirectory(dir=home, prefix=".stage-") as tmp:
                stage = Path(tmp) / "package"
                for name, data in contents.items():
                    target = stage / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as out:
                        out.write(data)
                _require(_materialized(stage)[0] == version, "mcp_snapshot_mismatch")
                _install_directory(stage, path)
        checked_path(home, version)
    from synodx.interfaces.remote.mcp_worker import invoke

    surface = invoke(path, {"preflight": True}, timeout=30)
    contract = canonical_digest({"surface": surface, "storage": storage})
    return {"release_id": version, "origin": origin, "contract": contract}


def _read(home):
    pointer = home / "active.json"
    reject_reparse_chain(pointer)
    try:
        data = json.loads(pointer.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ReleaseError("mcp_pointer_invalid") from exc
    _require(isinstance(data, dict) and data.get("schema") == STATE_SCHEMA
             and type(data.get("generation")) is int and data["generation"] > 0
             and data.get("digest") == canonical_digest({k: v for k, v in data.items() if k != "digest"}),
             "mcp_pointer_invalid")
    for key in ("current", "previous"):
        entry = data.get(key)
        if key == "previous" and entry is None:
            continue
        _require(isinstance(entry, dict) and isinstance(entry.get("origin"), str)
                 and all(isinstance(entry.get(k), str) and re.fullmatch("[a-f0-9]{64}", entry[k])
                         for k in ("contract", "release_id")), "mcp_pointer_invalid")
    return data


def _describe(state):
    if not state:
        return {"ok": True, "generation": 0, "release_id": None}
    return {"ok": True, "generation": state["generation"], **state["current"],
            "previous_release_id": (state.get("previous") or {}).get("release_id")}


def _activate(home, old, candidate):
    with locked_file(home / "active.json", timeout_sec=5,
                     lock_error_factory=lambda: ReleaseError("mcp_release_busy")):
        _require(old == _read(home), "mcp_generation_changed")
        current = old["current"] if old else None
        if current:
            _require(current["contract"] == candidate["contract"], "mcp_incompatible_release")
            if current["release_id"] == candidate["release_id"]:
                return old
        payload = {"schema": STATE_SCHEMA, "generation": (old["generation"] if old else 0) + 1,
                   "current": candidate, "previous": current}
        payload["digest"] = canonical_digest(payload)
        if old is None:
            # A missing pointer after initialization needs an explicit operator recovery.
            with (home / "initialized").open("ab"):
                pass
        atomic_write_json(home / "active.json", payload)
        return payload


def manage_release(action, expected):
    home = release_home()
    state = _read(home)
    if action == "status":
        if state:
            checked_path(home, state["current"]["release_id"])
        return _describe(state)
    _require(action in ("publish", "rollback"), "invalid_release_action")
    _require(type(expected) is int and expected == (state["generation"] if state else 0),
             "mcp_generation_changed")
    prior = None
    if action == "rollback":
        _require(state and state.get("previous"), "mcp_no_previous_release")
        prior = state["previous"]
    home.mkdir(parents=True, exist_ok=True)
    candidate = _candidate(home, prior)
    return _describe(_activate(home, state, candidate))


def pin_release(home, *, bootstrap=False):
    state = _read(home)
    if state is None and bootstrap and (home / "initialized").exists():
        with locked_file(home / "active.json", timeout_sec=5,
                         lock_error_factory=lambda: ReleaseError("mcp_release_busy")):
            state = _read(home)
            _require(state, "mcp_no_active_release")
    if state is None and bootstrap:
        home.mkdir(parents=True, exist_ok=True)
        try:
            state = _activate(home, None, _candidate(home, None))
        except ReleaseError as error:
            if error.code != "mcp_generation_changed":
                raise
            state = _read(home)
    _require(state, "mcp_no_active_release")
    return _describe(state)
