"""Layer 4 workspace snapshot port & hermetic local Git launcher for trace dry-runs.

- ``WorkspaceSnapshotPort`` provides a zero-subprocess SHA-256 tree snapshot for
  ``no_subprocess_isolated_fs`` mode.
- ``HermeticLocalGitRunner`` isolates real local ``git`` commands from host system/global
  configs, hooks, credential helpers, fsmonitor daemons, and network protocols.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.io_primitives import sha256_file

_STRIPPED_GIT_ENV_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_EXTERNAL_DIFF",
)


class HermeticGitSandboxError(RuntimeError):
    """Raised when hermetic Git initialization, confinement, or execution fails."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class WorkspaceSnapshotPort:
    """Pure Python zero-subprocess workspace snapshot & rollback helper."""

    @staticmethod
    def capture(workspace_root: Path, *, exclude_prefixes: Sequence[str] = (".git", ".synodx", ".hermetic-git")) -> dict[str, str]:
        root = Path(workspace_root).resolve()
        excluded = tuple(p.strip("/") for p in exclude_prefixes if p.strip("/"))
        files: dict[str, str] = {}
        if not root.is_dir():
            return files
        for item in sorted(root.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(root).as_posix()
            if any(rel == pref or rel.startswith(pref + "/") for pref in excluded):
                continue
            files[rel] = sha256_file(item)
        return files

    @staticmethod
    def read_text_tree(workspace_root: Path, *, exclude_prefixes: Sequence[str] = (".git", ".synodx", ".hermetic-git", "coordination")) -> dict[str, str]:
        root = Path(workspace_root).resolve()
        excluded = tuple(p.strip("/") for p in exclude_prefixes if p.strip("/"))
        out: dict[str, str] = {}
        if not root.is_dir():
            return out
        for item in sorted(root.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(root).as_posix()
            if any(rel == pref or rel.startswith(pref + "/") for pref in excluded):
                continue
            out[rel] = item.read_text(encoding="utf-8")
        return out


class HermeticLocalGitRunner:
    """Run local ``git`` commands confined strictly to ``sandbox_root`` with zero host leakage."""

    def __init__(self, sandbox_root: Path) -> None:
        self.sandbox_root = Path(sandbox_root).resolve()
        self._meta_dir = self.sandbox_root / ".hermetic-git"
        self._home_dir = self._meta_dir / "home"
        self._empty_hooks = self._meta_dir / "empty-hooks"
        self._empty_config = self._meta_dir / "empty.gitconfig"
        self._home_dir.mkdir(parents=True, exist_ok=True)
        self._empty_hooks.mkdir(parents=True, exist_ok=True)
        self._empty_config.write_text("[user]\n\tname = SynodX DryRun\n\temail = dryrun@synodx.local\n", encoding="utf-8")

    def build_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        src = dict(os.environ if base_env is None else base_env)
        for key in _STRIPPED_GIT_ENV_KEYS:
            src.pop(key, None)
        src.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self._empty_config),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_OPTIONAL_LOCKS": "0",
            "HOME": str(self._home_dir),
            "USERPROFILE": str(self._home_dir),
            "XDG_CONFIG_HOME": str(self._home_dir),
        })
        return src

    def _git_prefix(self) -> list[str]:
        return [
            "git",
            "--no-optional-locks",
            "-c", f"core.hooksPath={self._empty_hooks.as_posix()}",
            "-c", "core.fsmonitor=false",
            "-c", "core.autocrlf=false",
            "-c", "credential.helper=",
            "-c", "commit.gpgsign=false",
            "-c", "tag.gpgsign=false",
            "-c", "protocol.allow=never",
        ]

    def run(self, *git_args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
        work_cwd = Path(cwd or self.sandbox_root).resolve()
        if work_cwd != self.sandbox_root and not work_cwd.is_relative_to(self.sandbox_root):
            raise HermeticGitSandboxError("hermetic_git_cwd_outside_sandbox", str(work_cwd))
        proc = subprocess.run(
            [*self._git_prefix(), *git_args],
            cwd=str(work_cwd),
            env=self.build_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        if check and proc.returncode != 0:
            raise HermeticGitSandboxError(
                "hermetic_git_command_failed",
                f"git {' '.join(git_args)} rc={proc.returncode}: {proc.stderr.strip()}",
            )
        return proc

    def init_repo_and_verify_confinement(self, repo_dir: Path) -> str:
        repo = Path(repo_dir).resolve()
        if repo != self.sandbox_root and not repo.is_relative_to(self.sandbox_root):
            raise HermeticGitSandboxError("hermetic_git_repo_outside_sandbox", str(repo))
        repo.mkdir(parents=True, exist_ok=True)
        self.run("init", "--template=", "-q", cwd=repo)
        top = Path(self.run("rev-parse", "--show-toplevel", cwd=repo).stdout.strip()).resolve()
        common_raw = self.run("rev-parse", "--git-common-dir", cwd=repo).stdout.strip()
        common = (Path(common_raw) if Path(common_raw).is_absolute() else (repo / common_raw)).resolve()
        if not top.is_relative_to(self.sandbox_root) or not common.is_relative_to(self.sandbox_root):
            raise HermeticGitSandboxError("hermetic_git_confinement_escaped", f"{top} / {common}")
        self.run("add", "-A", cwd=repo)
        self.run("commit", "--allow-empty", "-qm", "dry-run-seed", cwd=repo)
        return self.run("rev-parse", "HEAD", cwd=repo).stdout.strip()
