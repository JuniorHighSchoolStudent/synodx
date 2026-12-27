"""L6 doc governance policy schema, validation and plugin discovery."""
import fnmatch
import json
import os
import posixpath
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.policy.config.layered_config_manager import EFFECTIVE_CONFIG_VIEW_SCHEMA, default_project_config_path

DOC_GOVERNANCE_PLUGIN_ID = "builtin.doc_governance"
DOC_GOVERNANCE_POLICY_SCHEMA = "doc-governance-policy/1"
DEFAULT_POLICY_REL_PATH = ".synodx/doc-governance-policy.json"
LEGACY_POLICY_REL_PATH = "coordination/doc-governance-policy.json"
_ALLOWED_METRICS = frozenset({"python_module_count", "cli_subcommand_count"})
_POLICY_KEYS = frozenset({
    "schema", "bindings_path", "package_dir", "forbidden_terms_by_path",
    "stale_phrases_by_path", "required_tokens_by_path",
    "frontmatter_requirements", "live_metric_assertions",
    "doc_size_limits_by_path", "doc_size_limits_by_glob",
    "changelog_requirements_by_path", "design_index_reachability",
})
_DOC_SIZE_LIMIT_KEYS = frozenset({
    "max_bytes", "max_line_chars", "max_table_cell_chars",
})
_DESIGN_REACHABILITY_KEYS = frozenset({
    "root_index", "managed_dir", "max_depth",
})
_GLOB_WILDCARD_CHARS = frozenset("*?[]")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_EXTERNAL_LINK_RE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|//)")
_CHANGELOG_REQUIREMENT_KEYS = frozenset({
    "require_unreleased", "require_dated_section",
    "require_reverse_chronological", "allowed_change_types",
})
_CHANGELOG_BOOL_KEYS = (
    "require_unreleased", "require_dated_section", "require_reverse_chronological",
)
_DATED_SECTION_RE = re.compile(
    r"^\[[^\]]+\]\s+-\s+(\d{4}-\d{2}-\d{2})(?:\s+\[YANKED\])?$"
)
_FENCE_OPEN_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_ATX_HEADING_RE = re.compile(r"^( {0,3})(#{1,6})(?:[ \t]+(.*))?$")
_ATX_HEADING_LINE_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]|$)")
_SEPARATOR_CELL_RE = re.compile(r"^:?-{3,}:?$")


def _clean_rel_path(rel):
    if not isinstance(rel, str) or not rel.strip() or "\x00" in rel:
        raise DocGovernanceError("invalid_doc_governance_policy", str(rel))
    value = rel.strip().replace("\\", "/")
    path = Path(value)
    if (value.startswith("/") or path.is_absolute() or ".." in path.parts
            or re.match(r"^[A-Za-z]:", value)):
        raise DocGovernanceError("invalid_doc_governance_policy", str(rel))
    return value


def _norm_rel_path(rel):
    cleaned = _clean_rel_path(rel)
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".", "..") or norm.startswith("../"):
        raise DocGovernanceError("invalid_doc_governance_policy", str(rel))
    return norm


def _path_cmp_key(rel):
    return os.path.normcase(_norm_rel_path(rel)).replace("\\", "/")


def _clean_rel_glob(pattern):
    if not isinstance(pattern, str) or not pattern.strip() or "\x00" in pattern:
        raise DocGovernanceError("invalid_doc_governance_policy", str(pattern))
    norm = pattern.strip().replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise DocGovernanceError("invalid_doc_governance_policy", str(pattern))
    parts = norm.split("/")
    if len(parts) < 2 or any(not p or p in (".", "..") for p in parts):
        raise DocGovernanceError("invalid_doc_governance_policy", str(pattern))
    if (parts[0].startswith(".")
            or any(ch in _GLOB_WILDCARD_CHARS for ch in parts[0])):
        raise DocGovernanceError("invalid_doc_governance_policy", str(pattern))
    if any("**" in part and part != "**" for part in parts):
        raise DocGovernanceError("invalid_doc_governance_policy", str(pattern))
    return norm


def _match_glob_parts(rel_parts, pat_parts):
    n_rel = len(rel_parts)
    dp = [False] * (n_rel + 1)
    dp[0] = True
    for pat in pat_parts:
        if pat == "**":
            for index in range(1, n_rel + 1):
                dp[index] = dp[index] or dp[index - 1]
        else:
            nxt = [False] * (n_rel + 1)
            for index in range(n_rel):
                if dp[index] and fnmatch.fnmatchcase(rel_parts[index], pat):
                    nxt[index + 1] = True
            dp = nxt
    return dp[n_rel]


