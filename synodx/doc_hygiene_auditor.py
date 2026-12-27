"""Compatibility facade for doc hygiene/freshness auditing (WP-P3S7-2).

Thin L6 re-export facade over the four ``synodx.interfaces.doc_hygiene_*``
modules. ``import os`` is intentionally retained so existing test patch
targets like ``synodx.doc_hygiene_auditor.os.path.normcase`` mutate the
shared stdlib ``os.path`` module and penetrate into the submodules.
"""
import os  # noqa: F401

from .interfaces.doc_hygiene_checks import (
    _check_changelog_text,
    _check_changelogs,
    _check_design_index_reachability,
    _check_metrics,
    _check_required,
    _check_terms,
    _extract_doc_link_targets,
    _parse_atx_heading,
    audit_doc_hygiene_and_freshness,
)
from .interfaces.doc_hygiene_markdown_tables import (
    _append_table_cell_violations,
    _check_doc_size_limits,
    _check_table_block,
    _check_table_cells,
    _code_span_end,
    _has_outer_pipes,
    _is_separator_row,
    _markdown_lines,
    _split_table_cells,
    _strip_outer_pipes,
    _table_cells,
    _table_header_cells,
    _table_row_blocks,
    _unfenced_lines,
)
from .interfaces.doc_hygiene_policy import (
    DEFAULT_POLICY_REL_PATH,
    DOC_GOVERNANCE_PLUGIN_ID,
    DOC_GOVERNANCE_POLICY_SCHEMA,
    _ALLOWED_METRICS,
    _ATX_HEADING_LINE_RE,
    _ATX_HEADING_RE,
    _CHANGELOG_BOOL_KEYS,
    _CHANGELOG_REQUIREMENT_KEYS,
    _DATED_SECTION_RE,
    _DESIGN_REACHABILITY_KEYS,
    _DOC_SIZE_LIMIT_KEYS,
    _EXTERNAL_LINK_RE,
    _FENCE_CLOSE_RE,
    _FENCE_OPEN_RE,
    _GLOB_WILDCARD_CHARS,
    _HTML_COMMENT_RE,
    _MD_LINK_RE,
    _POLICY_KEYS,
    _SEPARATOR_CELL_RE,
    _changelog_requirements_by_path,
    _clean_rel_glob,
    _clean_rel_path,
    _design_index_reachability,
    _doc_size_limits_by_path,
    _frontmatter_requirements,
    _load_doc_governance_config,
    _match_glob_parts,
    _metric_assertion,
    _norm_rel_path,
    _parse_frontmatter,
    _path_cmp_key,
    _path_stays_within_root,
    _sequence,
    _str_list_map,
    _text,
    discover_default_doc_governance_policy_path,
    is_doc_governance_plugin_enabled,
    validate_doc_governance_policy,
)
from .interfaces.doc_hygiene_scanner import (
    _apply_exact_size_limits,
    _collect_governed_texts,
    _merge_glob_size_limits,
    _prepare_glob_and_reachability,
    _record_path_violation,
    _record_scan_failure,
    _referenced_paths,
    _walk_governed_tree,
)
