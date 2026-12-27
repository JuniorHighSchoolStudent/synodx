"""Compatibility facade: re-exports external project inspection, onboarding and remote import."""
from __future__ import annotations

from synodx.orchestration.projects.external_onboard_inspect import ONBOARDING_RECEIPT_SCHEMA, PROJECT_SNAPSHOT_SCHEMA, REMOTE_IMPORT_RECEIPT_SCHEMA, STANDARD_DOC_CANDIDATES, _CONFIG_NAME, _OTHER_GATES, _ONBOARD_CLAIM, _ONBOARD_WORK_REF, _PYTHON_MARKERS, _REMOTE_HOST_RE, _RESERVED_DEST_STEMS, _SCP_URL_RE, _SNAPSHOT_NAME, ExternalOnboardingError, _allowed_import_root_paths, _assert_allowed_target, _detected_docs, _ecosystem_gates, _entry_root, _existing_config, _git_identity, _git_line, _iter_arg_values, _ownership_conflict_reasons, _python_gate, _registered_entries, _registered_root_paths, _require_directory, _runtime_config_project_id, _same_runtime_dir, _uses_pytest, inspect_allowed_project, inspect_external_project
from synodx.orchestration.projects.external_onboard_publish import _atomic_replace, _bind_receipt, _json_bytes, _load_existing_config, _output_dir, _project_config, _publish, _receipt, _relative_payloads, _require_dashboard_port, _resolve_project_id, _reused_fields, _wal_publish, _write_wal_files, onboard_external_project
from synodx.orchestration.projects.external_onboard_remote import _build_clone_command, _call_dns_resolver, _canonical_pinned_ip, _clean_remote_url, _cleanup_destination, _derive_dest_name, _ensure_public_ips, _extract_resolved_ips, _git_clone_env, _has_unsafe_text, _ip_is_disallowed, _parse_remote_url, _parse_scheme_url, _resolve_remote_ips, _run_clone, _validate_import_parent, _valid_remote_host, _verify_cloned_repo, import_remote_project

__all__ = [
    "ONBOARDING_RECEIPT_SCHEMA",
    "PROJECT_SNAPSHOT_SCHEMA",
    "REMOTE_IMPORT_RECEIPT_SCHEMA",
    "STANDARD_DOC_CANDIDATES",
    "ExternalOnboardingError",
    "import_remote_project",
    "inspect_allowed_project",
    "inspect_external_project",
    "onboard_external_project",
]