def _sequence(value):
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _str_list_map(raw):
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise DocGovernanceError("invalid_doc_governance_policy")
    result = {}
    for path, values in raw.items():
        if not _sequence(values) or any(not _text(item) for item in values):
            raise DocGovernanceError("invalid_doc_governance_policy")
        result[_clean_rel_path(path)] = list(values)
    return result


def _frontmatter_requirements(raw):
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise DocGovernanceError("invalid_doc_governance_policy")
    result = {}
    for path, requirements in raw.items():
        if not isinstance(requirements, Mapping) or any(
            not _text(key) or not _text(value) for key, value in requirements.items()
        ):
            raise DocGovernanceError("invalid_doc_governance_policy")
        result[_clean_rel_path(path)] = dict(requirements)
    return result


def _doc_size_limits_by_path(
    raw, *, key_fn=_norm_rel_path, check_cmp_collision=True,
):
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise DocGovernanceError("invalid_doc_governance_policy")
    result, seen_keys = {}, set()
    for path, limits in raw.items():
        if not isinstance(limits, Mapping) or not limits:
            raise DocGovernanceError("invalid_doc_governance_policy")
        if set(limits) - _DOC_SIZE_LIMIT_KEYS:
            raise DocGovernanceError("invalid_doc_governance_policy")
        cleaned = {}
        for key, value in limits.items():
            if type(value) is not int or value <= 0:
                raise DocGovernanceError("invalid_doc_governance_policy")
            cleaned[key] = value
        norm_key = key_fn(path)
        cmp_key = _path_cmp_key(norm_key) if check_cmp_collision else norm_key
        if cmp_key in seen_keys:
            raise DocGovernanceError("invalid_doc_governance_policy", str(path))
        seen_keys.add(cmp_key)
        result[norm_key] = cleaned
    return result


def _design_index_reachability(raw):
    if raw is None:
        return None
    if (not isinstance(raw, Mapping) or not raw
            or (set(raw) - _DESIGN_REACHABILITY_KEYS)):
        raise DocGovernanceError("invalid_doc_governance_policy")
    root_index = _norm_rel_path(raw.get("root_index"))
    if not root_index.endswith(".md"):
        raise DocGovernanceError("invalid_doc_governance_policy")
    managed_raw = _clean_rel_path(raw.get("managed_dir")).rstrip("/")
    parts = managed_raw.split("/") if managed_raw else []
    if (not parts or any(not p or p in (".", "..") for p in parts)
            or any(ch in _GLOB_WILDCARD_CHARS for ch in managed_raw)
            or _path_cmp_key(managed_raw) == _path_cmp_key(root_index)):
        raise DocGovernanceError("invalid_doc_governance_policy")
    max_depth = raw.get("max_depth", 2)
    if type(max_depth) is not int or not (1 <= max_depth <= 4):
        raise DocGovernanceError("invalid_doc_governance_policy")
    return {
        "root_index": root_index,
        "managed_dir": managed_raw,
        "max_depth": max_depth,
    }


def _changelog_requirements_by_path(raw):
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise DocGovernanceError("invalid_doc_governance_policy")
    result = {}
    for path, requirements in raw.items():
        if not isinstance(requirements, Mapping) or not requirements:
            raise DocGovernanceError("invalid_doc_governance_policy")
        if set(requirements) - _CHANGELOG_REQUIREMENT_KEYS:
            raise DocGovernanceError("invalid_doc_governance_policy")
        cleaned = {}
        for key, value in requirements.items():
            if key in _CHANGELOG_BOOL_KEYS:
                if type(value) is not bool:
                    raise DocGovernanceError("invalid_doc_governance_policy")
                cleaned[key] = value
            else:
                if (not _sequence(value) or not value
                        or any(not isinstance(item, str) or not item.strip()
                               for item in value)):
                    raise DocGovernanceError("invalid_doc_governance_policy")
                cleaned[key] = list(value)
        result[_clean_rel_path(path)] = cleaned
    return result


def _metric_assertion(item):
    keys = {"metric", "paths", "pattern", "require_match"}
    if not isinstance(item, Mapping) or set(item) - keys:
        raise DocGovernanceError("invalid_doc_governance_policy")
    metric, paths, pattern = item.get("metric"), item.get("paths"), item.get("pattern")
    if not isinstance(metric, str) or metric not in _ALLOWED_METRICS:
        raise DocGovernanceError("invalid_doc_governance_policy")
    if not _sequence(paths) or not paths or not _text(pattern):
        raise DocGovernanceError("invalid_doc_governance_policy")
    required = item.get("require_match", True)
    if not isinstance(required, bool):
        raise DocGovernanceError("invalid_doc_governance_policy")
    try:
        compiled = re.compile(pattern)
    except re.error as err:
        raise DocGovernanceError("invalid_doc_governance_policy") from err
    if compiled.groups != 1:
        raise DocGovernanceError("invalid_doc_governance_policy")
    return {"metric": metric, "paths": [_clean_rel_path(path) for path in paths],
            "pattern": pattern, "require_match": required}


