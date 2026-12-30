"""Layer 6 architecture-documentation truth & anti-rot auditor (pure stdlib).

Detects drift between live ``synodx/`` code and governed docs (``README.md``,
``AGENTS.md``, ``docs/**``): stale paths/line ranges/modules, undocumented
layer subpackages, undocumented MCP tools, and unmentioned bound code/gates.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.interfaces.governance.arch_layer_catalog import PHYSICAL_LAYER_PACKAGES

_SKIP_DIRS = frozenset({"dashboard_static", "__pycache__"})
_REPO_PREFIXES = (
    "synodx/", "frontend/", "tests/", ".githooks/",
    ".github/", ".synodx/", "examples/",
)
_LAYER_REL_PREFIXES = tuple(f"{pkg}/" for pkg in PHYSICAL_LAYER_PACKAGES)
_LINE_RANGE_RE = re.compile(r"^(.+?\.py):L?(\d{1,7})(?:-L?(\d{1,7}))?$")
_IGNORED_PREFIXES = ("~/", ".git/", "@", "/", "http://", "https://")
_WILDCARD_CHARS = ("*", "<", ">", "...", "$")
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_HTML_CODE_RE = re.compile(r"<code>([^<]+)</code>")
_SVG_TEXT_RE = re.compile(r"<text\b[^>]*>([^<]+)</text>")
_UNDERSCORE_PY_RE = re.compile(r"^[a-z][a-z0-9_]*_[a-z0-9_]*\.py$")
_SIMPLE_PY_RE = re.compile(r"^[a-z][a-z0-9_]*\.py$")
_DOTTED_SYNODX_RE = re.compile(r"^synodx(?:\.[a-z][a-z0-9_]*)+$")
_ANY_PY_TOKEN_RE = re.compile(r"\b([a-z][a-z0-9_]*\.py)\b")
_CORE_GOVERNANCE_GATE_STEMS = (
    "arch_layer_catalog.py", "arch_doc_sync_auditor.py",
    "code_size_and_bloat_gate.py", "doc_hygiene_auditor.py",
    "doc_truth_auditor.py", "governed_doc_lifecycle.py",
    "semantic_ssot_gate.py", "slice_closeout.py",
    "verification.py", "verify_change_routing.py",
)
_ACTIVE_ARCH_SVGS = (
    "docs/diagrams/00-readme-hero.svg",
    "docs/diagrams/01-architecture-overview.svg",
    "docs/diagrams/06-multi-agent-dag-and-watchdog.svg",
)
_UNIMPLEMENTED_ACTIVE_TOKENS = ("team.yaml", "knowledge/")
_ROADMAP_ONLY_SVGS = (
    "docs/diagrams/04-execution-and-handshake.svg",
    "docs/diagrams/05-knowledge-loop.svg",
)


def expand_brace_pattern(token: str) -> list[str]:
    """Expand ``dir/prefix_{a,b}.py`` shorthand into concrete paths."""
    match = re.search(r"\{([^{}\s]+)\}", token)
    if match is None:
        return [token]
    prefix, suffix = token[:match.start()], token[match.end():]
    expanded: list[str] = []
    for item in match.group(1).split(","):
        part = item.strip()
        if part:
            expanded.extend(expand_brace_pattern(f"{prefix}{part}{suffix}"))
    return expanded or [token]


def _split_top_level_tokens(span: str) -> list[str]:
    """Split a code span on whitespace/delimiters without breaking ``{a,b}``."""
    tokens: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in span:
        if ch == "{":
            depth += 1
            buf.append(ch)
        elif ch == "}" and depth > 0:
            depth -= 1
            buf.append(ch)
        elif depth == 0 and (ch.isspace() or ch in ",;|"):
            if buf:
                tokens.append("".join(buf))
                buf.clear()
        else:
            buf.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def _index_repo_python_files(root: Path) -> dict[str, list[str]]:
    by_name: dict[str, list[str]] = {}
    for top in ("synodx", "tests"):
        base = root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel_parts = path.relative_to(base).parts[:-1]
            if any(p.startswith(".") or p in _SKIP_DIRS for p in rel_parts):
                continue
            by_name.setdefault(path.name, []).append(path.relative_to(root).as_posix())
    return by_name


def _governed_doc_paths(root: Path) -> list[Path]:
    candidates = [root / d for d in ("README.md", "AGENTS.md", "CLAUDE.md") if (root / d).is_file()]
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for suffix in ("*.md", "*.html", "*.svg"):
            for path in sorted(docs_dir.rglob(suffix)):
                if path.name != "roadmap-archive.md" and not any(
                    part.startswith(".") for part in path.relative_to(root).parts
                ):
                    candidates.append(path)
    return candidates


def _extract_code_spans(doc_path: Path, text: str) -> list[str]:
    suffix = doc_path.suffix.lower()
    if suffix == ".md":
        return [m.group(1).strip() for m in _CODE_SPAN_RE.finditer(text)]
    if suffix == ".html":
        return [m.group(1).strip() for m in _HTML_CODE_RE.finditer(text)]
    if suffix == ".svg":
        spans: list[str] = []
        for match in _SVG_TEXT_RE.finditer(text):
            spans.extend(_ANY_PY_TOKEN_RE.findall(match.group(1)))
        return spans
    return []


def _split_line_range(clean: str) -> tuple[str, tuple[int, int] | None]:
    match = _LINE_RANGE_RE.match(clean)
    if match is None:
        return clean, None
    start = int(match.group(2))
    end = int(match.group(3)) if match.group(3) is not None else start
    return match.group(1), (start, end)


def _check_line_bounds(
    root: Path, rel_doc: str, raw_ref: str, resolved_rel: str,
    bounds: tuple[int, int], seen: set[tuple[str, str]], violations: list[dict],
) -> None:
    target = root / resolved_rel
    if not target.is_file():
        return
    line_count = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
    start, end = bounds
    if (start < 1 or end < start or end > line_count) and (
        "stale_doc_code_line_ref", raw_ref
    ) not in seen:
        seen.add(("stale_doc_code_line_ref", raw_ref))
        violations.append({
            "code": "stale_doc_code_line_ref", "path": rel_doc,
            "reference": raw_ref, "resolved_path": resolved_rel,
            "actual_lines": line_count,
        })


def _dotted_synodx_exists(root: Path, dotted: str) -> bool:
    parts = dotted.split(".")
    target = root.joinpath(*parts)
    if target.with_suffix(".py").is_file() or (target / "__init__.py").is_file():
        return True
    parent_py = root.joinpath(*parts[:-1]).with_suffix(".py")
    return len(parts) >= 3 and parent_py.is_file() and parts[-1] in parent_py.read_text(encoding="utf-8", errors="replace")


def _check_span_tokens(
    root: Path, rel_doc: str, spans: Sequence[str],
    py_index: Mapping[str, list[str]], has_synodx_py: bool,
) -> list[dict]:
    violations: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for span in spans:
        for raw_tok in _split_top_level_tokens(span):
            tok = raw_tok.strip("()[]\"'")
            if not tok or tok.startswith(_IGNORED_PREFIXES):
                continue
            if any(w in tok for w in _WILDCARD_CHARS) or ("{" in tok and "}" not in tok):
                continue
            for item in expand_brace_pattern(tok):
                raw_clean = item.rstrip(".:;").removeprefix("./")
                clean, bounds = _split_line_range(raw_clean)
                if clean.startswith(_LAYER_REL_PREFIXES) and has_synodx_py:
                    clean = f"synodx/{clean}"
                if clean.startswith(_REPO_PREFIXES):
                    target = root / clean.rstrip("/")
                    if not target.exists() and ("stale_doc_code_path", clean) not in seen:
                        seen.add(("stale_doc_code_path", clean))
                        hints = list(py_index.get(Path(clean).name, ()))
                        violations.append({
                            "code": "stale_doc_code_path", "path": rel_doc,
                            "reference": clean, "suggested_paths": hints,
                        })
                    elif bounds is not None and target.is_file():
                        _check_line_bounds(
                            root, rel_doc, raw_clean, clean, bounds, seen, violations
                        )
                elif has_synodx_py and _DOTTED_SYNODX_RE.match(clean):
                    if not _dotted_synodx_exists(root, clean) and ("stale_doc_module_ref", clean) not in seen:
                        seen.add(("stale_doc_module_ref", clean))
                        violations.append({"code": "stale_doc_module_ref", "path": rel_doc, "reference": clean})
                elif has_synodx_py and (_UNDERSCORE_PY_RE.match(clean) or (bounds is not None and _SIMPLE_PY_RE.match(clean))):
                    hits = py_index.get(clean)
                    if not hits and ("stale_doc_module_ref", clean) not in seen:
                        seen.add(("stale_doc_module_ref", clean))
                        violations.append({"code": "stale_doc_module_ref", "path": rel_doc, "reference": clean})
                    elif bounds is not None and hits and len(hits) == 1:
                        _check_line_bounds(root, rel_doc, raw_clean, hits[0], bounds, seen, violations)
    return violations


def _discover_layer_subpackages(root: Path) -> list[str]:
    pkg_root = root / "synodx"
    if not pkg_root.is_dir():
        return []
    found: set[str] = set()
    for layer_pkg in PHYSICAL_LAYER_PACKAGES:
        layer_dir = pkg_root / layer_pkg
        if not layer_dir.is_dir():
            continue
        for py_file in layer_dir.rglob("*.py"):
            rel_parts = py_file.relative_to(layer_dir).parts[:-1]
            if not rel_parts or any(p.startswith(".") or p in _SKIP_DIRS for p in rel_parts):
                continue
            found.add(f"synodx/{layer_pkg}/{rel_parts[0]}")
    return sorted(found)


def _audit_subpackage_topology(root: Path, *, policy_enabled: bool) -> list[dict]:
    if not policy_enabled:
        return []
    design_doc = root / "docs" / "design.md"
    subpackages = _discover_layer_subpackages(root)
    if not subpackages or not design_doc.is_file():
        return []
    text = design_doc.read_text(encoding="utf-8", errors="replace")
    expanded_mentions: set[str] = set()
    for span in _extract_code_spans(design_doc, text):
        for raw_tok in _split_top_level_tokens(span):
            for item in expand_brace_pattern(raw_tok.strip("()[]\"'")):
                expanded_mentions.add(item.rstrip("/.:;"))
    return [
        {"code": "undocumented_layer_subpackage", "path": "docs/design.md", "subpackage": sp}
        for sp in subpackages
        if sp not in expanded_mentions and sp not in text
    ]


def extract_mcp_tool_names(root: Path) -> list[str]:
    """Statically extract ``coop_*`` MCP tool names from MCP catalog modules."""
    remote_dir = root / "synodx" / "interfaces" / "remote"
    names: set[str] = set()
    for fname, fn_name in (("mcp_stdio_server.py", "_catalog"),
                           ("mcp_long_horizon_tools.py", "long_horizon_mcp_catalog")):
        mcp_path = remote_dir / fname
        if not mcp_path.is_file():
            continue
        try:
            tree = ast.parse(mcp_path.read_text(encoding="utf-8-sig"), filename=str(mcp_path))
        except (OSError, UnicodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == fn_name:
                names.update(
                    child.elts[0].value for child in ast.walk(node)
                    if isinstance(child, ast.Tuple) and len(child.elts) >= 2
                    and isinstance(child.elts[0], ast.Constant)
                    and isinstance(child.elts[0].value, str)
                    and child.elts[0].value.startswith("coop_")
                )
    return sorted(names)


def _audit_mcp_doc_coverage(root: Path, *, policy_enabled: bool) -> list[dict]:
    if not policy_enabled or not (tools := extract_mcp_tool_names(root)):
        return []
    readme_path = root / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8", errors="replace") if readme_path.is_file() else ""
    design_files = ([root / "docs" / "design.md"] if (root / "docs" / "design.md").is_file() else []) + (
        sorted((root / "docs" / "design").rglob("*.md")) if (root / "docs" / "design").is_dir() else [])
    design_texts = [md.read_text(encoding="utf-8", errors="replace") for md in design_files]
    combined_design = "\n".join(design_texts)
    violations: list[dict] = []
    for tool in tools:
        token = f"`{tool}`"
        if readme_path.is_file() and token not in readme_text:
            violations.append({"code": "undocumented_mcp_tool", "path": "README.md", "tool": tool})
        if design_texts and token not in combined_design:
            violations.append({"code": "undocumented_mcp_tool", "path": "docs/design", "tool": tool})
    return violations


def _expanded_doc_text_tokens(doc_path: Path, text: str) -> set[str]:
    tokens: set[str] = set()
    for span in _extract_code_spans(doc_path, text):
        for raw_tok in _split_top_level_tokens(span):
            for item in expand_brace_pattern(raw_tok.strip("()[]\"'")):
                clean = item.rstrip("/.:;")
                tokens.add(clean)
                tokens.add(Path(clean).name)
    return tokens


def _audit_bindings_and_governance_gates(
    root: Path, bindings_manifest: Mapping | None, *, policy_enabled: bool,
) -> list[dict]:
    if not policy_enabled:
        return []
    violations: list[dict] = []
    docs = bindings_manifest.get("documents") if isinstance(bindings_manifest, Mapping) else None
    if isinstance(docs, Sequence) and not isinstance(docs, (str, bytes)):
        for entry in docs:
            if not isinstance(entry, Mapping):
                continue
            rel_path, bound = entry.get("path"), entry.get("bound_code_paths")
            if not (isinstance(rel_path, str) and isinstance(bound, Sequence)
                    and (rel_path.startswith("docs/design/") or rel_path == "docs/runtime-adapters.md")):
                continue
            doc_file = root / rel_path
            if not doc_file.is_file():
                continue
            text = doc_file.read_text(encoding="utf-8", errors="replace")
            tokens = _expanded_doc_text_tokens(doc_file, text)
            for code_rel in bound:
                if isinstance(code_rel, str):
                    name = Path(code_rel).name
                    if code_rel not in tokens and name not in tokens and name not in text:
                        violations.append({
                            "code": "unmentioned_bound_code_in_doc",
                            "path": rel_path, "bound_code_path": code_rel,
                        })
    gov_doc_dir, gov_code_dir = root / "docs" / "design" / "governance", root / "synodx" / "interfaces" / "governance"
    if gov_doc_dir.is_dir() and gov_code_dir.is_dir():
        gov_text = "\n".join(
            p.read_text(encoding="utf-8", errors="replace") for p in sorted(gov_doc_dir.glob("*.md"))
        )
        for gate_name in _CORE_GOVERNANCE_GATE_STEMS:
            if (gov_code_dir / gate_name).is_file() and gate_name not in gov_text:
                violations.append({
                    "code": "undocumented_governance_gate",
                    "path": "docs/design/governance/index.md",
                    "gate_module": f"synodx/interfaces/governance/{gate_name}",
                })
    return violations


def _audit_reality_vs_roadmap_diagrams(root: Path, *, policy_enabled: bool) -> list[dict]:
    if not policy_enabled:
        return []
    violations: list[dict] = []
    for rel in _ACTIVE_ARCH_SVGS:
        svg = root / rel
        if not svg.is_file():
            continue
        text = svg.read_text(encoding="utf-8", errors="replace")
        for tok in _UNIMPLEMENTED_ACTIVE_TOKENS:
            if tok in text:
                violations.append({
                    "code": "unimplemented_feature_in_active_diagram",
                    "path": rel, "token": tok,
                })
    for rel in _ROADMAP_ONLY_SVGS:
        svg = root / rel
        if not svg.is_file():
            continue
        text = svg.read_text(encoding="utf-8", errors="replace")
        if "Roadmap" not in text and "规划" not in text:
            violations.append({"code": "unmarked_roadmap_diagram", "path": rel})
    return violations


def audit_architecture_doc_sync(
    root: Path, *, bindings_manifest: Mapping | None = None, policy_enabled: bool = False,
) -> dict:
    """Run all architecture-doc truth & anti-rot checks against ``root``."""
    root = Path(root)
    py_index = _index_repo_python_files(root)
    has_synodx_py = any(any(p.startswith("synodx/") for p in paths) for paths in py_index.values())
    violations: list[dict] = []
    checked_docs: list[str] = []
    for doc_path in _governed_doc_paths(root):
        rel = doc_path.relative_to(root).as_posix()
        checked_docs.append(rel)
        text = doc_path.read_text(encoding="utf-8", errors="replace")
        violations.extend(_check_span_tokens(root, rel, _extract_code_spans(doc_path, text), py_index, has_synodx_py))
    violations.extend(_audit_subpackage_topology(root, policy_enabled=policy_enabled))
    violations.extend(_audit_mcp_doc_coverage(root, policy_enabled=policy_enabled))
    violations.extend(_audit_bindings_and_governance_gates(root, bindings_manifest, policy_enabled=policy_enabled))
    violations.extend(_audit_reality_vs_roadmap_diagrams(root, policy_enabled=policy_enabled))
    return {
        "ok": not violations,
        "checked_docs": checked_docs,
        "discovered_subpackages": _discover_layer_subpackages(root),
        "discovered_mcp_tools": extract_mcp_tool_names(root),
        "violations": violations,
    }
