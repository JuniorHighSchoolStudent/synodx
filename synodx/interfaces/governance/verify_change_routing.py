"""Layer 6 subpackage: change-domain classification for incremental verification."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

DOCS_ONLY_EXACT_PATHS = frozenset({
    "README.md",
    "AGENTS.md",
    "CLAUDE.md",
    "CHANGELOG.md",
    "LICENSE",
    ".gitignore",
    ".gitattributes",
    ".synodx/doc-governance-policy.json",
    ".synodx/doc-code-bindings.json",
})
DOCS_ONLY_PREFIXES = (
    "docs/",
    "examples/",
    ".github/",
    ".githooks/",
)
FRONTEND_PREFIXES = (
    "frontend/",
    "synodx/dashboard_static/",
)
FRONTEND_CONTRACT_TESTS = (
    "tests.test_dashboard_shell_and_bubble",
)


def _norm_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def is_docs_or_meta_path(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    return norm in DOCS_ONLY_EXACT_PATHS or norm.startswith(DOCS_ONLY_PREFIXES)


def is_frontend_path(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    return norm.startswith(FRONTEND_PREFIXES)


def existing_frontend_contract_tests(root: Path) -> list[str]:
    base = Path(root)
    result: list[str] = []
    for mod in FRONTEND_CONTRACT_TESTS:
        rel = mod.replace(".", "/") + ".py"
        if (base / rel).is_file():
            result.append(mod)
    return result


def classify_changed_domains(
    root: Path,
    changed_files: Sequence[str],
    *,
    core_gate_files: frozenset[str],
) -> dict:
    """Classify changed paths into deterministic fast-lane or fail-closed domains."""
    normalized = sorted({_norm_path(item) for item in changed_files if item and item.strip()})
    if not normalized:
        return {
            "domain": "no_changes",
            "python_files": [],
            "frontend_files": [],
            "docs_files": [],
            "unknown_files": [],
            "frontend_tests": [],
        }
    if any(path in core_gate_files for path in normalized):
        return {
            "domain": "core_gate",
            "python_files": [p for p in normalized if p.endswith(".py")],
            "frontend_files": [p for p in normalized if is_frontend_path(p)],
            "docs_files": [p for p in normalized if is_docs_or_meta_path(p)],
            "unknown_files": [],
            "frontend_tests": [],
        }
    docs_files: list[str] = []
    frontend_files: list[str] = []
    python_files: list[str] = []
    unknown_files: list[str] = []
    for path in normalized:
        if is_docs_or_meta_path(path):
            docs_files.append(path)
        elif is_frontend_path(path):
            frontend_files.append(path)
        elif path.endswith(".py") and (path.startswith("synodx/") or path.startswith("tests/")):
            python_files.append(path)
        else:
            unknown_files.append(path)
    frontend_tests = existing_frontend_contract_tests(root) if frontend_files else []
    if unknown_files:
        domain = "unknown"
    elif python_files:
        domain = "python"
    elif frontend_files:
        domain = "frontend_only"
    else:
        domain = "docs_only"
    return {
        "domain": domain,
        "python_files": python_files,
        "frontend_files": frontend_files,
        "docs_files": docs_files,
        "unknown_files": unknown_files,
        "frontend_tests": frontend_tests,
    }
