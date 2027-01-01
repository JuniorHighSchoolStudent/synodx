"""Layer 4: read-only external project inspection, ownership checks and scope guards."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.projects.onboarded_project_registry import list_registered_projects
from synodx.runtime.paths import reject_reparse_chain, resolve_git_common_dir, resolve_project_runtime_dir
from synodx.orchestration.projects.project_swimlane_topology import discover_repository_business_domains

PROJECT_SNAPSHOT_SCHEMA = "external-project-snapshot/1"
ONBOARDING_RECEIPT_SCHEMA = "external-project-onboarding-receipt/1"
REMOTE_IMPORT_RECEIPT_SCHEMA = "remote-project-import-receipt/1"
_SCP_URL_RE = re.compile(r"git@([^:/@\s]+):(.+)")
_REMOTE_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_RESERVED_DEST_STEMS = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)])
STANDARD_DOC_CANDIDATES = ("AGENTS.md", "README.md", "WORKFLOW.md", "docs/design.md", "docs/roadmap.md")
_PYTHON_MARKERS = ("pyproject.toml", "setup.py", "pytest.ini", "tests")
_CONFIG_NAME = "project-config.json"
_SNAPSHOT_NAME = "project-snapshot.json"
_ONBOARD_WORK_REF = "external-project-onboard"
_ONBOARD_CLAIM = "onboard-snapshot"
_OTHER_GATES = (
    ("node", "package.json", ("npm", "test")),
    ("rust", "Cargo.toml", ("cargo", "test")),
    ("go", "go.mod", ("go", "test", "./...")),
)

class ExternalOnboardingError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

def _require_directory(target_root: Path) -> Path:
    root = Path(target_root)
    try:
        reject_reparse_chain(root)
    except (OSError, ValueError):
        raise ExternalOnboardingError("invalid_target_root") from None
    if root.is_symlink() or not root.is_dir():
        raise ExternalOnboardingError("invalid_target_root")
    return root

def _git_line(root: Path, args: list[str]) -> str | None:
    command = ["git", "-C", str(root), *args]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=runtime_timeout("GIT_INSPECT"), check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None

def _git_identity(root: Path) -> tuple[bool, str | None, str | None]:
    if not (root / ".git").exists():
        return False, None, None
    branch = _git_line(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    head = _git_line(root, ["rev-parse", "HEAD"])
    if branch is None or head is None:
        return True, None, None
    return True, branch, head

def _uses_pytest(root: Path) -> bool:
    if (root / "pytest.ini").is_file():
        return True
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return False
    return "[tool.pytest" in pyproject.read_text(encoding="utf-8", errors="ignore")

def _python_gate(root: Path) -> list[str] | None:
    if not any((root / name).exists() for name in _PYTHON_MARKERS):
        return None
    if (root / "synodx").is_dir():
        return ["python", "-B", "-m", "synodx", "verify"]
    if _uses_pytest(root):
        return ["python", "-m", "pytest"]
    return ["python", "-m", "unittest", "discover"]

def _ecosystem_gates(root: Path) -> tuple[list[str], list[list[str]]]:
    ecosystems: list[str] = []
    commands: list[list[str]] = []
    python_gate = _python_gate(root)
    if python_gate is not None:
        ecosystems.append("python")
        commands.append(python_gate)
    for name, marker, command in _OTHER_GATES:
        if (root / marker).is_file():
            ecosystems.append(name)
            commands.append(list(command))
    return ecosystems, commands

def _detected_docs(root: Path) -> tuple[list[dict[str, str]], list[str]]:
    docs: list[dict[str, str]] = []
    protected: list[str] = []
    for relative in STANDARD_DOC_CANDIDATES:
        path = root / relative
        if not path.is_file():
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        docs.append({"path": relative, "sha256": digest})
        protected.append(relative)
    return docs, protected

def _existing_config(root: Path) -> tuple[bool, str | None]:
    candidates = (
        root / "coordination" / _CONFIG_NAME,
        resolve_project_runtime_dir(root) / _CONFIG_NAME,
    )
    for path in candidates:
        if path.is_file():
            return True, str(path.resolve())
    return False, None

def inspect_external_project(target_root: Path) -> dict:
    root = _require_directory(target_root).resolve()
    is_git, branch, head = _git_identity(root)
    ecosystems, commands = _ecosystem_gates(root)
    docs, protected = _detected_docs(root)
    onboarded, config_path = _existing_config(root)
    lanes, stages = discover_repository_business_domains(root, commands)
    return {
        "schema": PROJECT_SNAPSHOT_SCHEMA,
        "project_id": root.name,
        "target_root": str(root),
        "is_git_repo": is_git,
        "git_branch": branch,
        "git_head": head,
        "detected_ecosystems": ecosystems,
        "recommended_gate_commands": commands,
        "detected_docs": docs,
        "protected_paths": protected,
        "already_onboarded": onboarded,
        "existing_config_path": config_path,
        "discovered_swimlanes": lanes,
        "discovered_workflow_stages": stages,
        "non_git_state_boundary": None if is_git else "local_dot_synodx_required",
        "zero_intrusion_eligible": is_git,
    }

def _registered_entries(registry_path: Path | None) -> list[dict]:
    try:
        return list_registered_projects(registry_path=registry_path)
    except (OSError, ValueError):
        return []


def _entry_root(entry: dict) -> Path | None:
    raw = entry.get("target_root")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return Path(raw).resolve(strict=False)
    except (OSError, ValueError):
        return None


def _runtime_config_project_id(root: Path) -> tuple[str | None, Path]:
    cfg_path = resolve_project_runtime_dir(root) / _CONFIG_NAME
    if not cfg_path.is_file():
        return None, cfg_path
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, cfg_path
    if not isinstance(data, dict):
        return None, cfg_path
    raw = data.get("project_id")
    if not isinstance(raw, str) or not raw.strip():
        return None, cfg_path
    return raw.strip(), cfg_path


def _same_runtime_dir(left: Path, right: Path) -> bool:
    try:
        return (resolve_project_runtime_dir(left).resolve(strict=False)
                == resolve_project_runtime_dir(right).resolve(strict=False))
    except (OSError, ValueError):
        return False


def _ownership_conflict_reasons(root: Path, *, registry_path: Path | None = None,
                                requested_project_id: str | None = None,
                                allow_reused_config: bool = False,
                                force_update: bool = False) -> list[str]:
    resolved = root.resolve(strict=False)
    cfg_pid, _cfg_path = _runtime_config_project_id(resolved)
    entries = _registered_entries(registry_path)
    reasons: list[str] = []
    for entry in entries:
        entry_root = _entry_root(entry)
        if entry_root is None or entry_root == resolved:
            continue
        if _same_runtime_dir(entry_root, resolved):
            reasons.append("shared_runtime_dir")
            break
        if cfg_pid and str(entry.get("project_id") or "").strip() == cfg_pid:
            reasons.append("project_id_bound_to_other_root")
            break
    wanted = (requested_project_id.strip()
              if isinstance(requested_project_id, str) and requested_project_id.strip()
              else None)
    same_root = [entry for entry in entries if _entry_root(entry) == resolved]
    bound_ids = {str(entry.get("project_id") or "").strip() for entry in same_root}
    bound_ids.discard("")
    if not force_update:
        if cfg_pid and wanted and cfg_pid != wanted:
            reasons.append("runtime_config_project_id_mismatch")
        if same_root:
            if cfg_pid and cfg_pid not in bound_ids and not (allow_reused_config and not wanted):
                reasons.append("runtime_config_project_id_mismatch")
            if wanted and bound_ids and wanted not in bound_ids and not allow_reused_config:
                reasons.append("target_root_registered_to_other_project")
        elif cfg_pid and not wanted and resolved.name and cfg_pid != resolved.name:
            reasons.append("runtime_config_project_id_mismatch")
    return list(dict.fromkeys(reasons))


def _iter_arg_values(value):
    if value is None:
        return ()
    if isinstance(value, (str, os.PathLike)):
        return (value,)
    return value


def _allowed_import_root_paths(allowed_import_roots) -> list[Path]:
    roots: list[Path] = []
    for raw in _iter_arg_values(allowed_import_roots):
        try:
            reject_reparse_chain(Path(raw))
            roots.append(Path(raw).resolve(strict=False))
        except (OSError, ValueError):
            continue
    return roots


def _registered_root_paths(registered_roots) -> list[Path]:
    roots: list[Path] = []
    for raw in _iter_arg_values(registered_roots):
        try:
            reject_reparse_chain(Path(raw))
            roots.append(Path(raw).resolve(strict=False))
        except (OSError, ValueError):
            continue
    return roots


def _assert_allowed_target(target: Path, *, allowed_import_roots, registered_roots,
                           registry_path: Path | None) -> str:
    resolved = target.resolve(strict=False)
    registered = _registered_root_paths(registered_roots)
    registered.extend(
        entry_root for entry in _registered_entries(registry_path)
        if (entry_root := _entry_root(entry)) is not None)
    if resolved in registered:
        return "registered_root"
    for allowed_root in _allowed_import_root_paths(allowed_import_roots):
        try:
            if resolved != allowed_root and resolved.is_relative_to(allowed_root):
                return "allowed_import_root"
        except ValueError:
            continue
    raise ExternalOnboardingError("import_root_not_allowed")


def inspect_allowed_project(target_root: Path | str, *, allowed_import_roots=(),
                            registered_roots=(), registry_path=None) -> dict:
    root = _require_directory(target_root).resolve()
    scope = _assert_allowed_target(
        root, allowed_import_roots=allowed_import_roots,
        registered_roots=registered_roots, registry_path=registry_path)
    common_dir = resolve_git_common_dir(root)
    runtime_dir = resolve_project_runtime_dir(root)
    try:
        if common_dir is not None:
            reject_reparse_chain(common_dir)
        reject_reparse_chain(runtime_dir)
    except (OSError, ValueError):
        raise ExternalOnboardingError("reparse_point_rejected") from None
    inspection = inspect_external_project(root)
    reasons = _ownership_conflict_reasons(root, registry_path=registry_path)
    inspection.update({
        "ownership_conflict": bool(reasons),
        "ownership_conflict_reasons": reasons,
        "allowed_root_scope": scope,
        "git_common_dir": None if common_dir is None else str(common_dir.resolve(strict=False)),
        "runtime_dir": str(runtime_dir.resolve(strict=False)),
        "non_git_state_boundary": (
            None if inspection["is_git_repo"] else "local_dot_synodx_required"),
        "zero_intrusion_eligible": bool(inspection["is_git_repo"]),
    })
    return inspection