def validate_doc_governance_policy(policy: Mapping) -> dict:
    if (not isinstance(policy, Mapping)
            or policy.get("schema") != DOC_GOVERNANCE_POLICY_SCHEMA
            or set(policy) - _POLICY_KEYS):
        raise DocGovernanceError("invalid_doc_governance_policy")
    bindings = policy.get("bindings_path")
    assertions = policy.get("live_metric_assertions")
    if assertions is None:
        assertions = ()
    if not _sequence(assertions):
        raise DocGovernanceError("invalid_doc_governance_policy")
    result = {
        "schema": DOC_GOVERNANCE_POLICY_SCHEMA,
        "bindings_path": None if bindings is None else _clean_rel_path(bindings),
        "package_dir": _clean_rel_path(policy.get("package_dir", "synodx")),
        "frontmatter_requirements": _frontmatter_requirements(
            policy.get("frontmatter_requirements")
        ),
        "live_metric_assertions": tuple(_metric_assertion(item) for item in assertions),
        "doc_size_limits_by_path": _doc_size_limits_by_path(
            policy.get("doc_size_limits_by_path")
        ),
        "doc_size_limits_by_glob": _doc_size_limits_by_path(
            policy.get("doc_size_limits_by_glob"),
            key_fn=_clean_rel_glob,
            check_cmp_collision=False,
        ),
        "changelog_requirements_by_path": _changelog_requirements_by_path(
            policy.get("changelog_requirements_by_path")
        ),
        "design_index_reachability": _design_index_reachability(
            policy.get("design_index_reachability")
        ),
    }
    for key in ("forbidden_terms_by_path", "stale_phrases_by_path",
                "required_tokens_by_path"):
        result[key] = _str_list_map(policy.get(key))
    return result


def discover_default_doc_governance_policy_path(root: Path) -> Path | None:
    root_path = Path(root)
    for rel in (DEFAULT_POLICY_REL_PATH, LEGACY_POLICY_REL_PATH):
        candidate = root_path / rel
        if candidate.is_file():
            return candidate
    return None


def _load_doc_governance_config(project_root: Path, effective_config: Mapping | None) -> Mapping:
    if effective_config is None:
        cfg_path = default_project_config_path(Path(project_root))
        if not cfg_path.is_file():
            return {}
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DocGovernanceError("doc_governance_config_unverifiable") from exc
        if not isinstance(loaded, Mapping):
            raise DocGovernanceError("doc_governance_config_unverifiable")
        return loaded
    if not isinstance(effective_config, Mapping):
        raise DocGovernanceError("doc_governance_config_unverifiable")
    if effective_config.get("schema") == EFFECTIVE_CONFIG_VIEW_SCHEMA:
        inner = effective_config.get("effective")
        if not isinstance(inner, Mapping):
            raise DocGovernanceError("doc_governance_config_unverifiable")
        return inner
    return effective_config


def is_doc_governance_plugin_enabled(
    project_root: Path,
    *,
    effective_config: Mapping | None = None,
    explicit_policy_path: Path | None = None,
) -> bool:
    if (explicit_policy_path is not None
            or discover_default_doc_governance_policy_path(project_root) is not None):
        return True
    config = _load_doc_governance_config(project_root, effective_config)
    enabled_plugins = config.get("enabled_plugins", ())
    if not _sequence(enabled_plugins) or any(not isinstance(item, str) for item in enabled_plugins):
        raise DocGovernanceError("doc_governance_config_unverifiable")
    plugin_configs = config.get("plugin_configs", {})
    if not isinstance(plugin_configs, Mapping):
        raise DocGovernanceError("doc_governance_config_unverifiable")
    plugin_cfg = plugin_configs.get(DOC_GOVERNANCE_PLUGIN_ID, {})
    if not isinstance(plugin_cfg, Mapping):
        raise DocGovernanceError("doc_governance_config_unverifiable")
    if "enabled" in plugin_cfg and type(plugin_cfg["enabled"]) is not bool:
        raise DocGovernanceError("doc_governance_config_unverifiable")
    if plugin_cfg.get("enabled") is False:
        return False
    return DOC_GOVERNANCE_PLUGIN_ID in enabled_plugins


def _parse_frontmatter(text: str) -> dict[str, str] | None:
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return None
    lines = text.split("\n")
    result = {}
    for line in lines[1:]:
        if line == "---":
            return result
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" in line:
            key, value = line.split(":", 1)
            result[key.strip()] = value.strip()
    return None


def _path_stays_within_root(root, path):
    root_resolved = Path(root).resolve()
    try:
        target_resolved = Path(path).resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    return root_resolved in target_resolved.parents
