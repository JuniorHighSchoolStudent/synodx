"""``dispatch`` subcommand: data-driven seat dispatch with a JSON receipt."""

import contextlib
import copy
import hashlib
import inspect
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

from .bootstrap_optimization_engine import (
    prepare_dispatch_l2_trial_snapshot, settle_dispatch_l2_trial_snapshot,
)
from .capability_evidence_ledger import (
    invalidate_from_outcome, mark_stale, read_valid_evidence,
    renew_evidence_on_invocation,
)
from .capability_evidence_policy import (
    change_driven_reprobe_enabled, passive_renewal_enabled,
    resolve_effective_dispatch_ttl, resolve_evidence_policy,
    with_dispatch_evidence_defaults,
)
from .capability_discovery_allocator import (
    ADVISORY_ROLE_RE, ROLE_RANK, execution_rank, is_audit_candidate_eligible,
)
from .capability_evidence_tiers import (
    ALLOWED_DEGRADED_AUDIT_TIERS, CURRENT_TIER_TAXONOMY_VERSION,
    derive_tier, normalize_capability_tier, pool_gate_allows,
    resolve_item_taxonomy_version,
)
from .cost_quota_policy import (
    CostQuotaPolicyError, derive_usage_total_tokens, estimate_usage_cost,
    resolve_model_pricing,
)
from .cost_routing_policy import resolve_config_credit
from .dispatch_analytics import (
    extract_markdown_heading_from_head, finalize_dispatch_telemetry_task,
    load_dispatch_telemetry, record_dispatch_telemetry,
    resolve_local_pricing_context, resolve_telemetry_project_id,
    sanitize_semantic_title,
)
from .dashboard_control_center_routes import run_control_center_scan
from .dispatch_executor_profile import (
    DispatchProfileError, capture_git_workspace_snapshot,
    compute_executor_fingerprint, effective_entry, evaluate_semantic_state,
    match_executor_profile, resolve_executor_execution_style,
    resolve_executor_role_fit, resolve_sensitive_read_isolation,
    semantic_failure_patterns, snapshots_content_differ,
    validate_executor_model_identity, validate_readonly_tool_access,
)
from .dispatch_plan_draft import (
    conflicting_args as plan_draft_conflicting_args, run_plan_draft,
)
from .dispatch_prompt import (DispatchPromptError, build_packaged_repo_context, compose_prompt,
    compose_prompt_with_blocks, dump_json_bytes, evaluate_executor_prompt_budget,
    load_task_prompt, prompt_record, reply_record, safe_wp_clarity_diagnostics, write_reply)
from .dispatch_quorum import resolve_audit_seats
from .dispatch_roster_audit import audit_preferred_roster_skips
from .dispatch_seats import build_selection_catalog, select_seats
from .interfaces.cli_dispatch_parser import (
    _normalize_structured_writeset_list, _normalize_structured_writeset_path,
    _parse_cli_write_set, _parse_probe_budget, _replace_cli_option,
    _strip_cli_option, _validate_execution_claim_args,
    register_dispatch_subcommand,
)
from .layered_config_manager import (DEFAULT_ADVISORY_SEATS_ENABLED, DEFAULT_ADVISORY_SEAT_COUNT,
    LayeredConfigError, compute_effective_governance_policy_digest,
    load_effective_config, load_public_prior_for_config, shortage_advisory_allowed)
from .mobile_task_executor import (
    TaskTurnError, load_turn_executors, run_declarative_executor,
)
from .paths import reject_reparse_chain, resolve_project_runtime_dir
from .process_env_policy import fold_env_key
from .process_tree_stop_proof import issue_bound_stop_proof
from .project_capability_matrix import fallback_runtime_paths, sync_project_capability_matrix
from .runtime_gc_admission import GcAdmissionError
from .runtime_gc_executor import RuntimeGcExecutionError, maybe_auto_gc_on_terminal
from .runtime_gc_policy import RuntimeGcPolicyError
from . import request_archive_compressor
from .runtime_usage_extractor import extract_runtime_token_usage
from .store_cost_quota_ledger import (
    load_cost_quota_policy_file, read_quota_ledger_summary, record_quota_consumption,
)
from .store_project_capability_matrix import (
    ProjectCapabilityMatrixError, clear_project_model_cooldown, encode_model_key,
    load_project_active_cooldowns, load_project_known_quota, load_project_pool_deficits,
    load_project_pool_usage, record_project_model_cooldown, record_project_pool_dispatch,
    resolve_project_matrix_path)
from .store_semantic_checkpoints import ProjectSemanticStoreError, read_execution_anchor
from .task_complexity_router import (
    COMPLEXITY_TO_ROLE, ESCALATION_CHAINS, parse_declared_complexity,
    resolve_exec_role_plan,
)
from .telemetry.dispatch_diagnostics_offload import (
    SchedulingEvidenceBudgetError, compact_dispatch_receipt_diagnostics)
from .trellis_dispatch_context import (
    TrellisPackageError, build_trellis_dispatch_context,
    compute_trellis_complexity_hint, load_trellis_package_snapshot,
    resolve_trellis_package, verify_trellis_prompt_write_set,
)
from . import dispatch_governance_gate as dgg
from .user_selection_policy import (
    SelectionPolicyError, UNKNOWN_FAMILY_SENTINELS, VALID_AUDIT_CONTEXT_MODES,
    VALID_AUDIT_PURPOSES, VALID_TASK_TRAITS,
    apply_user_selection_policy, evaluate_pool_role_allowed,
    normalize_cascade_routing_policy, normalize_family_tokens,
    normalize_prior_pool_usage, resolve_audit_capability_requirement,
    resolve_cascade_floor_plan, resolve_trait_min_rank)
from .model_selection_config_helper import (
    RoleModelBindingAmbiguousError, _role_binding_matches, filter_role_bound_options,
    parse_role_binding_target)
from .orchestration import (
    dispatch_title_resolver as _dtr,
    escalation_handoff as _eh,
    escalation_workspace as _ew,
    plan_binding_verifier as _pbv,
)

_RECEIPT_SCHEMA = 'dispatch-receipt/1'
_SCHEDULING_DECISION_SCHEMA = 'dispatch-scheduling-decision/1'
_PRE_LAUNCH_ERRORS = frozenset((
    'non_interactive_unsupported', 'executor_not_found', 'launch_failed_before_spawn'))
_ERRORS = (DispatchPromptError, DispatchProfileError, LayeredConfigError,
           CostQuotaPolicyError, TaskTurnError, ProjectCapabilityMatrixError,
           ProjectSemanticStoreError, OSError, ValueError)
_P1_POLICY_KEYS = (
    'cost_tolerance_ratio', 'cost_tolerance_abs',
    'advisory_paid_cost_cap_ratio', 'deficit_decay_half_life_sec',
    'deficit_clamp_max',
)


def _normalized_cli_families(values):
    return normalize_family_tokens(values)


def _p1_policy_kwargs(effective):
    source = effective if isinstance(effective, Mapping) else {}
    return {key: source[key] for key in _P1_POLICY_KEYS if key in source}


def _load_pool_deficits(root, kind):
    try:
        return load_project_pool_deficits(root, kind=kind)
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return {}


def _eligible_competing_for_seat(allocation, role):
    if not isinstance(allocation, Mapping) or not isinstance(role, str):
        return None
    mapping = allocation.get('eligible_competing_pools_by_seat')
    if not isinstance(mapping, Mapping):
        return None
    pools = mapping.get(role)
    if not isinstance(pools, (list, tuple)):
        return None
    cleaned = list(dict.fromkeys(
        pool.strip() for pool in pools
        if isinstance(pool, str) and pool.strip()))
    return cleaned or None


def _deficit_step_for_seat(allocation, role, selected_pool):
    pools = _eligible_competing_for_seat(allocation, role)
    if not pools or not isinstance(selected_pool, str) or selected_pool not in pools:
        return None
    return {'eligible_pools': list(pools), 'selected_pool': selected_pool}


def _infer_task_trait(receipt, args, task_prompt, effective=None) -> str | None:
    explicit = getattr(args, 'task_trait', None)
    if isinstance(explicit, str) and explicit.strip() in VALID_TASK_TRAITS:
        return explicit.strip()
    trellis = receipt.get('trellis_package') if isinstance(receipt, Mapping) else None
    if isinstance(trellis, Mapping):
        trait = trellis.get('task_trait')
        if isinstance(trait, str) and trait.strip() in VALID_TASK_TRAITS:
            return trait.strip()
    return None

_PACKAGED_HEADER_RE = re.compile(
    r'^\s*#{2,4}\s+.*(?:exclusive write set|allowed write set|独占写集)', re.IGNORECASE)
_SECTION_HEADER_RE = re.compile(r'^\s*#{1,4}\s')
_PACKAGED_BULLET_RE = re.compile(r'^\s*(?:[-*+]|\d+[.)])\s+')
_BACKTICK_RE = re.compile(r'`([^`\n]+)`')
_VERIFICATION_HEADER_RE = re.compile(r'^\s*#{2,4}\s+.*verification', re.IGNORECASE)
_ABS_PATH_RE = re.compile(r'`((?:[A-Za-z]:[\\/]|/)[^`\n]+)`')

def _packaged_rel(raw) -> str | None:
    """Normalize a backticked token into a safe relative path or reject it."""
    if not isinstance(raw, str):
        return None
    rel = raw.strip().replace('\\', '/')
    while rel.startswith('./'):
        rel = rel[2:]
    if not rel or rel.startswith('/') or rel.startswith('~') or ':' in rel:
        return None
    parts = rel.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return None
    if any(part.lower() == '.git' for part in parts):
        return None
    return rel

def _extract_packaged_write_set(prompt: str) -> list[str]:
    """Read the declared write-set section; unsafe or non-relative paths are dropped."""
    if not isinstance(prompt, str):
        return []
    write_set = []
    active = False
    for line in prompt.splitlines():
        if _PACKAGED_HEADER_RE.match(line):
            active = True
            continue
        if active and _SECTION_HEADER_RE.match(line):
            break
        if not active or not _PACKAGED_BULLET_RE.match(line):
            continue
        for raw in _BACKTICK_RE.findall(line):
            rel = _packaged_rel(raw)
            if rel is not None and rel not in write_set:
                write_set.append(rel)
    return write_set

def _resolve_work_workspace(prompt: str, root: Path, explicit: Path | None) -> Path:
    """Resolve a work workspace fail-closed, else detect a git worktree in prompt."""
    if explicit is not None:
        candidate = Path(explicit)
        if not candidate.is_dir():
            raise ValueError(f'work_workspace_not_directory: {candidate}')
        return candidate.resolve()
    if isinstance(prompt, str):
        target = Path(root).resolve()
        for raw in _ABS_PATH_RE.findall(prompt):
            candidate = Path(raw)
            if not candidate.is_dir() or not (candidate / '.git').exists():
                continue
            resolved = candidate.resolve()
            if resolved != target:
                return resolved
    return root

def _extract_packaged_workspace(prompt: str, root: Path, explicit: Path | None) -> Path:
    """Backwards-compatible alias for the unified work-workspace resolver."""
    return _resolve_work_workspace(prompt, root, explicit)

def _packaged_verify_cmd(prompt: str) -> str | None:
    """Find a backticked unittest command under a Verification section."""
    if not isinstance(prompt, str):
        return None
    active = False
    for line in prompt.splitlines():
        if _VERIFICATION_HEADER_RE.match(line):
            active = True
            continue
        if active and _SECTION_HEADER_RE.match(line):
            break
        if not active:
            continue
        for token in _BACKTICK_RE.findall(line):
            lowered = token.lower()
            if 'python' in lowered and '-m' in token and 'unittest' in token:
                return token
    return None

def _packaged_commit_message(prompt: str) -> str | None:
    """Find a backticked commit message, searching only after ``with message:``."""
    if not isinstance(prompt, str):
        return None
    marker = 'with message:'
    lines = prompt.splitlines()
    for index, line in enumerate(lines):
        at = line.lower().find(marker)
        if at < 0:
            continue
        for token in _BACKTICK_RE.findall(line[at + len(marker):]):
            if token.strip():
                return token.strip()
        for nearby in lines[index + 1:index + 3]:
            for token in _BACKTICK_RE.findall(nearby):
                if token.strip():
                    return token.strip()
    return None

def _extract_packaged_verify_and_commit(prompt, explicit_verify, explicit_commit,
                                         explicit_msg, declared_write_set=None):
    """Resolve verification/commit values from CLI first, then from prompt hints."""
    verify = explicit_verify if explicit_verify is not None else _packaged_verify_cmd(prompt)
    want_commit = bool(explicit_commit)
    message = explicit_msg
    requested_from_prompt = False
    if message is None:
        message = _packaged_commit_message(prompt)
        requested_from_prompt = message is not None
    if requested_from_prompt and (declared_write_set or _extract_packaged_write_set(prompt)):
        want_commit = True
    return verify, want_commit, message

def _inline_context_rels(args, exec_root: Path, write_set) -> list[str]:
    """Relative inline files that live under exec_root and are not already writable."""
    rels = []
    try:
        root = Path(exec_root).resolve()
    except OSError:
        return rels
    for item in (getattr(args, 'inline_file', None) or []):
        path = Path(item)
        if not path.is_file():
            continue
        try:
            relative = path.resolve().relative_to(root)
        except ValueError:
            continue
        rel = _packaged_rel(str(relative))
        if rel is not None and rel not in write_set and rel not in rels:
            rels.append(rel)
    return rels

def _adapt_packaged_patch_runnable(runnable: dict, prompt: str, root: Path,
                                   args=None, declared_write_set=None,
                                   exec_root=None) -> tuple[dict, Path]:
    """Resolve work workspace and bridge packaged-patch executors unchanged."""
    if exec_root is None:
        exec_root = _resolve_work_workspace(
            prompt, root, getattr(args, 'work_workspace', None))
    else:
        exec_root = Path(exec_root).resolve()
    if not isinstance(runnable, dict):
        return runnable, exec_root
    boundary = runnable.get('capability_boundary')
    argv = runnable.get('argv_template')
    if not isinstance(boundary, dict) or not isinstance(argv, list):
        return runnable, exec_root
    if boundary.get('execution_style') != 'packaged_context_patch_apply':
        return runnable, exec_root
    if 'patch-apply-exec' not in argv or '--' not in argv:
        return runnable, exec_root
    write_set = (list(declared_write_set) if declared_write_set
                 else _extract_packaged_write_set(prompt))
    split = argv.index('--')
    prefix = list(argv[:split])
    extra = []
    if '--allow-path' not in prefix:
        for rel in write_set:
            extra.extend(('--allow-path', rel))
    if '--context-file' not in prefix:
        for rel in write_set:
            if (exec_root / rel).is_file():
                extra.extend(('--context-file', rel))
    for rel in _inline_context_rels(args, exec_root, write_set):
        extra.extend(('--context-file', rel))
    explicit_verify = getattr(args, 'verify_cmd', None)
    vcmd, want_commit, cmsg = _extract_packaged_verify_and_commit(
        prompt, explicit_verify,
        getattr(args, 'commit_work', False), getattr(args, 'commit_message', None),
        declared_write_set=declared_write_set)
    if isinstance(explicit_verify, str) and explicit_verify.strip():
        # P3-R1-006: the packaged executor only patches. An explicit verify
        # command is run exactly once by dispatch_command itself so its raw
        # exit code (e.g. 7) reaches the receipt instead of a wrapper's 1.
        prefix = _strip_cli_option(prefix, '--verify-cmd')
    elif vcmd:
        prefix = _replace_cli_option(prefix, '--verify-cmd', vcmd)
    if write_set:
        if want_commit and '--commit' not in prefix:
            extra.append('--commit')
        if cmsg and '--commit-message' not in prefix:
            extra.extend(('--commit-message', cmsg))
    adapted = dict(runnable)
    adapted['argv_template'] = [*prefix, *extra, *argv[split:]]
    return adapted, exec_root

def _roles(value: str) -> tuple:
    return tuple(part.strip() for part in str(value).split(',') if part.strip())




def _resolve_probe_budget(args, effective) -> int | None:
    explicit, provided = _parse_probe_budget(getattr(args, 'probe_budget', None))
    all_pools = bool(getattr(args, 'probe_all_pools', False))
    if provided and all_pools:
        raise ValueError('conflicting_probe_budget_flags')
    if all_pools:
        return None
    if provided:
        return explicit
    configured = effective.get('probe_budget_per_dispatch', 4)
    if isinstance(configured, bool) or not isinstance(configured, int) or configured < 0:
        raise LayeredConfigError('probe_budget_per_dispatch_invalid')
    return configured


def _json_safe_probe_budget(summary):
    if not isinstance(summary, Mapping):
        return None
    result = {}
    for key, value in summary.items():
        if isinstance(value, (set, frozenset)):
            result[key] = sorted(str(item) for item in value)
        elif isinstance(value, (list, tuple)):
            result[key] = [item for item in value
                           if isinstance(item, (str, int, float, bool)) or item is None]
        elif isinstance(value, (str, int, float, bool)) or value is None:
            result[key] = value
    return result


def _relative_path(path, root) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def _audit_required_text(value, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(code)
    return value.strip()


def _audit_expected_verdict(role: str) -> str:
    if role == 'SUP' or role.startswith('SUP-'):
        return 'SUPPORT'
    if role == 'REVIEW' or role.startswith('REVIEW-'):
        return 'PASS'
    if ADVISORY_ROLE_RE.match(role):
        return 'ADVISORY_PASS'
    raise ValueError('invalid_audit_seat_role')


_AUDIT_VERDICT_BY_ROLE = {
    'PASS': ('PASS', 'CHANGES_REQUESTED'),
    'SUPPORT': ('SUPPORT', 'BLOCK'),
    'ADVISORY_PASS': ('PASS', 'CLEAR', 'CONCERNS'),
}


def _parse_audit_verdict(reply: str, expected: str) -> str:
    """Return the honest first-line verdict; only an absent/mismatched line fails.

    A rejection verdict (``CHANGES_REQUESTED`` / ``BLOCK``) is a successful
    read-only audit execution: the receipt stays ``dispatched`` and the
    governance gate, not this parser, rejects non-PASS/non-SUPPORT verdicts.
    """
    if not isinstance(reply, str):
        raise ValueError('audit_verdict_invalid')
    lines = [line.strip() for line in reply.splitlines() if line.strip()]
    if not lines:
        raise ValueError('audit_verdict_missing')
    allowed = _AUDIT_VERDICT_BY_ROLE.get(expected)
    if not allowed:
        raise ValueError('audit_verdict_invalid')
    first = lines[0]
    prefix = 'ADVISORY_VERDICT: ' if expected == 'ADVISORY_PASS' else 'VERDICT: '
    for verdict in allowed:
        if first == f'{prefix}{verdict}':
            return verdict
    raise ValueError('audit_verdict_invalid')

def _effective_tainted_families(receipt: Mapping, selection: Mapping | None = None) -> list[str]:
    """Sorted union of author, allocation, seats, trace and cumulative exec families."""
    chosen = selection if isinstance(selection, Mapping) else {}
    allocation = chosen.get('allocation')
    if not isinstance(allocation, Mapping):
        allocation = receipt.get('allocation')
    seats = chosen.get('exec_seats')
    if not isinstance(seats, list):
        selected_seats = receipt.get('seats')
        seats = (selected_seats.get('execution')
                 if isinstance(selected_seats, Mapping) else None)
    groups = (
        receipt.get('author_families'),
        allocation.get('tainted_families') if isinstance(allocation, Mapping) else None,
        (chosen.get('allocation') or {}).get('tainted_families')
        if isinstance(chosen.get('allocation'), Mapping) else None,
        (receipt.get('allocation') or {}).get('tainted_families')
        if isinstance(receipt.get('allocation'), Mapping) else None,
        receipt.get('cumulative_exec_families'),
    )
    families = set()
    for group in groups:
        if isinstance(group, str):
            group = [group]
        for item in group or ():
            if isinstance(item, str) and item.strip():
                families.add(item.strip())
    for seat in seats or ():
        if isinstance(seat, Mapping):
            family = seat.get('family')
            if isinstance(family, str) and family.strip():
                families.add(family.strip())
    trace = receipt.get('escalation_trace')
    for entry in trace or ():
        if isinstance(entry, Mapping):
            family = entry.get('origin_family')
            if isinstance(family, str) and family.strip():
                families.add(family.strip())
    return sorted(families)


def _base_receipt(args, root, quorum, prompt, materials, policy,
                  policy_meta=None) -> dict:
    author_families = sorted(_normalized_cli_families(getattr(args, 'author_family', None)))
    cli_ttl = getattr(args, 'evidence_ttl_seconds', None)
    if not isinstance(policy_meta, Mapping):
        _, policy_meta = with_dispatch_evidence_defaults(
            policy, cli_ttl_seconds=cli_ttl)
    config_ttl = policy.get('ttl_seconds') if isinstance(policy, Mapping) else None
    return {
        'schema': _RECEIPT_SCHEMA, 'status': 'dispatched', 'project_root': str(root),
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'exec_roles': list(_roles(args.exec_roles)),
        'author_families': author_families,
        'effective_tainted_families': list(author_families),
        'cumulative_exec_families': [],
        'quorum': quorum, 'seats': {'execution': [], 'audit': []},
        'prompt': prompt, 'materials': materials,
        'evidence_ttl': {'cli_arg_seconds': cli_ttl,
                         'config_ttl_seconds': config_ttl,
                         'effective_ttl_seconds': policy_meta.get('effective_ttl_seconds'),
                         'source': policy_meta.get('ttl_source')},
        'retests': [], 'gate_summary': {'deselected': [], 'disabled_pools': []},
        'skipped': {}, 'cost_routing': None, 'execution': None, 'output': None,
        'allocation': None, 'prior_pool_usage': None, 'pool_usage_recorded': None,
        'warnings': [], 'probe_budget': None}

def _use_global_probe_fallbacks(root) -> bool:
    base = resolve_project_runtime_dir(root)
    return (not (base / 'model-probes.json').is_file()
            and not (base / 'discovered-models.json').is_file())

def _use_global_executor_fallbacks(root) -> bool:
    return not (resolve_project_runtime_dir(root) / 'turn-executors.json').is_file()

def _use_global_fallbacks(root) -> bool:
    return _use_global_probe_fallbacks(root)

def _load_executors(args, root, use_fallbacks):
    if args.executors is not None:
        return load_turn_executors(root, executors_path=args.executors)
    fallbacks = fallback_runtime_paths('turn-executors.json', target_root=root) if use_fallbacks else ()
    return load_turn_executors(root, fallback_paths=fallbacks)

def _scan_project(root, effective, use_fallbacks) -> dict:
    probes = fallback_runtime_paths('model-probes.json', target_root=root) if use_fallbacks else ()
    return run_control_center_scan(root, effective_config=effective, fallback_probe_paths=probes)

def _quota_entry(row) -> dict:
    if not isinstance(row, dict):
        raise ValueError('quota_evidence_invalid')
    pool, model = row.get('pool'), row.get('model')
    quota, cost = row.get('quota_exhausted'), row.get('credit_multiplier')
    if (not isinstance(pool, str) or not pool.strip() or not isinstance(model, str)
            or not model.strip() or type(quota) is not bool):
        raise ValueError('quota_evidence_invalid')
    if cost is not None and (isinstance(cost, bool) or not isinstance(cost, (int, float))
                             or not math.isfinite(cost) or cost < 0):
        raise ValueError('quota_evidence_invalid')
    return {'quota_exhausted': quota, 'credit_multiplier': cost}

def _quota_evidence(path) -> dict:
    """Parse caller-declared quota/cost rows; missing cost stays None, bad files fail closed."""
    if path is None:
        return {}
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    rows = raw.get('entries') if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError('quota_evidence_invalid')
    evidence = {}
    for row in rows:
        evidence[(str(row['pool']).strip(), str(row['model']).strip())] = _quota_entry(row)
    return evidence

def _resolve_quota(args, root) -> tuple[dict, dict]:
    if args.quota_evidence is not None:
        quota = _quota_evidence(args.quota_evidence)
        return quota, {'file': str(args.quota_evidence), 'declared_entries': len(quota)}
    try:
        quota = load_project_known_quota(root, include_credit_metadata=True)
    except TypeError:
        quota = load_project_known_quota(root)
    return quota, {'file': str(resolve_project_matrix_path(root)) if quota else None, 'declared_entries': len(quota)}

def _prior_pool_usage(args, root) -> tuple[dict, dict, str]:
    if args.prior_pool_usage is not None:
        raw = json.loads(Path(args.prior_pool_usage).read_text(encoding='utf-8'))
        return normalize_prior_pool_usage(raw), {}, 'explicit'
    return (load_project_pool_usage(root, kind='exec'),
            load_project_pool_usage(root, kind='audit'), 'persisted')

def _enforce_default(policy) -> bool:
    """Dispatch path default: exec tier must not exceed audit tier."""
    return policy.get('enforce_exec_le_audit') is None

def _enforce_audit_evidence(policy) -> dict:
    """Declared config switch vs effective boolean and its source, kept visible."""
    declared = policy.get('enforce_exec_le_audit')
    effective = True if _enforce_default(policy) else bool(declared)
    return {'declared': None if _enforce_default(policy) else declared, 'effective': effective,
            'source': 'dispatch_default' if _enforce_default(policy) else 'config'}

def _quorum_hold(receipt, quorum) -> tuple[dict, int]:
    return {**receipt, 'status': 'hold',
            'hold': {'code': 'quorum_undeclared',
                     'message': 'quorum fields missing from effective config',
                     'gaps': quorum.get('gaps', ['quorum_undeclared'])}}, 1

def _receipt_extras(receipt, policy, quota_info) -> None:
    enforce = _enforce_audit_evidence(policy)
    receipt['enforce_exec_le_audit_declared'] = enforce['declared']
    receipt['enforce_exec_le_audit_effective'] = enforce['effective']
    receipt['enforce_exec_le_audit_source'] = enforce['source']
    receipt['quota_evidence'] = quota_info

def _sync_cli_matrix(root: Path) -> None:
    try:
        sync_project_capability_matrix(root, use_global_fallbacks=True, verify_live_config=True)
    except ProjectCapabilityMatrixError as exc:
        if exc.code != 'stale_config_digest':
            raise

def _load_active_cooldowns(root, now_ts) -> dict:
    """Active cooldowns for seat filtering; storage errors degrade to no filter."""
    try:
        return load_project_active_cooldowns(root, now_ts=now_ts)
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        return {}

def _seat_credit_multiplier(exec_seat, allocation, role):
    """Prefer the seat's own cost, falling back to its allocation row (0.0 kept)."""
    val = exec_seat.get('credit_multiplier') if isinstance(exec_seat, Mapping) else None
    if val is None:
        assignments = allocation.get('exec_assignments') if isinstance(allocation, Mapping) else None
        row = assignments.get(role) if isinstance(assignments, Mapping) else None
        val = row.get('credit_multiplier') if isinstance(row, Mapping) else None
    if isinstance(val, bool):
        return None
    return val


def _valid_delta(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _quota_delta(pool_cfg, token_usage, cost_estimate, credit_multiplier) -> float | None:
    unit = pool_cfg.get('period_unit') if isinstance(pool_cfg, Mapping) else None
    if unit == 'requests':
        raw = 1.0
    elif unit == 'credits':
        raw = credit_multiplier
    elif unit == 'usd':
        raw = (cost_estimate or {}).get('cost_usd')
    elif unit == 'tokens':
        raw = derive_usage_total_tokens(token_usage if isinstance(token_usage, Mapping) else {})
    else:
        raw = None
    return _valid_delta(raw)


def _maybe_record_quota(root, args, policy_bundle, exec_seat, allocation, role,
                        dispatch_id, attempt_index, finish_ts, token_usage,
                        cost_estimate) -> None:
    if getattr(args, 'no_record_usage', False):
        return
    if not isinstance(policy_bundle, Mapping) or policy_bundle.get('loaded') is not True:
        return
    policies = (policy_bundle.get('policy') or {}).get('pool_quota_policies') or {}
    pool_cfg = policies.get(exec_seat.get('pool'))
    if not isinstance(pool_cfg, Mapping):
        return
    credit_multiplier = _seat_credit_multiplier(exec_seat, allocation, role)
    delta = _quota_delta(pool_cfg, token_usage, cost_estimate, credit_multiplier)
    if delta is None:
        return
    period_key = time.strftime('%Y-%m', time.gmtime(finish_ts))
    try:
        record_quota_consumption(
            root, pool=exec_seat['pool'], account_id=pool_cfg.get('account_id') or 'default',
            period_key=period_key, dispatch_id=dispatch_id, attempt_index=attempt_index,
            delta=float(delta))
    except (OSError, ValueError):
        pass


def _record_attempt_post(args, root, exec_seat, exec_block, *, current_role, plan,
                         dispatch_id, attempt_index, finish_ts, allocation=None,
                         token_usage=None, cost_estimate=None, scheduling_decision=None,
                         project_id=None, policy_bundle=None, policy_digest=None,
                         source_kind='cli_dispatch', wp_id=None, plan_id=None,
                         plan_anchor_digest=None, task_terminal=None,
                         cancelled=None, semantic_titles=None,
                         record_cooldown=True, verification=None, mismatch=False,
                         task_trait=None, executor_fingerprint=None,
                         attempt_started_at_ms=None, attempt_finished_at_ms=None) -> None:
    """Best-effort cooldown lifecycle, telemetry and quota consumption for one attempt."""
    semantic_ok = exec_block.get('semantic_state') == 'ok'
    verify_rec = verification if isinstance(verification, Mapping) else None
    verify_failed = isinstance(verify_rec, Mapping) and verify_rec.get('status') == 'failed'
    mismatch = bool(mismatch)
    decision = scheduling_decision
    decision_fields = {
        'task_trait': task_trait,
        'invocation_ok': semantic_ok,
        'verification_ok': (None if not isinstance(verify_rec, Mapping)
                            else verify_rec.get('status') == 'passed'),
        'executor_fingerprint': executor_fingerprint,
    }
    if isinstance(decision, dict):
        decision.update(decision_fields)
    elif isinstance(decision, Mapping):
        decision = {**decision, **decision_fields}
    if getattr(args, 'no_record_usage', False):
        return
    timed_out = bool(exec_block.get('killed_tree') or exec_block.get('stall_reason')
                     or 'timeout' in str(exec_block.get('error_code') or '').lower())
    verify_capability_failure = bool(semantic_ok and not mismatch and verify_failed)
    if record_cooldown and not verify_capability_failure:
        try:
            if semantic_ok:
                clear_project_model_cooldown(root, exec_seat['pool'], exec_seat['model'],
                                             now_ts=finish_ts)
            else:
                err_code = str(exec_block.get('error_code') or '')
                reason = ('capacity_exhausted' if err_code == 'capacity_exhausted'
                          else 'hang' if exec_block.get('stall_reason')
                          else 'timeout' if timed_out else 'consecutive_failures')
                record_project_model_cooldown(root, exec_seat['pool'], exec_seat['model'],
                                              reason=reason, now_ts=finish_ts)
        except (ProjectCapabilityMatrixError, OSError, ValueError):
            pass
    credit_multiplier = _seat_credit_multiplier(exec_seat, allocation, current_role)
    estimate_source = (cost_estimate or {}).get('cost_source')
    cost_source = exec_seat.get('cost_source') or (
        estimate_source if estimate_source not in (None, 'unknown') else None)
    telemetry_ok = bool(semantic_ok and not mismatch and not verify_failed)
    telemetry_error = ('verification_failed' if verify_capability_failure
                       else exec_block.get('error_code'))
    try:
        record_dispatch_telemetry(
            root, pool=exec_seat['pool'], model=exec_seat['model'], role=current_role,
            ok=telemetry_ok, semantic_state=exec_block.get('semantic_state'),
            error_code=telemetry_error, timed_out=timed_out,
            duration_ms=exec_block.get('duration_ms'),
            credit_multiplier=credit_multiplier,
            complexity=(plan.get('classification') or {}).get('complexity'),
            initial_role=(plan['initial_roles'][0] if plan.get('initial_roles')
                          else current_role),
            escalated=(attempt_index > 1), dispatch_id=dispatch_id,
            attempt_index=attempt_index, now_ts=finish_ts,
            project_id=project_id, anchor_id=getattr(args, 'anchor_id', None),
            origin_family=exec_seat.get('family'), token_usage=token_usage,
            cost_estimate=cost_estimate, scheduling_decision=decision,
            slice_id=getattr(args, 'slice_id', None),
            cost_source=cost_source, policy_digest=policy_digest,
            source_kind=source_kind, wp_id=wp_id, plan_id=plan_id,
            plan_anchor_digest=plan_anchor_digest, task_terminal=task_terminal,
            cancelled=cancelled,
            task_title=(semantic_titles or {}).get("task_title"),
            wp_title=(semantic_titles or {}).get("wp_title"),
            slice_title=(semantic_titles or {}).get("slice_title"),
            started_at_ms=attempt_started_at_ms,
            finished_at_ms=attempt_finished_at_ms)
    except (OSError, ValueError):
        pass
    _maybe_record_quota(
        root, args, policy_bundle, exec_seat, allocation, current_role, dispatch_id,
        attempt_index, finish_ts, token_usage, cost_estimate)

def _execution_claim_hold(args, selection, receipt, effective):
    """Hold before any executor call when the claimed exec seat is not selected."""
    try:
        from .dispatch_wave import guard_launch
    except ImportError:
        guard_launch = None
    if guard_launch is not None:
        guard_launch(args)
    expected_profile = getattr(args, 'expected_exec_profile', None)
    if expected_profile is None:
        return None
    expected_role = getattr(args, 'expected_exec_role', None)
    available = selection.get('ok') is True
    seats = selection.get('exec_seats')
    seat = (seats[0] if (available and isinstance(seats, list) and len(seats) == 1
                         and isinstance(seats[0], Mapping)) else None)
    selected_profile = seat.get('profile_id') if seat is not None else None
    selected_role = seat.get('role') if seat is not None else None
    matched = None
    if seat is not None:
        matched = bool(
            isinstance(selected_profile, str)
            and isinstance(selected_role, str)
            and selected_profile == expected_profile
            and selected_role == expected_role)
    credit_multiplier = _selected_exec_cost(selection) if seat is not None else None
    routing = selection.get('package_routing')
    routing = routing if isinstance(routing, Mapping) else {}
    receipt['execution_claim_check'] = {
        'enabled': True,
        'expected_profile': expected_profile,
        'expected_role': expected_role,
        'selected_profile': selected_profile,
        'selected_role': selected_role,
        'matched': matched,
        'cost_balance_mode': effective.get('cost_balance_mode'),
        'credit_multiplier': credit_multiplier,
        'selection_status': 'selected' if available else 'unavailable',
        'eligible_exec_roles': routing.get('eligible_exec_roles'),
        'candidates': routing.get('candidates'),
        'gate_summary': selection.get('gate_summary') or {},
        'skipped': selection.get('skipped') or {},
        'uncovered_enabled_pools': list(
            selection.get('uncovered_enabled_pools') or []),
    }
    if matched or not available:
        return None
    return {'code': 'execution_claim_mismatch',
            'message': 'execution claim mismatch',
            'gaps': ['execution_claim_mismatch']}


def _selection_hold(selection) -> dict | None:
    """Normalize a hold reason, including an ok selection with no exec seat."""
    if not selection['ok']:
        return selection['hold']
    if not selection.get('exec_seats'):
        return {'code': 'execution_seat_missing',
                'message': 'no execution seat allocated', 'gaps': []}
    return None

def _next_now_ts(args, now_ts, attempt_index) -> int:
    return int(time.time()) if args.now_ts is None else args.now_ts + attempt_index

def _accepts_keyword(function, name) -> bool:
    target = getattr(function, 'side_effect', None)
    if callable(target) and not (
            isinstance(target, type) and issubclass(target, BaseException)):
        function = target
    try:
        params = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


def _effective_ts(args, *, min_ts=None, step_now_ts=None) -> int:
    raw = getattr(args, 'now_ts', None) if args is not None else None
    if raw is not None:
        return int(step_now_ts) if step_now_ts is not None else int(raw)
    return max(min_ts or 0, int(step_now_ts or 0), int(time.time()))


def _post_invocation_evidence(root, *, pool, model, tier, outcome, semantic_state,
                              verdict_ok, policy, dispatch_policy, ttl_seconds,
                              ttl_source, invoked_at, completed_at,
                              executor_fingerprint) -> tuple[dict, dict | None]:
    outcome_map = outcome if isinstance(outcome, Mapping) else {}
    if (outcome_map.get('cancelled') is True
            or outcome_map.get('error_code') == 'cancelled_by_user'):
        return {'renewed': False, 'reason': 'cancelled_by_user'}, None
    raw_inv = outcome_map.get('evidence_invalidation')
    l4_inv = dict(raw_inv) if isinstance(raw_inv, Mapping) else None
    observed_raw = outcome_map.get('observed_model_id')
    observed = (observed_raw.strip()
                if isinstance(observed_raw, str) and observed_raw.strip() else None)
    if observed is not None and observed != model:
        renewal = {'renewed': False, 'reason': 'observed_model_mismatch',
                   'expected_model': model, 'observed_model_id': observed}
        if l4_inv is not None:
            return renewal, {**l4_inv, 'observed_model_mismatch': observed}
        reason = f'observed_model_mismatch:{observed}'
        try:
            res = mark_stale(root, pool=pool, model=model, reason=reason,
                             now_ts=completed_at, evidence_tier=tier)
        except (OSError, ValueError, TypeError) as err:
            invalidation = {
                'invalidated': False, 'attempted': True, 'reason': reason,
                'marked_at': None, 'observed_model_mismatch': observed,
                'error': f'{type(err).__name__}:{err}'}
            return renewal, invalidation
        marked_at = (res.get('marked_at', completed_at)
                     if isinstance(res, Mapping) else completed_at)
        invalidation = {'invalidated': True, 'attempted': True, 'reason': reason,
                        'marked_at': marked_at,
                        'observed_model_mismatch': observed}
        if isinstance(res, Mapping) and res.get('evidence_tier') is not None:
            invalidation['evidence_tier'] = res.get('evidence_tier')
        return renewal, invalidation
    ok = outcome_map.get('ok') is True
    if not (ok and semantic_state == 'ok' and verdict_ok):
        if l4_inv is not None:
            return {'renewed': False, 'reason': f'invocation_{semantic_state}'}, l4_inv
        if ok and semantic_state == 'semantic_error':
            inv = invalidate_from_outcome(
                root, pool=pool, model=model, outcome=outcome_map,
                policy=dispatch_policy, now_ts=completed_at,
                semantic_state='semantic_error', evidence_tier=tier)
            invalidation = None
            if isinstance(inv, Mapping):
                invalidation = {
                    'invalidated': bool(inv.get('invalidated', True)),
                    'attempted': True, 'reason': inv.get('reason'),
                    'marked_at': inv.get('marked_at')}
                if inv.get('error'):
                    invalidation['error'] = inv['error']
            return ({'renewed': False, 'reason': 'invocation_semantic_error'},
                    invalidation)
        return {'renewed': False, 'reason': f'invocation_{semantic_state}'}, None
    enabled, source = passive_renewal_enabled(policy)
    if not enabled:
        return {'renewed': False, 'reason': 'disabled_by_policy',
                'source': source}, None
    try:
        renewal = renew_evidence_on_invocation(
            root, pool=pool, model=model, evidence_tier=tier,
            now_ts=completed_at, ttl_seconds=ttl_seconds,
            invoked_at=invoked_at, executor_fingerprint=executor_fingerprint)
    except (OSError, ValueError) as error:
        return {'renewed': False, 'reason': f'renewal_error:{error}'}, None
    renewal = dict(renewal) if isinstance(renewal, Mapping) else {'renewed': False}
    renewal['ttl_seconds'] = ttl_seconds
    renewal['ttl_source'] = ttl_source
    return renewal, None


def _attempt_launch_record(attempt_id, exec_root, root) -> dict:
    return {'attempt_id': attempt_id, 'session_id': None, 'lease_epoch': None,
            'worktree_path': str(exec_root), 'project_root': str(root)}


def _policy_global_dir(config_view=None) -> Path | None:
    view = config_view if isinstance(config_view, Mapping) else {}
    raw = view.get('global_path')
    return Path(raw).parent if raw else None


def _freeze_pricing_context(root, bundle, config_view=None) -> dict:
    view = config_view if isinstance(config_view, Mapping) else {}
    effective = view.get('effective') if isinstance(view.get('effective'), Mapping) else None
    ctx = resolve_local_pricing_context(
        root, effective=effective,
        global_config_path=view.get('global_path') or None,
        policy_file=bundle)
    bundle['effective_pricing_table'] = ctx['pricing_table']
    bundle['allow_prior_fallback'] = ctx['allow_prior_fallback']
    bundle['pricing_catalog_status'] = ctx['pricing_catalog_status']
    bundle['pricing_catalog_digest'] = ctx['pricing_catalog_digest']
    return bundle


def _load_policy_context(root, config_view=None) -> tuple[dict, frozenset]:
    bundle = load_cost_quota_policy_file(root, global_dir=_policy_global_dir(config_view))
    bundle['public_prior'] = _load_public_prior(root, config_view or {})
    _freeze_pricing_context(root, bundle, config_view)
    summary = read_quota_ledger_summary(root, policy=bundle['policy'])
    low_pools = frozenset(summary.get('quota_low_pools') or ())
    return bundle, low_pools


def _recent_telemetry(root) -> list:
    try:
        records, _ = load_dispatch_telemetry(
            root, exclude_source_kinds=('watched_exec',))
        return records
    except (OSError, ValueError):
        return []


# Re-exported from synodx.orchestration.plan_binding_verifier (L4).
_plan_text = _pbv._plan_text
_inside_root = _pbv._inside_root
_plan_receipt_candidates = _pbv._plan_receipt_candidates
_load_approved_receipt = _pbv._load_approved_receipt
_resolve_approved_plan_binding = _pbv._resolve_approved_plan_binding
_safe_read_bounded_head = _pbv._safe_read_bounded_head
_safe_request_subdirs = _pbv._safe_request_subdirs
_ledger_has_plan = _pbv._ledger_has_plan
_plan_request_dirs = _pbv._plan_request_dirs
_request_ledger_paths = _pbv._request_ledger_paths
_ledger_plan_digests = _pbv._ledger_plan_digests
_matching_plans_by_digest = _pbv._matching_plans_by_digest
_unique_plan_by_digest = _pbv._unique_plan_by_digest
_load_manifest = _pbv._load_manifest
_manifest_binding_for_dir = _pbv._manifest_binding_for_dir
_request_dirs_for_slice = _pbv._request_dirs_for_slice
_plan_by_approved_manifest = _pbv._plan_by_approved_manifest

# Re-exported from synodx.orchestration.dispatch_title_resolver (L4).
_strip_file_count = _dtr._strip_file_count
_extract_plan_titles = _dtr._extract_plan_titles
_hit_request_dir = _dtr._hit_request_dir
_resolve_exact_plan_titles = _dtr._resolve_exact_plan_titles
_dispatch_task_file_path = _dtr._dispatch_task_file_path
_resolve_dispatch_semantic_titles = _dtr._resolve_dispatch_semantic_titles
_load_execution_anchor = _dtr._load_execution_anchor


def _roster_audit(selection, effective, anchor_intent, recent_records, args):
    chosen = selection if isinstance(selection, Mapping) else {}
    selected_profiles = chosen.get('selected_profiles')
    if not selected_profiles:
        selected_profiles = [*(chosen.get('exec_seats') or ()),
                             *(chosen.get('audit_seats') or ())]
    return audit_preferred_roster_skips(
        chosen.get('selection_diagnostics') or {},
        effective,
        selected_profiles=selected_profiles,
        anchor_intent=anchor_intent,
        recent_telemetry=recent_records,
        project_id=effective.get('project_id'),
        anchor_id=getattr(args, 'anchor_id', None),
        drift_policy=effective.get('roster_drift_policy'))


def _scheduling_decision(why, audit, policy_bundle, selection=None, warnings=None,
                         task_trait=None) -> dict:
    audit_map = audit if isinstance(audit, Mapping) else {}
    bundle = policy_bundle if isinstance(policy_bundle, Mapping) else {}
    chosen = selection if isinstance(selection, Mapping) else {}
    decision = {
        'schema': _SCHEDULING_DECISION_SCHEMA,
        'why': why,
        'skipped_preferred_models': list(audit_map.get('skipped_preferred_models') or []),
        'roster_drift_alerts': list(audit_map.get('roster_drift_alerts') or []),
        'utilization_window': audit_map.get('utilization_window') or {},
        'cost_quota_policy_digest': bundle.get('policy_digest'),
        'cost_quota_policy_source': bundle.get('source'),
        'uncovered_enabled_pools': list(chosen.get('uncovered_enabled_pools') or []),
        'probe_budget': _json_safe_probe_budget(chosen.get('probe_budget')),
    }
    if task_trait is not None:
        decision['task_trait'] = task_trait
    if warnings is not None:
        decision['warnings'] = list(warnings)
    return decision


def _decision_for(why, selection, effective, anchor_intent, recent_records, args,
                  policy_bundle, warnings=None, task_trait=None) -> dict:
    audit = _roster_audit(selection, effective, anchor_intent, recent_records, args)
    decision = _scheduling_decision(
        why, audit, policy_bundle, selection, warnings, task_trait=task_trait)
    decision['task_trait'] = task_trait
    return decision


def _stop_proof_qualified(proof) -> bool:
    if not isinstance(proof, Mapping):
        return False
    if proof.get('qualified_stop_proven') is not True:
        return False
    try:
        checked = int(proof.get('checked_count') or 0)
    except (TypeError, ValueError):
        return False
    return checked >= 1


def _attempt_not_started(task_status, outcome) -> bool:
    if task_status == 'non_interactive_unsupported':
        return True
    if not isinstance(outcome, Mapping):
        return True
    if outcome.get('process_spawned') is False:
        return True
    return outcome.get('error_code') in _PRE_LAUNCH_ERRORS


def _load_public_prior(root, config_view):
    effective = config_view.get('effective') if isinstance(config_view, Mapping) else {}
    return load_public_prior_for_config(root, effective or {})


def _seat_model(seat) -> str:
    if not isinstance(seat, Mapping):
        return ''
    model = seat.get('model') or seat.get('model_id')
    return model if isinstance(model, str) else ''


def _estimate_attempt_cost(token_usage, exec_seat, policy_bundle) -> dict:
    bundle = policy_bundle if isinstance(policy_bundle, Mapping) else {}
    policy = bundle.get('policy') if isinstance(bundle.get('policy'), Mapping) else {}
    pricing = bundle.get('effective_pricing_table')
    if not isinstance(pricing, Mapping):
        pricing = policy.get('model_pricing_table')
    allow_prior = bundle.get('allow_prior_fallback') is not False
    prior = bundle.get('public_prior') if allow_prior else None
    pool = exec_seat.get('pool') if isinstance(exec_seat, Mapping) else None
    model = _seat_model(exec_seat)
    entry, source = resolve_model_pricing(
        pricing, model, pool=pool, prior=prior, allow_prior_fallback=allow_prior)
    if entry is None:
        return estimate_usage_cost(token_usage, '', {})
    key = f"{pool}:{model}" if pool and model else model
    estimate = dict(estimate_usage_cost(token_usage, key, {key: entry}))
    if estimate.get('cost_usd') is not None:
        estimate['cost_source'] = source
    return estimate


def _attempt_usage_cost(outcome, exec_seat, policy_bundle) -> tuple[dict, dict]:
    source = outcome if isinstance(outcome, Mapping) else {}
    token_usage = extract_runtime_token_usage(source.get('stdout'), source.get('stderr'))
    cost_estimate = _estimate_attempt_cost(token_usage, exec_seat, policy_bundle)
    return token_usage, cost_estimate


def _trace_entry(attempt_index, exec_seat, receipt, code,
                 include_evidence=False) -> dict:
    execution = receipt.get('execution') or {}
    verification = receipt.get('verification')
    verification = verification if isinstance(verification, Mapping) else None
    entry = {
        'attempt_index': attempt_index, 'role': exec_seat['role'],
        'pool': exec_seat['pool'], 'model': exec_seat['model'],
        'origin_family': exec_seat.get('family'),
        'status': 'ok' if code == 0 else 'failed',
        'error_code': execution.get('error_code'),
        'duration_ms': execution.get('duration_ms'),
        'stop_proof_status': None,
    }
    if verification is not None:
        entry['verification_status'] = verification.get('status')
        entry['verification_exit_code'] = verification.get('exit_code')
    if include_evidence:
        renewal = receipt.get('evidence_renewal')
        invalidation = receipt.get('evidence_invalidation')
        entry['evidence_renewal'] = (
            copy.deepcopy(renewal) if isinstance(renewal, Mapping) else None)
        entry['evidence_invalidation'] = (
            copy.deepcopy(invalidation)
            if isinstance(invalidation, Mapping) else None)
    return entry


def _reset_attempt_evidence(receipt) -> None:
    receipt.pop('evidence_invalidation', None)
    receipt.pop('evidence_renewal', None)
    receipt.pop('verification', None)
    receipt.pop('adapted_workspace', None)


def _finalize_blocked_attempt(root, args, receipt, attempt_index, block) -> None:
    if getattr(args, 'no_record_usage', False):
        return
    try:
        finalize_dispatch_telemetry_task(
            root, source_kind='cli_dispatch', dispatch_id=receipt['dispatch_id'],
            attempt_index=attempt_index,
            error_code=str(block.get('code') or 'escalation_blocked'))
    except (OSError, ValueError):
        return


def _gate_escalation(root, attempt_id, attempt_out, receipt, trace, exec_root=None):
    outcome = attempt_out.get('outcome')
    if _attempt_not_started(attempt_out.get('task_status'), outcome):
        trace['stop_proof_status'] = 'not_started'
        return None
    verification = receipt.get('verification')
    if (isinstance(verification, Mapping) and verification.get('timed_out')
            and not verification.get('stop_proven')):
        block = {'code': 'verify_stop_proof_unproven',
                 'message': 'verify process tree stop could not be proven',
                 'gaps': ['verify_stop_proof_unproven']}
        trace['verify_stop_proof_status'] = 'unproven'
        receipt['escalation_blocked_reason'] = 'verify_stop_proof_unproven'
        return block
    worktree = (str(exec_root) if exec_root is not None
                else (receipt.get('adapted_workspace') or str(root)))
    proof = issue_bound_stop_proof(root, attempt_id, expected_worktree=str(worktree))
    if not _stop_proof_qualified(proof):
        trace['stop_proof'] = proof
        trace['stop_proof_status'] = 'unproven'
        receipt['escalation_blocked_reason'] = 'stop_proof_unproven'
        receipt['stop_proof'] = proof
        return proof
    trace['stop_proof_status'] = 'proven'
    return None


def _accumulate_family(cumulative, exec_seat) -> None:
    family = exec_seat.get('family') if isinstance(exec_seat, Mapping) else None
    if isinstance(family, str) and family.strip():
        cumulative.add(family.strip())


def _finalize_taint(receipt, selection, cumulative) -> None:
    receipt['cumulative_exec_families'] = sorted(cumulative)
    receipt['effective_tainted_families'] = _effective_tainted_families(receipt, selection)


def _trellis_task_hold(context, explicit) -> dict | None:
    """An explicit Trellis task must be fully usable before any execution."""
    if not explicit:
        return None
    if context.get('plugin_state') != 'enabled':
        return {'code': 'trellis_plugin_disabled',
                'message': 'Trellis plugin is not enabled for this project',
                'gaps': ['trellis_plugin_disabled']}
    if context.get('diagnostics'):
        return {'code': 'trellis_task_diagnostics',
                'message': 'Trellis task materials have diagnostics',
                'gaps': ['trellis_task_diagnostics']}
    info = context.get('task_info')
    if (not isinstance(info, Mapping) or not info.get('has_prd')
            or not info.get('has_implement_jsonl')):
        return {'code': 'trellis_task_unavailable',
                'message': 'Trellis task requires readable prd.md and implement.jsonl',
                'gaps': ['trellis_task_unavailable']}
    return None


def _trellis_hold_result(receipt, code: str, message: str):
    """Build the strict dispatch-receipt/1 hold with a matching decision."""
    hold = {'code': code, 'message': message or code, 'gaps': [code]}
    receipt['scheduling_decision'] = _scheduling_decision(
        f"hold:{code}", {}, None)
    return {**receipt, 'status': 'hold', 'hold': hold}, 1


def _strict_trellis_package_requested(args) -> bool:
    return (getattr(args, 'trellis_task', None) is not None
            and getattr(args, 'wp_id', None) is not None)


def _strict_eligible_roles(args) -> tuple:
    raw = str(getattr(args, 'exec_roles', 'auto') or 'auto').strip()
    if raw.lower() == 'auto':
        return tuple(ROLE_RANK)
    return tuple(role for role in _roles(raw) if role in ROLE_RANK)


def _strict_multi_exec_requested(args) -> bool:
    raw = str(getattr(args, 'exec_roles', 'auto') or 'auto').strip()
    if raw.lower() == 'auto':
        return False
    return len(_roles(raw)) != 1


def _hard_min_rank(args, prompt) -> int:
    """Explicit complexity and prompt declaration both stack as hard lower bounds."""
    cli_level = getattr(args, 'complexity', 'auto')
    prompt_level = parse_declared_complexity(prompt)
    cli_rank = (ROLE_RANK[COMPLEXITY_TO_ROLE[cli_level]]
                if cli_level in COMPLEXITY_TO_ROLE else 1)
    prompt_rank = (ROLE_RANK[COMPLEXITY_TO_ROLE[prompt_level]]
                   if prompt_level in COMPLEXITY_TO_ROLE else 1)
    return max(cli_rank, prompt_rank)


def _precheck_trellis_manifest_write_set(root: Path, args, *, fail_on_malformed: bool = False, effective: Mapping | None = None) -> list[str] | None:
    """Validate explicit write_set in implement.jsonl before snapshot loading."""
    task_id, wp_id = getattr(args, 'trellis_task', None), getattr(args, 'wp_id', None)
    if not (task_id and wp_id):
        return None
    from . import trellis_dispatch_context as tdc
    try:
        safe_task_id = tdc.validate_trellis_task_id(str(task_id))
    except ValueError as exc:
        raise DispatchProfileError('invalid_trellis_task_id') from exc
    if effective is not None:
        eff = effective
    else:
        from .layered_config_manager import load_effective_config
        eff = load_effective_config(root)['effective']
    if tdc.resolve_trellis_plugin_state(eff) == 'disabled':
        return None
    raw_bytes, err = tdc._read_bounded_regular(root, f'.trellis/tasks/{safe_task_id}/implement.jsonl')
    if err == 'task_file_missing' or (raw_bytes is None and err is None):
        return None
    if err is not None or raw_bytes is None:
        if fail_on_malformed:
            raise DispatchProfileError('trellis_manifest_invalid')
        return None
    target_objs, has_malformed = [], False
    for line in raw_bytes.decode('utf-8', errors='replace').splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            has_malformed = True
            continue
        if not isinstance(obj, dict):
            has_malformed = True
            continue
        if obj.get('wp_id') == wp_id:
            target_objs.append(obj)
    if len(target_objs) > 1:
        raise DispatchProfileError('trellis_manifest_invalid')
    if target_objs and 'write_set' in target_objs[0]:
        return _normalize_structured_writeset_list(target_objs[0]['write_set'])
    if has_malformed and fail_on_malformed:
        raise DispatchProfileError('trellis_manifest_invalid')
    return None


def _resolve_structured_write_set_for_dispatch(args, receipt, cli_ws, trellis_ws) -> list[str] | None:
    """Resolve CLI vs Trellis structured write sets and record on receipt top-level."""
    if cli_ws is not None and trellis_ws is not None:
        if set(cli_ws) != set(trellis_ws):
            raise DispatchProfileError('write_set_metadata_conflict')
        resolved, source = cli_ws, 'cli_and_trellis'
    elif cli_ws is not None:
        resolved, source = cli_ws, 'cli_flag'
    elif trellis_ws is not None:
        resolved, source = trellis_ws, 'trellis_manifest'
    else:
        return None
    receipt['declared_write_set'] = list(resolved)
    receipt['declared_write_set_source'] = source
    setattr(args, '_resolved_declared_write_set', list(resolved))
    return resolved


def _strict_package_constraints(args, root, effective, task_prompt,
                                context, materials, cascade_policy=None):
    """Validate the requested Trellis package before any scan or selection."""
    snapshot = load_trellis_package_snapshot(
        root, effective, getattr(args, 'trellis_task', None),
        context=context, materials=materials)
    package = resolve_trellis_package(snapshot, getattr(args, 'wp_id', None))
    if package.get('depends_on'):
        raise TrellisPackageError(
            'trellis_dependency_requires_dag',
            'work package dependencies are verified by BusinessDagOrchestrator')
    prompt_paths = _extract_packaged_write_set(task_prompt)
    pkg_ws = package.get('write_set') or ()
    cli_ws = _parse_cli_write_set(args)
    if cli_ws is not None:
        verify_trellis_prompt_write_set(cli_ws, pkg_ws)
    elif prompt_paths:
        verify_trellis_prompt_write_set(prompt_paths, pkg_ws)
    else:
        inline_paths = [
            p for item in (getattr(args, 'inline_file', None) or [])
            for candidate in (Path(item) if Path(item).is_file() else root / item,)
            if candidate.is_file()
            for p in _extract_packaged_write_set(candidate.read_text(encoding='utf-8', errors='replace'))
        ]
        if inline_paths:
            verify_trellis_prompt_write_set([], pkg_ws)
    if _strict_multi_exec_requested(args):
        raise TrellisPackageError(
            'trellis_package_multi_exec',
            'strict Trellis package dispatch supports one execution seat')
    if cascade_policy is None:
        cascade_policy = normalize_cascade_routing_policy(
            effective.get('cascade_routing_policy')
            if isinstance(effective, Mapping) else None)
    hard_floor = _hard_min_rank(args, task_prompt)
    trait_rank = resolve_trait_min_rank(package['task_trait'], cascade_policy)
    min_rank = max(trait_rank, hard_floor)
    eligible = _strict_eligible_roles(args)
    summary = {
        'task_id': snapshot['task_id'],
        'wp_id': package['wp_id'],
        'task_trait': package['task_trait'],
        'depends_on': list(package['depends_on']),
        'manifest_sha256': snapshot['manifest_sha256'],
        'min_exec_rank': min_rank,
        'eligible_exec_roles': list(eligible),
    }
    return package, summary, min_rank, eligible


def _strict_trellis_setup(args, root, effective, task_prompt, context,
                          materials, receipt, cascade_policy=None):
    """Run Trellis holds before planning, scanning or selection."""
    if not _strict_trellis_package_requested(args):
        hold = _trellis_task_hold(
            context, getattr(args, 'trellis_task', None) is not None)
        if hold is None:
            return None, None, None
        receipt['scheduling_decision'] = _scheduling_decision(
            f"hold:{hold['code']}", {}, None)
        return ({**receipt, 'status': 'hold', 'hold': hold}, 1), None, None
    try:
        _package, summary, floor, eligible = _strict_package_constraints(
            args, root, effective, task_prompt, context, materials,
            cascade_policy=cascade_policy)
    except TrellisPackageError as error:
        return (_trellis_hold_result(
            receipt, error.code, getattr(error, 'message', str(error))),
            None, None)
    receipt['trellis_package'] = summary
    return None, floor, eligible


def _package_request_kwargs(args, prompt, plan, effective, recent_records,
                            *, min_exec_rank=None, eligible_exec_roles=None,
                            cascade_plan=None, task_trait=None, project_id=None):
    """Build Z4 package kwargs for a single-seat work package, else None."""
    if not getattr(args, 'wp_id', None):
        return None
    roles = plan['initial_roles']
    if len(roles) != 1 or roles[0] not in ROLE_RANK:
        return None
    if eligible_exec_roles is not None:
        eligible = tuple(eligible_exec_roles)
    else:
        eligible = tuple(ROLE_RANK)
        if str(getattr(args, 'exec_roles', 'auto')).strip().lower() != 'auto':
            eligible = tuple(role for role in _roles(args.exec_roles)
                             if role in ROLE_RANK)
    if not eligible:
        return None
    if isinstance(cascade_plan, Mapping):
        floor = cascade_plan['baseline_min_rank']
        free_trial = cascade_plan.get('free_trial_min_rank')
    else:
        floor = (min_exec_rank if min_exec_rank is not None
                 else _hard_min_rank(args, prompt))
        free_trial = None
    if project_id is None:
        project_id = effective.get('project_id')
    return {
        'eligible_exec_roles': eligible,
        'min_exec_rank': floor,
        'free_trial_min_rank': free_trial,
        'task_trait': task_trait,
        'purpose': 'work', 'recent_records': recent_records,
        'project_id': project_id,
    }


def _selected_exec_cost(selection) -> float | None:
    if not isinstance(selection, Mapping) or selection.get('ok') is not True:
        return None
    seats = selection.get('exec_seats')
    if not isinstance(seats, list) or not seats or not isinstance(seats[0], Mapping):
        return None
    seat = seats[0]
    cost = _seat_credit_multiplier(seat, selection.get('allocation'), seat.get('role'))
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    return float(cost) if math.isfinite(cost) else None


def _select_package_snapshot(state, step_roles, package_kwargs, probe_budget,
                             *, isolated_budget=False):
    now_ts = state['now_ts']
    budget_state = (
        _snapshot_budget_state(state['probe_budget_state'])
        if isolated_budget else state['probe_budget_state'])
    return _select_for_step(
        state['root'], state['scan'], state['config_view'], state['executors'],
        step_roles, state['audit_roles'], state['args'], state['dispatch_policy'],
        state['quota'], state['prior_usage'], state['prior_audit'],
        state['effective'], now_ts, _load_active_cooldowns(state['root'], now_ts),
        author_families=state['initial_author_families'],
        quota_low_pools=state['quota_low_pools'], probe_budget=probe_budget,
        probe_budget_state=budget_state,
        package_kwargs=package_kwargs,
        task_trait=state.get('task_trait'))


def _snapshot_budget_state(budget):
    return copy.deepcopy(budget)


def _cache_prefetched_selection(state, role, selection):
    state['prefetched_selection'] = {
        'step_roles': (role,), 'selection': selection,
        'probe_budget': state['probe_budget'],
        'effective': state['effective'], 'config_view': state['config_view'],
        'author_families': set(state['initial_author_families']),
        'now_ts': state['now_ts']}


def _free_first_conflict_hold(state, plan, prompt):
    """Explicit positive-cost single role must not skip a feasible free combo."""
    args, effective = state['args'], state['effective']
    if effective.get('cost_balance_mode') != 'free_first_weighted':
        return None
    roles = plan['initial_roles']
    if len(roles) != 1 or roles[0] not in ROLE_RANK:
        return None
    if str(getattr(args, 'exec_roles', 'auto')).strip().lower() == 'auto':
        return None
    package = dict(state.get('package_kwargs') or {})
    if not package:
        return None
    floor = package.get('min_exec_rank', _hard_min_rank(args, prompt))
    if isinstance(floor, bool) or not isinstance(floor, int) or floor not in (1, 2, 3):
        return None
    # Compare every explicit single-role work package at the same legal floor.
    # Spend the shared probe budget once on the full eligible-role snapshot so
    # a feasible free combination is probed before the explicit seat check.
    free_package = {**package, 'eligible_exec_roles': tuple(ROLE_RANK),
                    'min_exec_rank': floor}
    free = _select_package_snapshot(
        state, tuple(ROLE_RANK), free_package, state['probe_budget'])
    # The explicit single-seat check reuses that verified snapshot with zero
    # budget on an isolated copy, so it never re-probes or mutates the budget.
    explicit_package = {**package, 'min_exec_rank': floor}
    explicit = _select_package_snapshot(
        state, (roles[0],), explicit_package, 0, isolated_budget=True)
    _cache_prefetched_selection(state, roles[0], explicit)
    explicit_cost = _selected_exec_cost(explicit)
    if explicit_cost is None or explicit_cost <= 0:
        return None
    free_cost = _selected_exec_cost(free)
    if free_cost is None or free_cost != 0.0:
        return None
    return {'code': 'free_first_conflict',
            'message': 'explicit role skips a feasible free combination; use auto',
            'gaps': ['free_first_conflict']}


_DEFAULT_DEGRADED_FALLBACK_TIERS = ('tier_s2',)


def _normalized_degraded_fallback_tiers(raw) -> list[str]:
    """Normalize degraded fallback items under v2; fail closed on unknown tiers."""
    if not isinstance(raw, (list, tuple)):
        return list(_DEFAULT_DEGRADED_FALLBACK_TIERS)
    out = []
    for item in raw:
        tier = normalize_capability_tier(
            item, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        if tier not in ALLOWED_DEGRADED_AUDIT_TIERS:
            raise ValueError('degraded_audit_fallback_tiers_invalid')
        if tier not in out:
            out.append(tier)
    if not out:
        raise ValueError('degraded_audit_fallback_tiers_invalid')
    return out


def _advisory_policy_kwargs(effective) -> dict:
    source = effective if isinstance(effective, Mapping) else {}
    raw_tiers = source.get('degraded_audit_fallback_tiers',
                           _DEFAULT_DEGRADED_FALLBACK_TIERS)
    if raw_tiers is None:
        raw_tiers = _DEFAULT_DEGRADED_FALLBACK_TIERS
    tiers = _normalized_degraded_fallback_tiers(raw_tiers)
    count = source.get('advisory_seat_count', DEFAULT_ADVISORY_SEAT_COUNT)
    if isinstance(count, bool) or not isinstance(count, int):
        count = DEFAULT_ADVISORY_SEAT_COUNT
    return {
        'audit_quorum_shortage_strategy': source.get('audit_quorum_shortage_strategy', 'strict_hold'),
        'quorum_shortage_min_reviewers': source.get('quorum_shortage_min_reviewers', 1),
        'quorum_shortage_min_supervisors': source.get('quorum_shortage_min_supervisors', 1),
        'degraded_audit_fallback_tiers': tiers,
        'advisory_seats_enabled': bool(source.get('advisory_seats_enabled', DEFAULT_ADVISORY_SEATS_ENABLED)),
        'advisory_seat_count': count,
        'shortage_advisory_allowed': shortage_advisory_allowed(source),
    }


def _explicit_positive_probe_budget(args) -> bool:
    try:
        budget, provided = _parse_probe_budget(
            getattr(args, 'probe_budget', None))
    except ValueError:
        return False
    return provided and isinstance(budget, int) and budget > 0


def _should_eager_background_probe(args, effective) -> bool:
    return bool(
        getattr(args, 'probe_all_pools', False)
        or getattr(args, 'refresh_stale', False)
        or _explicit_positive_probe_budget(args)
    )


def _select_for_step(root, scan, config_view, executors, step_roles, audit_roles, args,
                     policy, quota, prior_usage, prior_audit, effective, now_ts,
                     active_cooldowns, *, author_families=None,
                     quota_low_pools=frozenset(), probe_budget=None,
                     probe_budget_state=None, package_kwargs=None,
                     failed_attempts=(), task_trait=None) -> dict:
    """Call ``select_seats`` for one role step, forwarding cooldowns and soft quota."""
    authors = (author_families if author_families is not None
               else set(_normalized_cli_families(getattr(args, 'author_family', None))))
    public_prior = load_public_prior_for_config(root, effective)
    package = dict(package_kwargs or {})
    if package:
        package['failed_attempts'] = tuple(failed_attempts)
        package.pop('task_trait', None)
    exec_roles = () if package else step_roles
    eager_bg = _should_eager_background_probe(args, effective)
    extra_probe_kw = ({'eager_background_probe': eager_bg}
                      if _accepts_keyword(select_seats, 'eager_background_probe')
                      else {})
    if getattr(args, 'prior_pool_usage', None) is not None:
        exec_deficits, audit_deficits = None, None
    else:
        exec_deficits = _load_pool_deficits(root, 'exec')
        audit_deficits = _load_pool_deficits(root, 'audit')
    deficit_kw = {
        'prior_exec_deficits': exec_deficits,
        'prior_audit_deficits': audit_deficits,
        'task_trait': task_trait,
        **_p1_policy_kwargs(effective),
    }
    if not _accepts_keyword(select_seats, 'prior_exec_deficits'):
        deficit_kw.pop('prior_exec_deficits', None)
        deficit_kw.pop('prior_audit_deficits', None)
    return select_seats(
        root, models=scan.get('models'), selection_policy=config_view['selection_policy'],
        executors=executors, exec_roles=exec_roles, audit_roles=audit_roles,
        author_families=authors,
        now_ts=now_ts, refresh_stale=args.refresh_stale,
        ttl_seconds=getattr(args, 'evidence_ttl_seconds', None),
        evidence_policy=policy, quota_evidence=quota, prior_pool_usage=prior_usage,
        enforce_exec_le_audit_default=_enforce_default(policy), prior_audit_usage=prior_audit,
        pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
        model_credit_multipliers=effective.get('model_credit_multipliers'),
        max_credit_multiplier=args.max_credit_multiplier,
        active_cooldowns=active_cooldowns, quota_low_pools=quota_low_pools,
        pool_coverage_probe=True, probe_budget=probe_budget,
        probe_budget_state=probe_budget_state, public_prior=public_prior,
        explicit_now_ts=getattr(args, 'now_ts', None) is not None,
        **_advisory_policy_kwargs(effective), **extra_probe_kw, **deficit_kw, **package)


# Re-exported from synodx.orchestration.dispatch_title_resolver (L4).
_RepoRelativeMaterial = _dtr._RepoRelativeMaterial
_is_forbidden_unc_or_nul = _dtr._is_forbidden_unc_or_nul
_raise_local_target_error = _dtr._raise_local_target_error
_verify_strict_parent_traversal = _dtr._verify_strict_parent_traversal
_resolve_safe_local_target = _dtr._resolve_safe_local_target
_resolve_actual_read_path = _dtr._resolve_actual_read_path
_repo_rel_if_confined = _dtr._repo_rel_if_confined


def _merged_dispatch_materials(inline_files, root, trellis_paths):
    """Merge inline and Trellis materials once, preserving deterministic order."""
    root_path = Path(root)
    merged, seen = [], set()
    for item in inline_files or ():
        actual_path = _resolve_actual_read_path(item, root_path)
        try:
            root_resolved = root_path.resolve()
            rel = (actual_path.relative_to(root_resolved).as_posix()
                   if actual_path != root_resolved and root_resolved in actual_path.parents
                   else None)
        except (OSError, ValueError, RuntimeError):
            rel = None
        key = os.path.normcase(rel if rel is not None else str(actual_path))
        if key in seen:
            continue
        seen.add(key)
        if rel is not None:
            merged.append(_RepoRelativeMaterial(actual_path, rel))
        else:
            merged.append(actual_path)
    for rel in trellis_paths or ():
        if not isinstance(rel, str) or not rel:
            continue
        key = os.path.normcase(rel)
        if key in seen:
            continue
        seen.add(key)
        merged.append(_RepoRelativeMaterial(root_path / rel, rel))
    return merged


def _trellis_dispatch_inputs(args, root, effective, task_prompt):
    context = build_trellis_dispatch_context(
        root, effective, role_kind="executor",
        trellis_task=getattr(args, 'trellis_task', None))
    hint = compute_trellis_complexity_hint(context)
    merged = _merged_dispatch_materials(
        list(getattr(args, 'inline_file', None) or []), root,
        context.get('material_paths') or [])
    prompt, materials = compose_prompt(task_prompt, merged)
    return context, hint, prompt, materials


def _apply_trellis_complexity_hint(plan, args, hint, spec_count, *,
                                   package_floor=None, cost_balance_mode=None):
    updated = dict(plan) if isinstance(plan, Mapping) else plan
    count = (spec_count if isinstance(spec_count, int)
             and not isinstance(spec_count, bool) and spec_count >= 0 else 0)
    updated['trellis_spec_count'] = count
    updated['trellis_complexity_hint'] = hint
    auto_roles = str(getattr(args, 'exec_roles', 'auto')).strip().lower() == 'auto'
    explicit_auto = getattr(args, 'complexity', 'auto') == 'auto'
    if not (auto_roles and explicit_auto and isinstance(hint, Mapping)
            and hint.get('recommended_min_complexity') == 'medium'):
        return updated
    classification = updated.get('classification')
    if not isinstance(classification, Mapping) or classification.get(
            'complexity') != 'simple':
        return updated
    if package_floor == 1:
        updated['trellis_hint_suppressed_reason'] = 'strict_package_floor_e3'
        return updated
    if (package_floor is None and cost_balance_mode == 'free_first_weighted'
            and updated.get('auto_escalate') is True):
        updated['trellis_hint_suppressed_reason'] = (
            'free_first_weighted_auto_escalate')
        return updated
    role = COMPLEXITY_TO_ROLE['medium']
    updated_classification = dict(classification)
    updated_classification.update({
        'complexity': 'medium',
        'recommended_exec_role': role,
        'escalation_chain': list(ESCALATION_CHAINS[role]),
        'source': 'trellis_hint',
        'reasons': [
            *list(classification.get('reasons') or []),
            *list(hint.get('reasons') or []),
            'trellis complexity hint raised simple->medium',
        ],
    })
    updated['classification'] = updated_classification
    updated['initial_roles'] = [role]
    updated['escalation_chain'] = (
        list(ESCALATION_CHAINS[role]) if updated.get('auto_escalate') else [role])
    return updated


def _auto_escalate_effective(args) -> bool:
    raw = getattr(args, 'auto_escalate', None)
    return True if raw is None else bool(raw)


def _resolve_cascade_plan(args, task_prompt, trait, effective, cascade_policy) -> dict:
    from .dispatch_wave import _ACTIVE_CLAIM_CTX
    active_claim = _ACTIVE_CLAIM_CTX.get()
    in_wave_claim = (
        isinstance(active_claim, tuple) and len(active_claim) == 3
        and bool(getattr(args, 'expected_exec_role', None))
        and bool(getattr(args, 'expected_exec_profile', None)))
    auto_escalate = True if in_wave_claim else _auto_escalate_effective(args)
    cascade_plan = resolve_cascade_floor_plan(
        task_trait=trait,
        cost_balance_mode=(effective.get('cost_balance_mode')
                           if isinstance(effective, Mapping) else None),
        auto_escalate=auto_escalate,
        explicit_complexity=getattr(args, 'complexity', 'auto'),
        prompt_declared_complexity=parse_declared_complexity(task_prompt),
        explicit_exec_roles=getattr(args, 'exec_roles', 'auto'),
        policy=cascade_policy)
    if in_wave_claim:
        orch, sid, _claim = active_claim
        stages = getattr(orch, '_stages', None)
        if not isinstance(stages, Mapping):
            stages = getattr(orch, 'stages', None)
        stage = stages.get(sid) if isinstance(stages, Mapping) else None
        if stage is not None:
            closed = (stage.get('free_trial_closed', False)
                      if isinstance(stage, Mapping)
                      else getattr(stage, 'free_trial_closed', False))
            used = (stage.get('free_trials_used', 0)
                    if isinstance(stage, Mapping)
                    else getattr(stage, 'free_trials_used', 0))
            if closed is True or used >= cascade_plan['max_free_trials']:
                cascade_plan['free_trial_min_rank'] = None
                cascade_plan['effective_start_min_rank'] = (
                    cascade_plan['baseline_min_rank'])
    return cascade_plan


def _build_dispatch_complexity_plan(args, task_prompt, resolved_ws, trellis_context,
                                    trellis_hint, package_floor, effective,
                                    cascade_policy=None, cascade_plan=None):
    """Route on pure task_prompt while suppressing spec noise for strict free-first [E3]."""
    spec_count = trellis_context.get('spec_count', 0)
    auto_roles = str(getattr(args, 'exec_roles', 'auto')).strip().lower() == 'auto'
    explicit_auto = getattr(args, 'complexity', 'auto') == 'auto'
    raw_escalate = getattr(args, 'auto_escalate', None)
    auto_escalate_eff = _auto_escalate_effective(args)
    cost_mode = (effective.get('cost_balance_mode')
                 if isinstance(effective, Mapping) else None)
    if cascade_policy is None:
        cascade_policy = normalize_cascade_routing_policy(
            effective.get('cascade_routing_policy')
            if isinstance(effective, Mapping) else None)
    package_mode = package_floor is not None or getattr(args, 'wp_id', None)
    suppress_length = bool(
        package_mode
        and cascade_policy.get('suppress_prompt_length_for_packages') is True
        and cost_mode == 'free_first_weighted'
        and auto_roles and explicit_auto and auto_escalate_eff
        and isinstance(cascade_plan, Mapping)
        and cascade_plan.get('effective_start_min_rank') == 1)
    suppress_spec_signal = (
        suppress_length
        or (package_floor == 1)
        or (package_floor is None and cost_mode == 'free_first_weighted'
            and auto_roles and explicit_auto and auto_escalate_eff))
    router_spec_count = 0 if suppress_spec_signal else spec_count
    plan = resolve_exec_role_plan(
        args.exec_roles, task_prompt, explicit_complexity=getattr(args, 'complexity', 'auto'),
        auto_escalate=raw_escalate, allowed_write_set=resolved_ws,
        trellis_spec_count=router_spec_count)
    plan = _apply_trellis_complexity_hint(
        plan, args, trellis_hint, spec_count, package_floor=package_floor,
        cost_balance_mode=cost_mode)
    if suppress_length:
        updated = dict(plan)
        classification = plan.get('classification')
        if isinstance(classification, Mapping):
            cls = dict(classification)
            reasons = [reason for reason in (cls.get('reasons') or [])
                       if 'prompt has' not in str(reason)
                       and 'write set has' not in str(reason)
                       and 'trellis spec count' not in str(reason)]
            cls.update({
                'complexity': 'simple',
                'recommended_exec_role': 'EXEC-E3',
                'escalation_chain': list(ESCALATION_CHAINS['EXEC-E3']),
                'source': 'structured_package_free_first',
                'reasons': [*reasons,
                            'structured package free-first suppresses prompt length'],
            })
            updated['classification'] = cls
        updated['initial_roles'] = ['EXEC-E3']
        updated['escalation_chain'] = list(ESCALATION_CHAINS['EXEC-E3'])
        updated['prompt_length_suppressed_reason'] = 'structured_package_free_first'
        plan = updated
    return plan


def _build_dispatch_plan_and_cascade(args, task_prompt, resolved_ws, trellis_context,
                                     trellis_hint, package_floor, effective,
                                     cascade_policy, receipt):
    trait = _infer_task_trait(receipt, args, task_prompt, effective)
    cascade_plan = _resolve_cascade_plan(
        args, task_prompt, trait, effective, cascade_policy)
    receipt['cascade_routing'] = {
        **cascade_plan,
        'escalate_on_verify_failure': cascade_policy['escalate_on_verify_failure'],
    }
    plan = _build_dispatch_complexity_plan(
        args, task_prompt, resolved_ws, trellis_context, trellis_hint,
        package_floor, effective, cascade_policy=cascade_policy,
        cascade_plan=cascade_plan)
    return plan, cascade_plan, trait


_PRICING_RATE_KEYS = ('input_per_1m_usd', 'output_per_1m_usd',
                      'cached_input_per_1m_usd', 'reasoning_per_1m_usd')


def _candidate_pool_model(candidate):
    pool = next((candidate.get(key) for key in (
        'pool', 'backend_pool_id', 'account_group_id', 'runtime')
        if isinstance(candidate.get(key), str) and candidate.get(key).strip()), '')
    model = next((candidate.get(key) for key in (
        'model_id', 'model', 'exact_model_id', 'observed_model_id')
        if isinstance(candidate.get(key), str) and candidate.get(key).strip()), '')
    return str(pool).strip(), str(model).strip()


def _candidate_explicitly_free(candidate):
    if not isinstance(candidate, Mapping):
        return False
    cost, source = candidate.get('cost_usd'), candidate.get('cost_source')
    if (not isinstance(cost, bool) and isinstance(cost, (int, float))
            and float(cost) == 0.0 and isinstance(source, str)
            and source.strip() and source.strip().lower() != 'unknown'):
        normalized = source.strip().lower()
        if 'free' in normalized or normalized in (
                'explicit_zero', 'zero_cost', 'explicit_zero_cost'):
            return True
    if not any(key in candidate for key in ('input_per_1m_usd', 'output_per_1m_usd')):
        return False
    rates = []
    for key in _PRICING_RATE_KEYS:
        if candidate.get(key) is None:
            continue
        value = candidate.get(key)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or float(value) < 0):
            return False
        rates.append(float(value))
    return bool(rates) and all(rate == 0.0 for rate in rates)


def _is_packaged_or_multicall_executor(entry):
    if not isinstance(entry, Mapping):
        return False
    boundary = entry.get('capability_boundary')
    if (isinstance(boundary, Mapping)
            and boundary.get('execution_style')
            == 'packaged_context_patch_apply'):
        return True
    for key in ('argv_template', 'argv'):
        argv = entry.get(key)
        if isinstance(argv, (list, tuple)) and any(
                isinstance(item, str) and 'patch-apply-exec' in item
                for item in argv):
            return True
    for key in ('max_retries', 'internal_retries'):
        value = entry.get(key)
        if (isinstance(value, int) and not isinstance(value, bool)
                and value > 0):
            return True
    return False


def _executor_has_token_cap_channel(entry):
    if not isinstance(entry, Mapping):
        return False
    if _is_packaged_or_multicall_executor(entry):
        return False
    for key in ('max_tokens_flag', 'max_tokens_env'):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return True
    return False


def _executors_enforce_token_cap(executors, candidate_models) -> bool:
    if not isinstance(executors, (list, tuple)) or not executors:
        return False
    if not isinstance(candidate_models, (list, tuple)):
        return False
    candidates = [item for item in candidate_models
                  if isinstance(item, Mapping)
                  and item.get('available') is not False
                  and item.get('quota_exhausted') is not True]
    if not candidates:
        return False
    relevant = False
    for candidate in candidates:
        if _candidate_explicitly_free(candidate):
            relevant = True
            continue
        pool, model = _candidate_pool_model(candidate)
        if not pool:
            continue
        entry = match_executor_profile(executors, pool, model, mode='work')
        if entry is None:
            continue
        runnable, capability = effective_entry(entry)
        if capability.get('status') == 'unsupported':
            relevant = True
            return False
        relevant = True
        if not _executor_has_token_cap_channel(runnable):
            return False
    return relevant


def _has_cost_marker(candidate):
    if candidate.get('cost_source') == 'unknown':
        return True
    if any(key in candidate for key in _PRICING_RATE_KEYS):
        return True
    return (candidate.get('cost_usd') is not None
            and candidate.get('cost_source') is not None)


def _l2_candidate_models(state):
    scan = state.get('scan') if isinstance(state.get('scan'), Mapping) else {}
    raw = scan.get('models')
    if not isinstance(raw, list):
        return []
    bundle = state.get('policy_bundle') if isinstance(
        state.get('policy_bundle'), Mapping) else {}
    policy = bundle.get('policy') if isinstance(bundle.get('policy'), Mapping) else {}
    pricing = policy.get('model_pricing_table')
    prior = bundle.get('public_prior')
    enriched = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        row = dict(item)
        if not _has_cost_marker(row):
            pool, model = _candidate_pool_model(row)
            entry, source = resolve_model_pricing(
                pricing if isinstance(pricing, Mapping) else None,
                model, pool=pool or None, prior=prior)
            if isinstance(entry, Mapping) and source != 'unknown':
                for key in (*_PRICING_RATE_KEYS, 'cost_usd', 'cost_source'):
                    if key in entry:
                        row[key] = entry[key]
        enriched.append(row)
    return enriched


def _snapshot_max_tokens(snapshot):
    if not isinstance(snapshot, Mapping) or snapshot.get('applied') is not True:
        return None
    info = snapshot.get('receipt_info')
    value = info.get('output_tokens_cap') if isinstance(info, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _apply_executor_token_cap(runnable, max_tokens):
    if not isinstance(runnable, Mapping) or max_tokens is None:
        return runnable
    updated = dict(runnable)
    updated['max_tokens_per_sample'] = max_tokens
    updated['output_tokens_cap'] = max_tokens
    flag = updated.get('max_tokens_flag')
    if isinstance(flag, str) and flag.strip():
        extra = [flag.strip(), str(max_tokens)]
    elif isinstance(flag, (list, tuple)) and flag:
        extra = [str(part) for part in flag] + [str(max_tokens)]
    else:
        extra = []
    if extra:
        updated['argv_template'] = [*(updated.get('argv_template') or []), *extra]
    env_key = updated.get('max_tokens_env')
    if isinstance(env_key, str) and env_key.strip():
        env = dict(updated.get('env') or {})
        env[env_key.strip()] = str(max_tokens)
        updated['env'] = env
    return updated


def _prepare_dispatch_l2_snapshot(state, root, now_ts):
    scan_models = _l2_candidate_models(state)
    return prepare_dispatch_l2_trial_snapshot(
        root, state['config_view'], pricing_table=state['policy_bundle'],
        candidate_models=scan_models, now_ts=now_ts,
        prompt_bytes=len(state['prompt'].encode('utf-8')),
        executor_enforces_token_cap=_executors_enforce_token_cap(
            state['executors'], scan_models))


def _public_l2_attempt_summary(attempt_index, snapshot):
    data = snapshot if isinstance(snapshot, Mapping) else {}
    return {
        'attempt_index': attempt_index,
        'applied': data.get('applied') is True,
        'status': data.get('status'),
        'trial_id': data.get('trial_id'),
        'reservation_id': data.get('reservation_id'),
        'reserved_cost': data.get('reserved_cost'),
        'settled': data.get('settled') is True,
        'charged_cost': None,
        'cost_accounting': None,
    }


def _sync_l2_trial_receipt(receipt, attempts, last_reason=None):
    applied = [item for item in attempts if item.get('applied') is True]
    primary = applied[0] if applied else (
        attempts[-1] if attempts else {})
    receipt['l2_trial'] = {
        'applied': bool(applied),
        'status': 'applied' if applied else primary.get('status'),
        'trial_id': primary.get('trial_id'),
        'reservation_id': primary.get('reservation_id'),
        'reserved_cost': primary.get('reserved_cost'),
        'reason': None if applied else last_reason,
        'attempts': [dict(item) for item in attempts],
    }


def _attempt_trial_inputs(snapshot, config_view, effective, probe_budget, args):
    if snapshot.get('applied') is True:
        trial_view = snapshot.get('config_view')
        trial_effective = snapshot.get('effective')
        if isinstance(trial_view, Mapping) and isinstance(trial_effective, Mapping):
            return (dict(trial_view), trial_effective,
                    _resolve_probe_budget(args, trial_effective))
    return config_view, effective, probe_budget


def _actual_cost_value(cost_estimate):
    raw = cost_estimate.get('cost_usd') if isinstance(
        cost_estimate, Mapping) else None
    if (isinstance(raw, bool) or not isinstance(raw, (int, float))
            or not math.isfinite(float(raw))):
        return None
    return float(raw)


def _settle_attempt_l2(root, snapshot, attempt_summary, receipt, *,
                       actual_cost, now_ts, regressed=None, code=None):
    if not isinstance(snapshot, dict) or snapshot.get('applied') is not True:
        return None
    if snapshot.get('settled') is True:
        return None
    if regressed is None:
        execution = receipt.get('execution') if isinstance(
            receipt.get('execution'), Mapping) else {}
        semantic = execution.get('semantic_state')
        exit_code = execution.get('exit_code')
        regressed = bool(
            code not in (None, 0) or exit_code not in (None, 0)
            or (semantic is not None and semantic != 'ok'))
    result = settle_dispatch_l2_trial_snapshot(
        root, snapshot, actual_cost=actual_cost, regressed=bool(regressed),
        now_ts=now_ts)
    if result is not None:
        attempt_summary['settled'] = True
        attempt_summary['charged_cost'] = result.get('charged_cost')
        attempt_summary['cost_accounting'] = result.get('cost_accounting')
    elif snapshot.get('settled') is True:
        settlement = snapshot.get('settlement') or {}
        attempt_summary['settled'] = True
        attempt_summary['charged_cost'] = settlement.get('charged_cost')
        attempt_summary['cost_accounting'] = settlement.get('cost_accounting')
    return result


def _dispatch_root(args) -> Path:
    raw = Path(args.project_root)
    return raw.resolve() if raw.exists() else raw


def _config_view_for_args(root, args) -> dict:
    policy_path = getattr(args, 'policy', None)
    if policy_path is not None:
        return load_effective_config(root, project_config_path=Path(policy_path))
    return load_effective_config(root)


def _plan_draft_context(args) -> dict:
    """Prepare plan-draft inputs with the same native loaders as dispatch."""
    root = _dispatch_root(args)
    config_view = _config_view_for_args(root, args)
    effective = config_view['effective']
    policy = resolve_evidence_policy(effective)
    dispatch_policy, _meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    quota, quota_info = _resolve_quota(args, root)
    prior_usage, prior_audit, _source = _prior_pool_usage(args, root)
    policy_bundle, quota_low_pools = _load_policy_context(root, config_view)
    now_ts = int(time.time()) if args.now_ts is None else args.now_ts
    policy_path = getattr(args, 'policy', None)
    return {
        'args': args, 'root': root, 'config_view': config_view,
        'effective': effective, 'policy': policy,
        'dispatch_policy': dispatch_policy,
        'probe_budget': _resolve_probe_budget(args, effective),
        'quota': quota, 'quota_info': quota_info,
        'prior_usage': prior_usage, 'prior_audit': prior_audit,
        'policy_bundle': policy_bundle, 'quota_low_pools': quota_low_pools,
        'executors': _load_executors(args, root, _use_global_executor_fallbacks(root)),
        'scan': _scan_project(root, effective, _use_global_probe_fallbacks(root)),
        'now_ts': now_ts, 'public_prior': _load_public_prior(root, config_view),
        'policy_digest': compute_effective_governance_policy_digest(effective),
        'policy_path': str(policy_path) if policy_path is not None else None,
        'author_families': set(_normalized_cli_families(getattr(args, 'author_family', None))),
        'active_cooldowns': _load_active_cooldowns(root, now_ts),
        'probe_budget_state': {
            'eager_background_probe': _should_eager_background_probe(args, effective),
        },
        'enforce_exec_le_audit_default': _enforce_default(policy),
        'max_credit_multiplier': getattr(args, 'max_credit_multiplier', None),
        'refresh_stale': bool(getattr(args, 'refresh_stale', False)),
        'ttl_seconds': getattr(args, 'evidence_ttl_seconds', None),
        'explicit_now_ts': getattr(args, 'now_ts', None) is not None,
        'recent_records': _recent_telemetry(root),
        'project_id': effective.get('project_id'),
        'attempt_usage_cost': _attempt_usage_cost,
        'no_record_usage': bool(getattr(args, 'no_record_usage', False)),
    }


def _run_plan_draft_command(args) -> tuple[dict, int]:
    if plan_draft_conflicting_args(args):
        return run_plan_draft(args, None)
    return run_plan_draft(args, _plan_draft_context(args))


def _initialize_dispatch_plan(args, root, effective, task_prompt, trellis_context,
                              trellis_hint, materials, receipt, cli_ws,
                              trellis_ws, cascade_policy):
    hold_result, package_floor, eligible_roles = _strict_trellis_setup(
        args, root, effective, task_prompt, trellis_context, materials,
        receipt, cascade_policy=cascade_policy)
    if hold_result is not None:
        return hold_result, None, None, None, None, None
    resolved_ws = _resolve_structured_write_set_for_dispatch(args, receipt, cli_ws, trellis_ws)
    verify_cmd = getattr(args, 'verify_cmd', None)
    receipt['wp_clarity_diagnostics'] = safe_wp_clarity_diagnostics(
        task_prompt, write_set=resolved_ws,
        verify_cmd=verify_cmd if verify_cmd is not None else _packaged_verify_cmd(task_prompt))
    plan, cascade_plan, trait = _build_dispatch_plan_and_cascade(
        args, task_prompt, resolved_ws, trellis_context, trellis_hint,
        package_floor, effective, cascade_policy, receipt)
    receipt['complexity_routing'] = plan
    receipt['escalation_trace'] = []
    receipt['exec_roles'] = list(plan['initial_roles'])
    receipt['dispatch_id'] = f"dsp-{uuid.uuid4().hex[:12]}"
    return None, plan, resolved_ws, cascade_plan, trait, (package_floor, eligible_roles)


def _build_dispatch_state(root, config_view, effective, policy, dispatch_policy,
                          policy_meta, prompt, task_prompt, executors, scan,
                          audit_roles, quota, prior_usage, prior_audit, args,
                          anchor_intent, recent_records, policy_bundle,
                          quota_low_pools, probe_budget, now_ts, plan_id,
                          plan_anchor_digest, package_kwargs, project_id,
                          exec_root, resolved_ws, cascade_policy, cascade_plan,
                          trait):
    return {
        'root': root, 'config_view': config_view, 'effective': effective,
        'policy': policy, 'dispatch_policy': dispatch_policy,
        'policy_meta': policy_meta, 'prompt': prompt, 'task_prompt': task_prompt,
        'executors': executors, 'scan': scan, 'audit_roles': audit_roles,
        'quota': quota, 'prior_usage': prior_usage, 'prior_audit': prior_audit,
        'args': args, 'anchor_intent': anchor_intent, 'recent_records': recent_records,
        'policy_bundle': policy_bundle, 'quota_low_pools': quota_low_pools,
        'initial_author_families': set(_normalized_cli_families(getattr(args, 'author_family', None))),
        'cumulative_exec_families': set(), 'probe_budget': probe_budget,
        'now_ts': now_ts, 'probe_budget_state': {},
        'policy_digest': compute_effective_governance_policy_digest(effective),
        'plan_id': plan_id, 'plan_anchor_digest': plan_anchor_digest,
        'package_kwargs': package_kwargs, 'failed_attempts': [],
        'prefetched_selection': None, 'project_id': project_id,
        'exec_root': exec_root, 'resolved_ws': resolved_ws,
        'cascade_policy': cascade_policy, 'cascade_plan': cascade_plan,
        'task_trait': trait,
        'current_min_rank': cascade_plan['baseline_min_rank'],
        'current_free_trial_min_rank': cascade_plan['free_trial_min_rank'],
        'free_trials_used': 0, 'base_prompt': prompt,
    }


def _dispatch(args) -> tuple[dict, int]:
    root = _dispatch_root(args)
    if args.sync_matrix:
        _sync_cli_matrix(root)
    config_view = _config_view_for_args(root, args)
    effective = config_view['effective']
    cascade_policy = normalize_cascade_routing_policy(
        effective.get('cascade_routing_policy'))
    project_id = resolve_telemetry_project_id(root, config_view=config_view)
    probe_budget = _resolve_probe_budget(args, effective)
    policy = resolve_evidence_policy(effective)
    dispatch_policy, policy_meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    actual_task = _resolve_actual_read_path(args.task_file, root)
    task_prompt = load_task_prompt(actual_task)
    exec_root = _resolve_work_workspace(
        task_prompt, root, getattr(args, 'work_workspace', None))
    trellis_context, trellis_hint, prompt, materials = _trellis_dispatch_inputs(
        args, root, effective, task_prompt)
    audit_roles, quorum = resolve_audit_seats(config_view, explicit_roles=args.audit_roles)
    receipt = _base_receipt(args, root, quorum, prompt_record(prompt, _repo_rel_if_confined(actual_task, root)),
                            materials, policy, policy_meta)
    receipt['trellis_context'] = trellis_context
    cli_ws = _parse_cli_write_set(args)
    trellis_ws = _precheck_trellis_manifest_write_set(root, args, effective=effective)
    if cli_ws is not None and trellis_ws is not None and set(cli_ws) != set(trellis_ws):
        raise DispatchProfileError('write_set_metadata_conflict')
    (hold_result, plan, resolved_ws, cascade_plan, trait,
     floors) = _initialize_dispatch_plan(
        args, root, effective, task_prompt, trellis_context, trellis_hint,
        materials, receipt, cli_ws, trellis_ws, cascade_policy)
    if hold_result is not None:
        return hold_result
    package_floor, eligible_roles = floors
    plan_id, plan_anchor_digest = _resolve_approved_plan_binding(root, args)
    quota, quota_info = _resolve_quota(args, root)
    _receipt_extras(receipt, policy, quota_info)
    prior_usage, prior_audit, usage_source = _prior_pool_usage(args, root)
    receipt['prior_pool_usage'] = {'source': usage_source, 'counts': dict(prior_usage)}
    policy_bundle, quota_low_pools = _load_policy_context(root, config_view)
    recent_records = _recent_telemetry(root)
    anchor_intent, anchor_hold = _load_execution_anchor(args, root, receipt)
    if anchor_hold is not None:
        receipt['scheduling_decision'] = _decision_for(
            f"hold:{anchor_hold['code']}", None, effective, anchor_intent,
            recent_records, args, policy_bundle, task_trait=trait)
        return {**receipt, 'status': 'hold', 'hold': anchor_hold}, 1
    if args.audit_roles is None and quorum.get('gaps'):
        receipt['scheduling_decision'] = _decision_for(
            'hold:quorum_undeclared', None, effective, anchor_intent,
            recent_records, args, policy_bundle, task_trait=trait)
        return _quorum_hold(receipt, quorum)
    executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    package_kwargs = _package_request_kwargs(
        args, task_prompt, plan, effective, recent_records,
        min_exec_rank=package_floor, eligible_exec_roles=eligible_roles,
        cascade_plan=cascade_plan, task_trait=trait, project_id=project_id)
    role_steps = _build_dispatch_role_steps(plan, package_kwargs, cascade_plan)
    now_ts = int(time.time()) if args.now_ts is None else args.now_ts
    state = _build_dispatch_state(
        root, config_view, effective, policy, dispatch_policy, policy_meta,
        prompt, task_prompt, executors, scan, audit_roles, quota, prior_usage,
        prior_audit, args, anchor_intent, recent_records, policy_bundle,
        quota_low_pools, probe_budget, now_ts, plan_id, plan_anchor_digest,
        package_kwargs, project_id, exec_root, resolved_ws, cascade_policy,
        cascade_plan, trait)
    if package_kwargs is not None:
        conflict = _free_first_conflict_hold(state, plan, task_prompt)
        if conflict is not None:
            receipt['scheduling_decision'] = _decision_for(
                f"hold:{conflict['code']}", None, effective, anchor_intent,
                recent_records, args, policy_bundle, task_trait=trait)
            return {**receipt, 'status': 'hold', 'hold': conflict}, 1
    receipt['l2_trial'] = {
        'applied': False, 'status': None, 'trial_id': None,
        'reservation_id': None, 'reserved_cost': None,
        'reason': None, 'attempts': [],
    }
    receipt, final_code = _run_attempt_steps(
        receipt, plan, role_steps, now_ts, state)
    return receipt, final_code


def _record_selection_summary(receipt, selection):
    receipt.setdefault('retests', []).extend(selection.get('retests') or [])
    for warning in selection.get('warnings') or []:
        if warning not in receipt.setdefault('warnings', []):
            receipt['warnings'].append(warning)
    if 'probe_budget' in selection:
        receipt['probe_budget'] = _json_safe_probe_budget(selection.get('probe_budget'))
    if 'uncovered_enabled_pools' in selection:
        receipt['uncovered_enabled_pools'] = list(
            selection.get('uncovered_enabled_pools') or [])
    if isinstance(selection, Mapping) and 'selection_diagnostics' in selection:
        receipt['selection_diagnostics'] = copy.deepcopy(
            selection.get('selection_diagnostics'))
    receipt.update(gate_summary=selection.get('gate_summary') or {},
                   skipped=selection.get('skipped') or {},
                   cost_routing=selection.get('cost_routing'))


def _finish_selected_attempt(receipt, state, selection, attempt_id,
                             attempt_out=None, *, max_tokens=None,
                             step_now_ts=None):
    exec_seat = selection['exec_seats'][0]
    if not isinstance(attempt_out, dict):
        attempt_out = {}
    receipt, code = _finish(
        state['args'], state['root'], receipt, selection, state['prompt'],
        state['policy'], state['executors'], auth_prompt=state['task_prompt'],
        attempt_id=attempt_id, attempt_out=attempt_out,
        policy_bundle=state['policy_bundle'], max_tokens=max_tokens,
        step_now_ts=step_now_ts, exec_root=state.get('exec_root'),
        cascade_policy=state.get('cascade_policy'),
        effective=state.get('effective'),
        task_trait=state.get('task_trait'))
    token_usage, cost_estimate = _attempt_usage_cost(
        attempt_out.get('outcome'), exec_seat, state['policy_bundle'])
    receipt['token_usage'] = token_usage
    receipt['cost_estimate'] = cost_estimate
    if attempt_out.get('task_status') == 'non_interactive_unsupported':
        receipt['scheduling_decision'] = {
            **receipt['scheduling_decision'], 'why': 'non_interactive_unsupported'}
    return receipt, code, attempt_out, exec_seat, token_usage, cost_estimate


def _finish_timed_attempt(receipt, state, selection, attempt_id, attempt_out, *,
                          max_tokens=None, step_now_ts=None):
    attempt_started_at_ms = int(time.time() * 1000)
    result = _finish_selected_attempt(
        receipt, state, selection, attempt_id, attempt_out,
        max_tokens=max_tokens, step_now_ts=step_now_ts)
    attempt_finished_at_ms = max(attempt_started_at_ms, int(time.time() * 1000))
    return (*result, attempt_started_at_ms, attempt_finished_at_ms)


def _record_attempt_completion(receipt, plan, state, selection, step_roles,
                               attempt_index, now_ts, exec_seat, code,
                               token_usage, cost_estimate,
                               include_evidence=False, total_steps=None,
                               record_post=True, accumulate_family=True,
                               attempt_started_at_ms=None,
                               attempt_finished_at_ms=None):
    if accumulate_family:
        _accumulate_family(state['cumulative_exec_families'], exec_seat)
    if record_post:
        project_id = state.get('project_id')
        task_terminal = bool(code == 0 or (
            total_steps is not None and attempt_index == total_steps))
        titles = _resolve_dispatch_semantic_titles(
            state['root'], state['args'],
            wp_id=getattr(state['args'], 'wp_id', None),
            slice_id=getattr(state['args'], 'slice_id', None),
            plan_id=state.get('plan_id'),
            plan_anchor_digest=state.get('plan_anchor_digest'))
        repeated_model_failure = any(
            isinstance(row, Mapping)
            and row.get('pool') == exec_seat.get('pool')
            and row.get('model') == exec_seat.get('model')
            and row.get('status') == 'failed'
            for row in receipt.get('escalation_trace') or ())
        renewal = receipt.get('evidence_renewal')
        mismatch = (isinstance(renewal, Mapping)
                    and renewal.get('reason') == 'observed_model_mismatch')
        finish_now_ts = (
            now_ts if getattr(state['args'], 'now_ts', None) is not None
            else max(int(now_ts), int(time.time())))
        _record_attempt_post(
            state['args'], state['root'], exec_seat, receipt['execution'],
            current_role=(exec_seat.get('role') or step_roles[0]),
            plan=plan, dispatch_id=receipt['dispatch_id'],
            attempt_index=attempt_index, finish_ts=finish_now_ts,
            allocation=selection.get('allocation'), token_usage=token_usage,
            cost_estimate=cost_estimate,
            scheduling_decision=receipt.get('scheduling_decision'),
            project_id=project_id,
            policy_bundle=state['policy_bundle'],
            policy_digest=state.get('policy_digest'),
            source_kind='cli_dispatch', wp_id=getattr(state['args'], 'wp_id', None),
            plan_id=state.get('plan_id'),
            plan_anchor_digest=state.get('plan_anchor_digest'),
            task_terminal=task_terminal, cancelled=False, semantic_titles=titles,
            record_cooldown=not repeated_model_failure,
            verification=receipt.get('verification'), mismatch=mismatch,
            task_trait=state.get('task_trait'),
            executor_fingerprint=receipt.get('executor_fingerprint'),
            attempt_started_at_ms=attempt_started_at_ms,
            attempt_finished_at_ms=attempt_finished_at_ms)
    trace = _trace_entry(attempt_index, exec_seat, receipt, code,
                         include_evidence=include_evidence)
    receipt['escalation_trace'].append(trace)
    _finalize_taint(receipt, selection, state['cumulative_exec_families'])
    return trace


def _hold_terminal_result(root, args, receipt, selection, hold, attempt_index,
                          chosen_effective, anchor_intent, recent_records,
                          policy_bundle, cumulative, task_trait=None):
    if isinstance(selection, Mapping) and 'selection_diagnostics' in selection:
        receipt['selection_diagnostics'] = copy.deepcopy(
            selection.get('selection_diagnostics'))
    receipt['scheduling_decision'] = _decision_for(
        f"hold:{hold.get('code')}", selection, chosen_effective,
        anchor_intent, recent_records, args, policy_bundle,
        receipt.get('warnings'), task_trait=task_trait)
    _finalize_taint(receipt, selection, cumulative)
    if attempt_index > 1 and not getattr(args, 'no_record_usage', False):
        try:
            finalize_dispatch_telemetry_task(
                root, source_kind='cli_dispatch', dispatch_id=receipt['dispatch_id'],
                attempt_index=None,
                error_code=str(hold.get('code') or 'escalation_hold'))
        except Exception:
            pass
    return {**receipt, 'status': 'hold', 'hold': hold}, 1


def _settle_unsettled_l2(root, snapshot, attempt_summary, receipt, attempts,
                         last_reason, attempt_out, now_ts):
    """Settle a still-open L2 snapshot when an attempt leaves the happy path."""
    if not (isinstance(snapshot, dict) and snapshot.get('applied') is True
            and snapshot.get('settled') is not True):
        return
    started_now = attempt_out.get('started') is True
    if started_now:
        actual_cost = _actual_cost_value(
            {'cost_usd': attempt_out.get('cost_usd')})
        regressed = True
    else:
        actual_cost, regressed = 0.0, False
    _settle_attempt_l2(
        root, snapshot, attempt_summary, receipt,
        actual_cost=actual_cost, regressed=regressed, now_ts=now_ts)
    _sync_l2_trial_receipt(receipt, attempts, last_reason)


def _take_prefetched_selection(state, step_roles, chosen_view, chosen_effective,
                               probe_budget, author_families, failed_attempts,
                               now_ts):
    cached = state.pop('prefetched_selection', None)
    if not isinstance(cached, Mapping):
        return None
    if cached.get('step_roles') != tuple(step_roles):
        return None
    if tuple(failed_attempts or ()) or now_ts != cached.get('now_ts'):
        return None
    if probe_budget != cached.get('probe_budget'):
        return None
    if chosen_view != cached.get('config_view'):
        return None
    if chosen_effective != cached.get('effective'):
        return None
    if set(author_families or ()) != cached.get('author_families'):
        return None
    selection = cached.get('selection')
    return selection if isinstance(selection, Mapping) else None


def _attempt_selection(state, step_roles, chosen_view, chosen_effective,
                       probe_budget, now_ts, active_cooldowns, attempt_index,
                       author_families):
    failed_attempts = state.get('failed_attempts', ())
    if attempt_index == 1:
        cached = _take_prefetched_selection(
            state, step_roles, chosen_view, chosen_effective, probe_budget,
            author_families, failed_attempts, now_ts)
        if cached is not None:
            return cached
    return _select_for_step(
        state['root'], state['scan'], chosen_view, state['executors'], step_roles,
        state['audit_roles'], state['args'],
        state.get('dispatch_policy', state['policy']), state['quota'],
        state['prior_usage'], state['prior_audit'], chosen_effective, now_ts,
        active_cooldowns, author_families=author_families,
        quota_low_pools=state['quota_low_pools'], probe_budget=probe_budget,
        probe_budget_state=state['probe_budget_state'],
        package_kwargs=state.get('package_kwargs'),
        failed_attempts=failed_attempts, task_trait=state.get('task_trait'))


def _sync_package_round_floors(state) -> None:
    package = state.get('package_kwargs')
    if isinstance(package, dict) and package:
        if 'base_eligible_exec_roles' not in state:
            state['base_eligible_exec_roles'] = tuple(
                package.get('eligible_exec_roles') or ())
        base_eligible = state['base_eligible_exec_roles']
        min_rank = state['current_min_rank']
        free_trial = state['current_free_trial_min_rank']
        eff_floor = (min(min_rank, free_trial)
                     if free_trial is not None else min_rank)
        package['min_exec_rank'] = min_rank
        package['free_trial_min_rank'] = free_trial
        package['eligible_exec_roles'] = tuple(
            role for role in base_eligible
            if ROLE_RANK.get(role, 1) >= eff_floor)


def _build_dispatch_role_steps(plan, package_kwargs, cascade_plan):
    if package_kwargs is not None and plan.get('auto_escalate') is True:
        eligible = package_kwargs.get('eligible_exec_roles') or ()
        start_rank = cascade_plan.get('effective_start_min_rank', 1)
        roles = [role for role in ('EXEC-E3', 'EXEC-E2', 'EXEC-E1')
                 if role in eligible and ROLE_RANK[role] >= start_rank]
        if roles:
            return roles
    chain = plan['escalation_chain']
    return (list(chain) if plan['auto_escalate'] and len(chain) > 1
            else [tuple(plan['initial_roles'])])


def _record_failed_attempt(state, exec_seat) -> None:
    profile = exec_seat.get('profile_id') or (
        f"{exec_seat['pool']}:{exec_seat['model']}")
    state.setdefault('failed_attempts', []).append((exec_seat['role'], profile))


def _selection_hold_transition(state, receipt, hold, attempt_index,
                               total_steps, step_roles) -> bool:
    if hold.get('code') == 'execution_claim_mismatch':
        return False
    package = state.get('package_kwargs')
    if package is not None and package:
        if (state.get('current_free_trial_min_rank') is not None
                and attempt_index < total_steps):
            state['current_free_trial_min_rank'] = None
        else:
            return False
    elif attempt_index >= total_steps:
        return False
    receipt['escalation_trace'].append({
        'attempt_index': attempt_index, 'role': step_roles[0],
        'status': 'hold_escalated', 'reason': hold.get('code')})
    return True


def _package_failure_terminal(state, exec_seat, selection) -> bool:
    ran_rank = ROLE_RANK.get(exec_seat.get('role'), 1)
    if ran_rank == 3:
        return True
    if ran_rank == 2:
        state['current_free_trial_min_rank'] = None
        state['current_min_rank'] = 3
        return False
    role = exec_seat.get('role')
    credit = _seat_credit_multiplier(
        exec_seat, selection.get('allocation'), role)
    if (not isinstance(credit, bool) and credit == 0.0
            and state.get('current_free_trial_min_rank') is not None):
        state['free_trials_used'] = int(state.get('free_trials_used') or 0) + 1
        plan = state.get('cascade_plan') if isinstance(
            state.get('cascade_plan'), Mapping) else {}
        max_trials = plan.get('max_free_trials', 1)
        if state['free_trials_used'] >= max_trials:
            state['current_free_trial_min_rank'] = None
    if state.get('current_min_rank') == 1:
        state['current_min_rank'] = 2
    return False


def _escalation_target_available(state, attempt_index, total_steps) -> bool:
    if attempt_index >= total_steps:
        return False
    package = state.get('package_kwargs')
    if not (isinstance(package, Mapping) and package):
        return True
    eligible = package.get('eligible_exec_roles') or ()
    floor = state.get('current_min_rank', 1)
    free_floor = state.get('current_free_trial_min_rank')
    if free_floor is not None:
        floor = min(floor, free_floor)
    return any(ROLE_RANK.get(role, 1) >= floor for role in eligible)


def _handle_attempt_failure(receipt, plan, state, selection, trace,
                            attempt_index, total_steps, exec_seat, code,
                            attempt_out, not_started, attempt_id):
    args, root = state['args'], state['root']
    if not_started:
        if attempt_index < total_steps:
            _gate_escalation(
                root, attempt_id, attempt_out, receipt, trace,
                exec_root=state.get('exec_root'))
        return (receipt, code) if attempt_index >= total_steps else None
    if attempt_index >= total_steps:
        _record_failed_attempt(state, exec_seat)
        return receipt, 2
    block = _gate_escalation(
        root, attempt_id, attempt_out, receipt, trace,
        exec_root=state.get('exec_root'))
    if block is not None:
        _finalize_blocked_attempt(root, args, receipt, attempt_index, block)
        return receipt, 2
    if trace.get('stop_proof_status') != 'proven':
        _finalize_blocked_attempt(
            root, args, receipt, attempt_index, receipt.get('stop_proof') or {})
        return receipt, 2
    _record_failed_attempt(state, exec_seat)
    if state.get('package_kwargs') and _package_failure_terminal(
            state, exec_seat, selection):
        return receipt, 2
    if not _escalation_target_available(state, attempt_index, total_steps):
        return receipt, 2
    hold = _prepare_escalation_handoff(
        receipt, state, selection, trace, attempt_index, exec_seat, code)
    if hold is not None:
        return _hold_terminal_result(
            root, args, receipt, selection, hold, attempt_index,
            state['effective'], state['anchor_intent'], state['recent_records'],
            state['policy_bundle'], state['cumulative_exec_families'],
            task_trait=state.get('task_trait'))
    return None


def _apply_selected_attempt(receipt, selection, chosen_effective, anchor_intent,
                            recent_records, args, policy_bundle, state) -> None:
    seats_payload = {'execution': selection['exec_seats'],
                     'audit': selection['audit_seats']}
    if selection.get('advisory_seats'):
        seats_payload['advisory'] = selection['advisory_seats']
    receipt['seats'] = seats_payload
    receipt['allocation'] = selection['allocation']
    if 'quorum_shortage_resolution' in selection:
        receipt['quorum_shortage_resolution'] = selection['quorum_shortage_resolution']
    receipt['scheduling_decision'] = _decision_for(
        'selected', selection, chosen_effective, anchor_intent,
        recent_records, args, policy_bundle, receipt.get('warnings'),
        task_trait=state.get('task_trait'))


def _run_attempt_steps(receipt, plan, role_steps, now_ts, state):
    root, effective = state['root'], state['effective']
    args = state['args']
    policy_bundle = state['policy_bundle']
    anchor_intent, recent_records = state['anchor_intent'], state['recent_records']
    cumulative = state['cumulative_exec_families']
    attempts, last_reason = [], None
    total_steps = len(role_steps)
    state['baseline_workspace_state'] = _maybe_capture_baseline_state(
        state, plan, total_steps)
    for attempt_index, step in enumerate(role_steps, 1):
        _reset_attempt_evidence(receipt)
        step_roles = (step,) if isinstance(step, str) else tuple(step)
        active_cooldowns = _load_active_cooldowns(root, now_ts)
        snapshot = _prepare_dispatch_l2_snapshot(state, root, now_ts)
        max_tokens = _snapshot_max_tokens(snapshot)
        attempt_summary = _public_l2_attempt_summary(attempt_index, snapshot)
        attempts.append(attempt_summary)
        if snapshot.get('applied') is not True:
            last_reason = snapshot.get('reason')
        _sync_l2_trial_receipt(receipt, attempts, last_reason)
        attempt_out = {}
        try:
            (chosen_view, chosen_effective,
             probe_budget) = _attempt_trial_inputs(
                snapshot, state['config_view'], effective,
                state['probe_budget'], args)
            _sync_package_round_floors(state)
            selection = _attempt_selection(
                state, step_roles, chosen_view, chosen_effective, probe_budget,
                now_ts, active_cooldowns, attempt_index,
                state['initial_author_families'] | cumulative)
            _record_selection_summary(receipt, selection)
            if 'package_routing' in selection:
                receipt['package_routing'] = selection['package_routing']
            hold = (_execution_claim_hold(args, selection, receipt, chosen_effective)
                    or _selection_hold(selection))
            if hold is not None:
                _settle_attempt_l2(
                    root, snapshot, attempt_summary, receipt,
                    actual_cost=0.0, regressed=False, now_ts=now_ts)
                _sync_l2_trial_receipt(receipt, attempts, last_reason)
                if _selection_hold_transition(
                        state, receipt, hold, attempt_index, total_steps,
                        step_roles):
                    now_ts = _next_now_ts(args, now_ts, attempt_index)
                    continue
                return _hold_terminal_result(
                    root, args, receipt, selection, hold, attempt_index,
                    chosen_effective, anchor_intent, recent_records,
                    policy_bundle, cumulative, task_trait=state.get('task_trait'))
            _apply_selected_attempt(
                receipt, selection, chosen_effective, anchor_intent,
                recent_records, args, policy_bundle, state)
            attempt_id = f"{receipt['dispatch_id']}:a{attempt_index}"
            (receipt, code, attempt_out, exec_seat, token_usage,
             cost_estimate, attempt_started_at_ms,
             attempt_finished_at_ms) = _finish_timed_attempt(
                receipt, state, selection, attempt_id, attempt_out,
                max_tokens=max_tokens, step_now_ts=now_ts)
            _settle_attempt_l2(
                root, snapshot, attempt_summary, receipt,
                actual_cost=_actual_cost_value(cost_estimate),
                regressed=None, code=code, now_ts=now_ts)
            _sync_l2_trial_receipt(receipt, attempts, last_reason)
            not_started = _attempt_not_started(
                attempt_out.get('task_status'), attempt_out.get('outcome'))
            trace = _record_attempt_completion(
                receipt, plan, state, selection, step_roles, attempt_index,
                now_ts, exec_seat, code, token_usage, cost_estimate,
                attempt_index > 1 or (code != 0 and attempt_index < total_steps),
                total_steps=total_steps, record_post=not not_started,
                accumulate_family=not not_started,
                attempt_started_at_ms=attempt_started_at_ms,
                attempt_finished_at_ms=attempt_finished_at_ms)
            if code == 0:
                return receipt, code
            outcome = _handle_attempt_failure(
                receipt, plan, state, selection, trace, attempt_index,
                total_steps, exec_seat, code, attempt_out, not_started,
                attempt_id)
            if outcome is not None:
                return outcome
            now_ts = _next_now_ts(args, now_ts, attempt_index)
        except OSError:
            _reset_attempt_evidence(receipt)
            raise
        finally:
            _settle_unsettled_l2(
                root, snapshot, attempt_summary, receipt, attempts,
                last_reason, attempt_out, now_ts)
    return receipt, 2

def _pre_record(args, root, exec_seat, audit_pools, *, selection=None,
                attempt_id=None, effective=None) -> dict | None:
    if args.no_record_usage or args.prior_pool_usage is not None:
        return None
    result = record_project_pool_dispatch(
        root, exec_pools=[exec_seat['pool']], audit_reservations=list(audit_pools),
        role=exec_seat['role'], model=exec_seat['model'], now_ts=args.now_ts,
        attempt_id=attempt_id,
        exec_deficit_step=_deficit_step_for_seat(
            (selection or {}).get('allocation', selection), exec_seat['role'], exec_seat['pool']),
        **_deficit_record_options(effective))
    return {'recorded': True, 'pool': exec_seat['pool'], 'usage': result['exec_usage'],
            'audit_usage': result['audit_usage']}


def _deficit_record_options(effective):
    policy = effective if isinstance(effective, Mapping) else {}
    return {
        'weights': policy.get('pool_usage_weights'),
        'half_life_sec': policy.get('deficit_decay_half_life_sec', 86400.0),
        'clamp_max': policy.get('deficit_clamp_max', 2.0),
    }

def _run_task(exec_seat, executors, prompt, root, policy, before_run=None, args=None,
              auth_prompt=None, attempt_id=None, attempt_out=None,
              max_tokens=None, step_now_ts=None, exec_root=None) -> dict:
    entry = match_executor_profile(executors, exec_seat['pool'], exec_seat['model'], mode='work')
    validate_executor_model_identity(entry, exec_seat['model'])
    exec_fp = compute_executor_fingerprint(entry)
    runnable, capability = effective_entry(entry)
    patterns = semantic_failure_patterns(runnable)
    invoked_at = _effective_ts(args, step_now_ts=step_now_ts)
    if capability['status'] == 'unsupported':
        return {'status': 'non_interactive_unsupported', 'entry': runnable,
                'capability': capability, 'patterns': patterns,
                'invoked_at': invoked_at,
                'completed_at': _effective_ts(
                    args, min_ts=invoked_at, step_now_ts=step_now_ts),
                'executor_fingerprint': exec_fp}
    original = runnable
    task_prompt_for_auth = auth_prompt if auth_prompt is not None else prompt
    runnable, exec_root = _adapt_packaged_patch_runnable(
        runnable, task_prompt_for_auth, root, args=args,
        declared_write_set=getattr(args, '_resolved_declared_write_set', None),
        exec_root=exec_root)
    verify_handled = _executor_handles_verify(runnable)
    runnable = _apply_executor_token_cap(runnable, max_tokens)
    recorded = before_run() if before_run is not None else None
    dispatch_policy, _meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    options = {'evidence_policy': dispatch_policy}
    if _accepts_keyword(run_declarative_executor, 'evidence_root'):
        options['evidence_root'] = root
    if _accepts_keyword(run_declarative_executor, 'invalidation_tier'):
        options['invalidation_tier'] = 'verified_isolated_write'
    if attempt_id and _accepts_keyword(run_declarative_executor, 'attempt_launch_record'):
        options['attempt_launch_record'] = _attempt_launch_record(attempt_id, exec_root, root)
    if (getattr(args, 'now_ts', None) is not None
            and _accepts_keyword(run_declarative_executor, 'evidence_now_ts')):
        options['evidence_now_ts'] = int(
            step_now_ts if step_now_ts is not None else args.now_ts)
    if isinstance(attempt_out, dict):
        attempt_out['started'] = True
    outcome = run_declarative_executor(runnable, prompt, exec_root, **options)
    task = {'status': 'dispatched', 'outcome': outcome, 'capability': capability,
            'patterns': patterns, 'pool_usage_recorded': recorded,
            'invoked_at': invoked_at,
            'completed_at': _effective_ts(
                args, min_ts=invoked_at, step_now_ts=step_now_ts),
            'executor_fingerprint': exec_fp,
            'verify_handled_by_executor': verify_handled}
    if runnable is not original or Path(exec_root) != Path(root):
        task['adapted_workspace'] = str(exec_root)
    return task


def _executor_handles_verify(runnable) -> bool:
    """True when the packaged executor already ran the forwarded verify command."""
    if not isinstance(runnable, dict):
        return False
    boundary = runnable.get('capability_boundary')
    if not (isinstance(boundary, Mapping)
            and boundary.get('execution_style') == 'packaged_context_patch_apply'):
        return False
    argv = runnable.get('argv_template')
    return isinstance(argv, (list, tuple)) and '--verify-cmd' in argv


def _verify_work_dir(args, root, exec_root=None) -> Path:
    """Resolve the effective directory in which verification must run."""
    if exec_root is not None:
        return Path(exec_root).resolve()
    workspace = getattr(args, 'work_workspace', None)
    if workspace is not None:
        return Path(workspace).resolve()
    return Path(root).resolve()


# Re-exported from synodx.orchestration.escalation_workspace / escalation_handoff (L4).
_norm_escalation_path = _ew._norm_escalation_path
_is_ephemeral_bytecode_cache_path = _ew._is_ephemeral_bytecode_cache_path
_parse_index_blobs = _ew._parse_index_blobs
_parse_rename_endpoints = _ew._parse_rename_endpoints
_dict_changed_paths = _ew._dict_changed_paths
_path_allowed_in_writeset = _ew._path_allowed_in_writeset
_escalation_hold = _ew._escalation_hold
_is_git_workspace = _eh._is_git_workspace
_append_handoff_summary = _eh._append_handoff_summary


def _verify_git_head(work_dir: Path, *, run_subprocess=None):
    return _ew._verify_git_head(work_dir, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _git_capture_bytes(work_dir, *args, run_subprocess=None):
    return _ew._git_capture_bytes(work_dir, *args, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _capture_escalation_workspace_state(
    exec_root, *, run_subprocess=None, capture_snapshot_fn=None,
) -> dict:
    return _ew._capture_escalation_workspace_state(
        exec_root, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess,
        capture_snapshot_fn=(capture_git_workspace_snapshot
                             if capture_snapshot_fn is None else capture_snapshot_fn))


def _commit_changed_paths(exec_root, old_head, new_head, *, run_subprocess=None):
    return _ew._commit_changed_paths(
        exec_root, old_head, new_head, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _check_escalation_workspace(exec_root, baseline_state, after_state,
                                resolved_ws, *, run_subprocess=None):
    return _ew._check_escalation_workspace(
        exec_root, baseline_state, after_state, resolved_ws, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _resolve_git_toplevel(exec_root, *, run_subprocess=None) -> Path | None:
    return _eh._resolve_git_toplevel(exec_root, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _maybe_capture_baseline_state(state, plan, total_steps, **kwargs):
    kwargs.setdefault('run_subprocess', subprocess.run)
    kwargs.setdefault('capture_workspace_state_fn', _capture_escalation_workspace_state)
    return _eh._maybe_capture_baseline_state(state, plan, total_steps, **kwargs)


def _escalation_diff_stat(exec_root, baseline_head, allowed_paths, *,
                          run_subprocess=None) -> str:
    return _eh._escalation_diff_stat(
        exec_root, baseline_head, allowed_paths, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _rebuild_handoff_prompt(state, changed_paths, receipt, baseline_state, *,
                            run_subprocess=None) -> str:
    return _eh._rebuild_handoff_prompt(
        state, changed_paths, receipt, baseline_state, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _prepare_escalation_handoff(receipt, state, selection, trace, attempt_index,
                                exec_seat, code, **kwargs):
    kwargs.setdefault('run_subprocess', subprocess.run)
    kwargs.setdefault('capture_workspace_state_fn', _capture_escalation_workspace_state)
    return _eh._prepare_escalation_handoff(
        receipt, state, selection, trace, attempt_index, exec_seat, code, **kwargs)


def _as_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    return value if isinstance(value, str) else ''


def _verify_output_excerpt(stdout, stderr, max_chars=4000) -> str:
    text = _as_text(stdout) + _as_text(stderr)
    limit = (max_chars if isinstance(max_chars, int)
             and not isinstance(max_chars, bool) and max_chars >= 0 else 4000)
    if limit <= 0:
        return ''
    return text[-limit:]


def _stop_verify_process_tree(proc) -> bool:
    pid = getattr(proc, 'pid', None)
    tree_killed = False
    if isinstance(pid, int) and pid > 0:
        if os.name == 'nt':
            try:
                res = subprocess.run(
                    ['taskkill', '/F', '/T', '/PID', str(pid)],
                    capture_output=True, timeout=30)
                tree_killed = res.returncode == 0
            except (OSError, subprocess.SubprocessError):
                tree_killed = False
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
                tree_killed = True
            except ProcessLookupError:
                tree_killed = True
            except (OSError, AttributeError):
                try:
                    os.killpg(pid, signal.SIGKILL)
                    tree_killed = True
                except ProcessLookupError:
                    tree_killed = True
                except OSError:
                    tree_killed = False
    try:
        proc.kill()
    except (OSError, AttributeError):
        pass
    try:
        proc.wait(timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return False
    poll = getattr(proc, 'poll', None)
    parent_exited = (poll() is not None if callable(poll)
                     else getattr(proc, 'returncode', None) is not None)
    return bool(tree_killed and parent_exited)


def _run_explicit_verify(verify_cmd: str, work_dir: Path, *,
                         max_excerpt_chars: int = 4000) -> tuple:
    """Run verify in its own process group; report timeout and stop proof."""
    started = time.time()
    group = ({'creationflags': getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)}
             if os.name == 'nt' else {'start_new_session': True})
    env = dict(os.environ)
    bcb_fold = fold_env_key('PYTHONDONTWRITEBYTECODE')
    if not any(fold_env_key(k) == bcb_fold for k in env):
        env['PYTHONDONTWRITEBYTECODE'] = '1'
    try:
        proc = subprocess.Popen(
            verify_cmd, shell=True, cwd=str(work_dir), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', **group)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        finished = time.time()
        return 1, started, max(finished, started), '', False, True
    timed_out, stop_proven, excerpt = False, True, ''
    try:
        stdout, stderr = proc.communicate(timeout=900)
        try:
            exit_code = int(proc.returncode)
        except (TypeError, ValueError):
            exit_code = 1
        excerpt = _verify_output_excerpt(stdout, stderr, max_excerpt_chars)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 1
        stop_proven = _stop_verify_process_tree(proc)
        try:
            rest_out, rest_err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stop_proven = False
            rest_out, rest_err = '', ''
        except (subprocess.SubprocessError, OSError, ValueError, TypeError):
            rest_out, rest_err = '', ''
        combined = ''.join((
            _as_text(getattr(exc, 'output', None)),
            _as_text(getattr(exc, 'stderr', None)),
            _as_text(rest_out), _as_text(rest_err)))
        excerpt = _verify_output_excerpt(combined, '', max_excerpt_chars)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        exit_code, excerpt = 1, ''
    finished = time.time()
    return (exit_code, started, max(finished, started), excerpt,
            timed_out, stop_proven)


def _packaged_verify_exit_code(outcome) -> tuple[int, bool]:
    if not isinstance(outcome, Mapping):
        return 1, False
    code = outcome.get('exit_code')
    if isinstance(code, bool) or not isinstance(code, int):
        return 1, False
    if code != 0:
        return code, False
    if outcome.get('ok') is False or outcome.get('error_code'):
        return 1, False
    return 0, True


def _record_explicit_verification(args, receipt, root, *,
                                  verify_handled_by_executor: bool,
                                  executor_outcome=None, exec_root=None) -> None:
    """Bind one real verification run into the top-level receipt."""
    verify_cmd = getattr(args, 'verify_cmd', None)
    if not isinstance(verify_cmd, str) or not verify_cmd.strip():
        return
    work_dir = _verify_work_dir(args, root, exec_root)
    execution = receipt.get('execution')
    if isinstance(execution, dict):
        execution.setdefault('observed_model_id', 'unknown')
    timed_out, stop_proven, output_excerpt = False, True, ''
    if verify_handled_by_executor:
        started = time.time()
        finished = max(time.time(), started)
        exit_code, passed = _packaged_verify_exit_code(executor_outcome)
        if isinstance(executor_outcome, Mapping):
            raw = executor_outcome.get('verify_output_excerpt')
            if not isinstance(raw, str):
                raw = executor_outcome.get('stderr_excerpt') or ''
            output_excerpt = _verify_output_excerpt(raw, '', 4000)
    else:
        (exit_code, started, finished, output_excerpt, timed_out,
         stop_proven) = _run_explicit_verify(verify_cmd, work_dir)
        passed = exit_code == 0
    receipt['verification'] = {
        'verify_cmd_sha256': hashlib.sha256(
            verify_cmd.encode('utf-8')).hexdigest(),
        'worktree_root': str(work_dir),
        'git_commit': _verify_git_head(work_dir),
        'exit_code': exit_code,
        'started_at': started,
        'finished_at': finished,
        'status': 'passed' if passed else 'failed',
        'output_excerpt': output_excerpt,
        'timed_out': bool(timed_out),
        'stop_proven': bool(stop_proven),
    }


def _execution_block(task, exec_seat) -> dict:
    watchdog = {'killed_tree': False, 'qualified_stop_proven': False, 'stall_reason': None,
                'liveness_mode': None, 'was_active_at_timeout': False,
                'last_activity_age_sec': None}
    if task['status'] == 'non_interactive_unsupported':
        return {'ran_seat_role': exec_seat['role'], 'non_interactive': task['capability'],
                'semantic_state': None, 'exit_code': None,
                'error_code': 'non_interactive_unsupported', 'duration_ms': None,
                'stderr_excerpt': None, **watchdog}
    outcome = task['outcome']
    return {'ran_seat_role': exec_seat['role'], 'non_interactive': task['capability'],
            'semantic_state': evaluate_semantic_state(outcome, task['patterns']),
            'exit_code': outcome['exit_code'], 'error_code': outcome['error_code'],
            'duration_ms': outcome['duration_ms'], 'stderr_excerpt': outcome['stderr_excerpt'],
            'killed_tree': bool(outcome.get('killed_tree', False)),
            'qualified_stop_proven': bool(outcome.get('qualified_stop_proven', False)),
            'stall_reason': outcome.get('stall_reason'), 'liveness_mode': outcome.get('liveness_mode'),
            'was_active_at_timeout': bool(outcome.get('was_active_at_timeout', False)),
            'last_activity_age_sec': outcome.get('last_activity_age_sec')}

def _maybe_auto_gc(root: Path) -> dict:
    """Terminal cleanup hook: summary only, never an exception out of `dispatch`."""
    try:
        policy = load_effective_config(root)['effective'].get('runtime_gc_policy')
        result = maybe_auto_gc_on_terminal(root, policy=policy)
    except (RuntimeGcExecutionError, RuntimeGcPolicyError, LayeredConfigError,
            GcAdmissionError, OSError, ValueError) as error:
        return {'triggered': False,
                'reason': f"auto_gc_error:{getattr(error, 'code', type(error).__name__)}"}
    receipt = result.get('receipt') or {}
    plan_id = (result.get('plan') or {}).get('plan_id')
    receipt_path = None
    if result.get('receipt') is not None and plan_id:
        receipt_path = str(Path(root) / 'coordination' / '.runtime' / 'gc-receipts'
                           / f'auto-gc-{plan_id}.json')
    return {'triggered': bool(result.get('triggered')), 'reason': result.get('reason'),
            'deleted_count': receipt.get('deleted_count'),
            'freed_bytes': receipt.get('freed_bytes'), 'receipt_path': receipt_path}

def _finish(args, root, receipt, selection, prompt, policy, executors,
            auth_prompt=None, attempt_id=None, attempt_out=None,
            policy_bundle=None, max_tokens=None, step_now_ts=None,
            exec_root=None, cascade_policy=None, task_trait=None,
            effective=None) -> tuple[dict, int]:
    exec_seat = selection['exec_seats'][0]
    pools = [seat['pool'] for seat in selection['audit_seats']]
    task = _run_task(exec_seat, executors, prompt, root, policy,
                     lambda: _pre_record(args, root, exec_seat, pools,
                                         selection=selection, attempt_id=attempt_id,
                                         effective=effective), args=args,
                     auth_prompt=auth_prompt, attempt_id=attempt_id,
                     attempt_out=attempt_out, max_tokens=max_tokens,
                     step_now_ts=step_now_ts, exec_root=exec_root)
    outcome = task.get('outcome')
    if isinstance(attempt_out, dict):
        attempt_out['outcome'] = outcome
        attempt_out['task_status'] = task.get('status')
        _, cost_estimate = _attempt_usage_cost(
            outcome, exec_seat, policy_bundle)
        attempt_out['cost_usd'] = _actual_cost_value(cost_estimate)
    receipt['execution'] = _execution_block(task, exec_seat)
    receipt['executor_fingerprint'] = task.get('executor_fingerprint')
    exec_stop_proven = bool(receipt['execution'].get('qualified_stop_proven', False))
    receipt['execution']['executor_qualified_stop_proven'] = exec_stop_proven
    if 'adapted_workspace' in task:
        receipt['adapted_workspace'] = task['adapted_workspace']
    reply = outcome.get('reply_text', '') if outcome else ''
    if task['status'] == 'non_interactive_unsupported':
        if args.output is not None:
            write_reply(args.output, reply)
        receipt['output'] = reply_record(reply, args.output)
        receipt.update(status='non_interactive_unsupported', pool_usage_recorded={'recorded': False})
        return receipt, 2
    receipt['status'] = 'dispatched'
    receipt['pool_usage_recorded'] = task['pool_usage_recorded'] or {'recorded': False}
    semantic_ok = receipt['execution']['semantic_state'] == 'ok'
    dispatch_policy, _policy_meta = with_dispatch_evidence_defaults(
        policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    ttl_seconds, ttl_source = resolve_effective_dispatch_ttl(
        getattr(args, 'evidence_ttl_seconds', None), policy,
        'verified_isolated_write')
    invoked_at = task.get('invoked_at')
    if invoked_at is None:
        invoked_at = _effective_ts(args, step_now_ts=step_now_ts)
    completed_at = task.get('completed_at')
    if completed_at is None:
        completed_at = _effective_ts(
            args, min_ts=invoked_at, step_now_ts=step_now_ts)
    renewal, invalidation = _post_invocation_evidence(
        root, pool=exec_seat.get('pool'), model=exec_seat.get('model'),
        tier='verified_isolated_write', outcome=outcome,
        semantic_state=receipt['execution']['semantic_state'], verdict_ok=True,
        policy=policy, dispatch_policy=dispatch_policy,
        ttl_seconds=ttl_seconds, ttl_source=ttl_source,
        invoked_at=invoked_at, completed_at=completed_at,
        executor_fingerprint=task.get('executor_fingerprint'))
    receipt['evidence_renewal'] = renewal
    receipt.pop('evidence_invalidation', None)
    if invalidation is not None:
        invalidation = {**invalidation, 'pool': exec_seat['pool'],
                        'model': exec_seat['model']}
        receipt['evidence_invalidation'] = invalidation
    mismatch = renewal.get('reason') == 'observed_model_mismatch'
    verify_handled = bool(task.get('verify_handled_by_executor'))
    if verify_handled or (semantic_ok and not mismatch):
        _record_explicit_verification(
            args, receipt, root, verify_handled_by_executor=verify_handled,
            executor_outcome=outcome, exec_root=exec_root)
    verify_rec = receipt.get('verification')
    verify_timed_out = bool(
        isinstance(verify_rec, Mapping) and verify_rec.get('timed_out'))
    verify_stop_proven = bool(
        isinstance(verify_rec, Mapping) and verify_rec.get('stop_proven'))
    receipt['execution']['qualified_stop_proven'] = bool(
        exec_stop_proven and (not verify_timed_out or verify_stop_proven))
    verify_failed = (isinstance(verify_rec, Mapping)
                     and verify_rec.get('status') == 'failed')
    escalate_verify = bool((cascade_policy or {}).get(
        'escalate_on_verify_failure', True))
    _update_finish_scheduling_decision(
        receipt, semantic_ok, verify_rec, task_trait,
        task.get('executor_fingerprint'))
    if args.output is not None:
        try:
            write_reply(args.output, reply)
        except OSError as err:
            setattr(err, 'evidence_renewal', renewal)
            if invalidation is not None:
                setattr(err, 'evidence_invalidation', invalidation)
            raise
    receipt['output'] = reply_record(reply, args.output)
    if semantic_ok and not mismatch and not (verify_failed and escalate_verify):
        receipt['auto_gc'] = _maybe_auto_gc(root)
        return receipt, 0
    return receipt, 2


def _update_finish_scheduling_decision(receipt, semantic_ok, verify_rec,
                                       task_trait, executor_fingerprint) -> None:
    decision = receipt.get('scheduling_decision')
    if not isinstance(decision, dict):
        return
    decision.update({
        'task_trait': task_trait,
        'invocation_ok': bool(semantic_ok),
        'verification_ok': (None if not isinstance(verify_rec, Mapping)
                            else verify_rec.get('status') == 'passed'),
        'executor_fingerprint': executor_fingerprint,
    })

def _audit_request_fields(args) -> dict:
    role = _audit_required_text(
        getattr(args, 'audit_exec_seat', None), 'invalid_audit_seat_role')
    expected = _audit_expected_verdict(role)
    pool_raw = getattr(args, 'audit_seat_pool', None)
    model_raw = getattr(args, 'audit_seat_model', None)
    pool = (pool_raw.strip() if isinstance(pool_raw, str)
            and pool_raw.strip() and pool_raw.strip() != 'auto' else None)
    model = (model_raw.strip() if isinstance(model_raw, str)
             and model_raw.strip() else None)
    if model is not None and pool is None:
        raise ValueError('audit_seat_pool_required')
    if getattr(args, 'raw_output', None) is None:
        raise ValueError('audit_raw_output_required')
    if getattr(args, 'wp_audit_receipt', None) is None:
        raise ValueError('audit_wp_receipt_required')
    wp_id = _audit_required_text(getattr(args, 'wp_id', None), 'wp_id_required')
    slice_id = _audit_required_text(getattr(args, 'slice_id', None), 'slice_id_required')
    code_anchor = _audit_required_text(
        getattr(args, 'code_anchor', None), 'invalid_code_anchor')
    if re.fullmatch(r'[0-9a-f]{40}', code_anchor) is None:
        raise ValueError('invalid_code_anchor')
    return {'role': role, 'expected': expected, 'pool': pool, 'model': model,
            'wp_id': wp_id, 'slice_id': slice_id, 'code_anchor': code_anchor}


def _normalize_audit_families(values) -> set[str]:
    if values is None or isinstance(values, (list, tuple, set, frozenset)) and not values:
        return set()
    try:
        tokens = normalize_family_tokens(values)
    except SelectionPolicyError:
        raise ValueError('audit_family_invalid') from None
    out = {token.lower() for token in tokens}
    if not out or any(token in UNKNOWN_FAMILY_SENTINELS for token in out):
        raise ValueError('audit_family_invalid')
    return out


def _audit_author_receipts(args) -> tuple[set[str], list[dict]]:
    """Validate --author-receipt files and extract the complete author taint set."""
    from . import dispatch_audit_wave as daw
    families: set[str] = set()
    rows: list[dict] = []
    wp_id = getattr(args, 'wp_id', None)
    for raw in getattr(args, 'author_receipt', None) or ():
        try:
            path = Path(raw)
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            payload = json.loads(data.decode('utf-8'))
        except (OSError, ValueError, UnicodeError):
            raise ValueError('audit_author_receipt_invalid') from None
        if not isinstance(payload, Mapping):
            raise ValueError('audit_author_receipt_invalid')
        ok, _reason = daw._validate_author_receipt_payload(payload, path, wp_id)
        if not ok:
            raise ValueError('audit_author_receipt_invalid')
        renewal = payload.get('evidence_renewal')
        if (isinstance(renewal, Mapping)
                and renewal.get('reason') == 'observed_model_mismatch'):
            raise ValueError('audit_author_receipt_invalid')
        extracted = {
            fam.strip().lower()
            for fam in dgg.extract_author_taint_families(payload)
            if isinstance(fam, str) and fam.strip()
        }
        if not extracted or any(fam in UNKNOWN_FAMILY_SENTINELS for fam in extracted):
            raise ValueError('audit_author_receipt_invalid')
        families.update(extracted)
        rows.append({'path': str(path), 'sha256': digest,
                     'extracted_families': sorted(extracted)})
    return families, rows


def _audit_author_context(args) -> dict:
    """Assemble author taint, exclude and same-origin family sets for one dispatch."""
    author_args = _normalize_audit_families(getattr(args, 'author_family', None))
    receipt_fams, receipt_rows = _audit_author_receipts(args)
    effective_tainted = author_args | receipt_fams
    exclude_fams = _normalize_audit_families(getattr(args, 'exclude_family', None))
    formal_fams = _normalize_audit_families(getattr(args, 'formal_seat_family', None))
    return {
        'effective_tainted': effective_tainted,
        'author_receipts': receipt_rows,
        'exclude_families': exclude_fams,
        'formal_seat_families': formal_fams,
        'same_origin_families': effective_tainted | formal_fams,
        'formal_exclude_families': effective_tainted | exclude_fams,
    }


def _audit_seat_tier(fields) -> str:
    """Classify full-auto / locked-pool / explicit-dual seat selection."""
    pool, model = fields.get('pool'), fields.get('model')
    if pool and model:
        return 'explicit'
    if pool:
        return 'locked_pool'
    return 'auto'


def _audit_seat_deselected(selection, fields) -> bool:
    return any(
        isinstance(row, Mapping)
        and row.get('backend_pool_id') == fields['pool']
        and row.get('model_id') == fields['model']
        for row in (selection.get('deselected_profiles') or ())
    )


def _audit_binding_matches(selection_policy, fields) -> bool:
    bindings = selection_policy.get('role_model_bindings') or {}
    raw = bindings.get(fields['role'])
    if raw is None:
        return True
    kind, target = parse_role_binding_target(str(raw))
    profile_id = encode_model_key(fields['pool'], fields['model'])
    return _role_binding_matches(kind, target, fields['model'], profile_id)


def _degraded_review_tier_allowed(effective, role, tier, *,
                                 shortage_decision=None,
                                 profile_id=None,
                                 policy_digest=None) -> bool:
    if not isinstance(role, str) or not role.startswith('REVIEW'):
        return False
    source = effective if isinstance(effective, Mapping) else {}
    if source.get('audit_quorum_shortage_strategy') != 'advisory_plus_2r1s_degraded':
        return False
    if not shortage_advisory_allowed(source):
        return False
    count = source.get('advisory_seat_count')
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return False
    tiers = source.get('degraded_audit_fallback_tiers')
    tiers = tiers if tiers is not None else _DEFAULT_DEGRADED_FALLBACK_TIERS
    try:
        allowed = set(_normalized_degraded_fallback_tiers(tiers))
    except ValueError:
        return False
    normalized_tier = normalize_capability_tier(
        tier, taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
    if normalized_tier not in allowed:
        return False
    if not isinstance(shortage_decision, Mapping):
        return False
    if shortage_decision.get('triggered') is not True:
        return False
    if shortage_decision.get('strategy') != 'advisory_plus_2r1s_degraded':
        return False
    sd_digest = shortage_decision.get('effective_policy_digest')
    if sd_digest is not None and policy_digest is not None and sd_digest != policy_digest:
        return False
    degraded_seats = shortage_decision.get('degraded_seats')
    if not isinstance(degraded_seats, (list, tuple)):
        return False
    return any(
        isinstance(s, Mapping)
        and s.get('role') == role
        and s.get('profile_id') == profile_id
        and normalize_capability_tier(
            s.get('tier'), taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION
        ) == normalized_tier
        for s in degraded_seats
    )


def _audit_config_gate_flags(effective) -> tuple[bool, bool]:
    """Return config-level (readonly_repo, sensitive_read_isolation) flags."""
    eff = effective if isinstance(effective, Mapping) else {}
    plugins = eff.get('plugin_configs')
    gate_cfg: Mapping = {}
    if isinstance(plugins, Mapping) and 'audit_readonly_gate' in plugins:
        raw_gate = plugins.get('audit_readonly_gate')
        if not isinstance(raw_gate, Mapping):
            raise ValueError('audit_readonly_gate_config_invalid')
        for key in ('require_readonly_repo', 'require_sensitive_read_isolation'):
            if key in raw_gate and type(raw_gate[key]) is not bool:
                raise ValueError('audit_readonly_gate_config_invalid')
        gate_cfg = raw_gate
    for key in ('require_readonly_repo', 'require_sensitive_read_isolation'):
        if key in eff and eff[key] is not None and type(eff[key]) is not bool:
            raise ValueError('audit_readonly_gate_config_invalid')
    cfg_sri = (
        gate_cfg.get('require_sensitive_read_isolation') is True
        or eff.get('require_sensitive_read_isolation') is True
    )
    cfg_ro = (
        gate_cfg.get('require_readonly_repo') is True
        or eff.get('require_readonly_repo') is True
        or cfg_sri
    )
    return cfg_ro, cfg_sri


def _audit_readonly_flags(args, effective) -> tuple[bool, bool]:
    cfg_ro, cfg_sri = _audit_config_gate_flags(effective)
    req_sri = bool(getattr(args, 'require_sensitive_read_isolation', False) or cfg_sri)
    req_ro = bool(req_sri or getattr(args, 'require_readonly_repo', False) or cfg_ro)
    return req_ro, req_sri


def resolve_audit_seat_capability(
    role: str,
    *,
    audit_purpose: str = 'general',
    cli_context_mode: str | None = None,
    effective=None,
    cli_require_readonly_repo: bool = False,
    cli_require_sri: bool = False,
    is_wave_or_batch: bool = False,
) -> dict:
    """Resolve one seat's immutable capability requirement from policy and CLI."""
    eff = effective if isinstance(effective, Mapping) else {}
    cfg_ro, cfg_sri = _audit_config_gate_flags(eff)
    return resolve_audit_capability_requirement(
        role,
        audit_purpose=audit_purpose,
        cli_context_mode=cli_context_mode,
        audit_policy=eff.get('audit_capability_policy'),
        legacy_require_readonly_repo=cfg_ro,
        cli_require_readonly_repo=cli_require_readonly_repo,
        cli_require_sri=cli_require_sri,
        config_require_sri=cfg_sri,
        is_wave_or_batch=is_wave_or_batch,
    )


def _audit_capability_policy(effective) -> dict:
    from .user_selection_policy import default_audit_capability_policy
    raw = effective.get('audit_capability_policy') if isinstance(effective, Mapping) else None
    return default_audit_capability_policy() if not isinstance(raw, Mapping) else dict(raw)


class _OverflowBudget:
    """Thread-safe wave-scoped overflow reroute quota (shared across deep copies)."""

    def __init__(self, max_count: int) -> None:
        self.max = max(0, int(max_count))
        self.used = 0
        self._lock = threading.Lock()

    def try_consume(self) -> bool:
        with self._lock:
            if self.used >= self.max:
                return False
            self.used += 1
            return True

    def __deepcopy__(self, memo):
        return self


def _audit_overflow_budget(args, effective):
    shared = getattr(args, '_overflow_budget', None)
    if isinstance(shared, _OverflowBudget):
        return shared
    return _OverflowBudget(_audit_capability_policy(effective)['max_wave_overflow_reroutes'])


def _audit_exclude_rel_paths(args, root: Path) -> tuple[str, ...]:
    rels: list[str] = []
    root_resolved = Path(root).resolve()

    def _add(raw, *, reject_existing_file: bool = False) -> None:
        if raw is None or not isinstance(raw, (str, Path)):
            return
        raw_str = str(raw).strip()
        if not raw_str or raw_str.endswith(('/', '\\')):
            return
        try:
            candidate = Path(raw_str)
            resolved = (candidate.resolve() if candidate.is_absolute()
                        else (root_resolved / candidate).resolve())
            if resolved.exists():
                if resolved.is_dir():
                    return
                if reject_existing_file:
                    return
            rel = resolved.relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            return
        if rel and rel != '.' and rel not in rels:
            rels.append(rel)

    for attr in ('raw_output', 'wp_audit_receipt', 'receipt'):
        _add(getattr(args, attr, None))
    for attr in ('sibling_output', 'sibling_outputs', '_sibling_outputs'):
        values = getattr(args, attr, None)
        if values is None:
            continue
        items = values if isinstance(values, (list, tuple, set, frozenset)) else (values,)
        for item in items:
            _add(item, reject_existing_file=(attr != 'sibling_outputs'))
    verified = getattr(args, '_wave_verified_sibling_outputs', None)
    if verified is not None:
        items = verified if isinstance(verified, (list, tuple, set, frozenset)) else (verified,)
        for item in items:
            _add(item)
    return tuple(rels)


def _enforce_audit_readonly_preflight(root: Path, args, fields: dict, profile: dict,
                                      valid: Mapping, *, req_ro: bool,
                                      req_sri: bool) -> None:
    if not req_ro:
        return
    try:
        tool_access = validate_readonly_tool_access(profile)
    except DispatchProfileError:
        raise DispatchProfileError('audit_executor_not_readonly_repo') from None
    if tool_access != 'readonly_repo':
        raise DispatchProfileError('audit_executor_not_readonly_repo')
    if req_sri:
        try:
            isolation = resolve_sensitive_read_isolation(profile)
        except DispatchProfileError:
            raise DispatchProfileError('audit_sensitive_read_isolation_unverified') from None
        if isolation != 'enforced':
            raise DispatchProfileError('audit_sensitive_read_isolation_unverified')
    row = (valid.get((fields['pool'], fields['model'], 'verified_readonly_invocation'))
           if isinstance(valid, Mapping) else None)
    expected_fp = compute_executor_fingerprint(profile, mode='ask')
    actual_fp = row.get('executor_fingerprint') if isinstance(row, Mapping) else None
    if (not isinstance(actual_fp, str) or not actual_fp.strip()
            or not expected_fp or actual_fp.strip() != expected_fp):
        raise ValueError('audit_readonly_evidence_config_changed')
    if not isinstance(row, Mapping) or row.get('verified_tool_access') != 'readonly_repo':
        raise ValueError('audit_readonly_repo_evidence_missing')
    if req_sri and row.get('verified_sensitive_read_isolation') != 'enforced':
        raise ValueError('audit_sensitive_read_isolation_unverified')
    excludes = _audit_exclude_rel_paths(args, root)
    before_snap = capture_git_workspace_snapshot(root, exclude_rel_paths=excludes)
    fields['_before_snap'] = before_snap
    fields['_audit_excludes'] = excludes
    if before_snap.get('is_git') is not True or before_snap.get('ok') is not True:
        raise ValueError('readonly_snapshot_unavailable')
    if before_snap.get('head_sha') != fields['code_anchor']:
        raise ValueError('audit_code_anchor_mismatch')
    entries = before_snap.get('entries') or {}
    if any(isinstance(meta, (list, tuple)) and meta and meta[0] != '??'
           for meta in entries.values()):
        raise ValueError('audit_worktree_dirty')


def _audit_seat_requirement(args, effective, fields: Mapping) -> dict:
    purpose = getattr(args, 'audit_purpose', 'general') or 'general'
    if purpose not in VALID_AUDIT_PURPOSES:
        raise ValueError('audit_purpose_invalid')
    cli_mode = getattr(args, 'context_mode', None)
    if cli_mode is not None and cli_mode not in VALID_AUDIT_CONTEXT_MODES:
        raise ValueError('audit_context_mode_invalid')
    preset = getattr(args, 'seat_requirement', None)
    is_wave = bool(
        getattr(args, '_wave_scheduled_seat', False)
        or isinstance(preset, Mapping)
    )
    local_req = resolve_audit_seat_capability(
        fields['role'],
        audit_purpose=purpose,
        cli_context_mode=cli_mode,
        effective=effective,
        cli_require_readonly_repo=bool(getattr(args, 'require_readonly_repo', False)),
        cli_require_sri=bool(getattr(args, 'require_sensitive_read_isolation', False)),
        is_wave_or_batch=is_wave,
    )
    if not isinstance(preset, Mapping):
        return local_req
    merged = dict(preset)
    req_sri = (bool(preset.get('require_sensitive_read_isolation'))
               or bool(local_req.get('require_sensitive_read_isolation')))
    req_ro = (req_sri
              or preset.get('required_tool_access') == 'readonly_repo'
              or local_req.get('required_tool_access') == 'readonly_repo')
    merged['require_sensitive_read_isolation'] = req_sri
    if req_ro:
        merged['required_tool_access'] = 'readonly_repo'
    if (
        req_sri
        or preset.get('effective_context_mode') == 'readonly_repo'
        or local_req.get('effective_source') == 'cli_explicit_ro'
    ):
        merged['effective_context_mode'] = 'readonly_repo'
    return merged


def _audit_check_role_binding(raw_profiles, selection_policy, fields) -> None:
    bindings = selection_policy.get('role_model_bindings') or {}
    if fields['role'] not in bindings:
        return
    try:
        filter_role_bound_options(
            fields['role'], list(raw_profiles), bindings,
            all_candidates=list(raw_profiles))
    except RoleModelBindingAmbiguousError:
        raise ValueError('audit_seat_role_binding_ambiguous') from None
    if not _audit_binding_matches(selection_policy, fields):
        raise ValueError('audit_seat_role_binding_mismatch')


def _audit_check_family_origin(role: str, family: str, author_ctx: Mapping) -> None:
    fam_norm = family.strip().lower()
    if ADVISORY_ROLE_RE.fullmatch(role):
        same_origin = author_ctx.get('same_origin_families') or set()
        if not same_origin:
            raise ValueError('audit_same_origin_family_required')
        if fam_norm not in same_origin:
            raise ValueError('advisory_seat_not_same_origin')
        return
    formal_excl = author_ctx.get('formal_exclude_families') or set()
    if formal_excl and fam_norm in formal_excl:
        raise ValueError('audit_seat_author_family_conflict')


def _audit_check_candidate_capability(profile, valid, fields, seat_req) -> None:
    role_fit = resolve_executor_role_fit(profile, mode='ask')
    row = (valid.get((fields['pool'], fields['model'], 'verified_readonly_invocation'))
           if isinstance(valid, Mapping) else None)
    try:
        decl_ta = validate_readonly_tool_access(profile)
    except DispatchProfileError:
        decl_ta = 'none'
    try:
        decl_sri = resolve_sensitive_read_isolation(profile)
    except DispatchProfileError:
        decl_sri = 'none'
    v_ta = row.get('verified_tool_access') if isinstance(row, Mapping) else None
    v_sri = row.get('verified_sensitive_read_isolation') if isinstance(row, Mapping) else None
    cand = {
        'tool_access': 'readonly_repo' if (decl_ta == 'readonly_repo' and v_ta == 'readonly_repo') else 'none',
        'sensitive_read_isolation': 'enforced' if (decl_sri == 'enforced' and v_sri == 'enforced') else 'none',
        'execution_style': resolve_executor_execution_style(profile, mode='ask'),
        'recommended_roles': role_fit['recommended_roles'],
        'excluded_roles': role_fit['excluded_roles'],
    }
    ok, reason = is_audit_candidate_eligible(
        cand, required_tool_access='any', require_sensitive_read_isolation=False,
        audit_purpose=seat_req.get('audit_purpose'))
    if not ok and reason == 'audit_role_excluded':
        raise ValueError('audit_role_excluded')


def _audit_maybe_lazy_reprobe(root, args, config_view, fields, seat_req, now_ts,
                              valid, profile):
    effective = config_view['effective']
    audit_policy = _audit_capability_policy(effective)
    allow_reprobe = (
        bool(getattr(args, 'refresh_stale', False))
        or audit_policy.get('audit_lazy_reprobe_on_config_changed') is True
    )
    if not allow_reprobe:
        return valid
    row = (valid.get((fields['pool'], fields['model'], 'verified_readonly_invocation'))
           if isinstance(valid, Mapping) else None)
    expected_fp = compute_executor_fingerprint(profile, mode='ask')
    actual_fp = row.get('executor_fingerprint') if isinstance(row, Mapping) else None
    if not (isinstance(actual_fp, str) and actual_fp.strip()
            and expected_fp and actual_fp.strip() != expected_fp):
        return valid
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
    evidence_policy = resolve_evidence_policy(effective)
    target_pid = encode_model_key(fields['pool'], fields['model'])
    exclude_profiles = frozenset(
        encode_model_key(p['backend_pool_id'], p['model_id'])
        for p in build_selection_catalog(scan.get('models'))
        if p.get('backend_pool_id') == fields['pool']
        and encode_model_key(p['backend_pool_id'], p['model_id']) != target_pid
    )
    select_seats(
        root, models=scan.get('models'), selection_policy=config_view['selection_policy'],
        executors=executors, exec_roles=(),
        audit_roles=(fields['role'],) if not ADVISORY_ROLE_RE.fullmatch(fields['role']) else (),
        author_families=(), now_ts=now_ts, refresh_stale=True,
        ttl_seconds=getattr(args, 'evidence_ttl_seconds', None),
        evidence_policy=evidence_policy,
        model_credit_multipliers=effective.get('model_credit_multipliers'),
        restrict_pools=frozenset({fields['pool']}),
        exclude_profiles=exclude_profiles,
        audit_role_requirements={fields['role']: seat_req},
        required_tool_access=seat_req['required_tool_access'],
        advisory_required_tool_access=seat_req['required_tool_access'],
        require_sensitive_read_isolation=seat_req['require_sensitive_read_isolation'],
        audit_purpose=seat_req.get('audit_purpose'),
        pool_coverage_probe=False, ondemand_probe=True,
        explicit_now_ts=getattr(args, 'now_ts', None) is not None,
        **_advisory_policy_kwargs(effective))
    return read_valid_evidence(root, now_ts=now_ts)


def _audit_seat_and_profile(root, args, config_view, fields, now_ts):
    effective = config_view['effective']
    selection_policy = config_view.get('selection_policy') or {}
    seat_req = fields.get('_seat_req') or _audit_seat_requirement(args, effective, fields)
    author_ctx = fields.get('_author_ctx') or _audit_author_context(args)
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    raw_profiles = build_selection_catalog(scan.get('models'))
    selection = apply_user_selection_policy(
        raw_profiles, selection_policy, audit_roles=(fields['role'],))
    if fields['pool'] in set(selection.get('disabled_pools') or ()):
        raise ValueError('audit_seat_pool_disabled')
    if not evaluate_pool_role_allowed(fields['pool'], fields['role'], selection_policy):
        raise ValueError('audit_seat_pool_role_disallowed')
    if _audit_seat_deselected(selection, fields):
        raise ValueError('audit_seat_deselected')
    _audit_check_role_binding(raw_profiles, selection_policy, fields)
    catalog_profile = next(
        (profile for profile in raw_profiles
         if profile.get('backend_pool_id') == fields['pool']
         and profile.get('model_id') == fields['model']), None)
    if catalog_profile is None:
        raise ValueError('audit_seat_model_not_found')
    overrides = selection_policy.get('model_tier_overrides') or {}
    probed_version = resolve_item_taxonomy_version(
        catalog_profile, default=1)
    tier = derive_tier(
        fields['model'], model_tier_overrides=overrides,
        probed_tier=catalog_profile.get('capability_tier'),
        pool=fields['pool'], allow_prior=False,
        probed_taxonomy_version=probed_version)
    allow_degraded = (
        fields.get('_allow_degraded_review') is True
        or _degraded_review_tier_allowed(
            effective, fields['role'], tier,
            shortage_decision=getattr(args, '_shortage_decision', None),
            profile_id=encode_model_key(fields['pool'], fields['model']),
            policy_digest=config_view.get('effective_policy_digest'))
    )
    if tier != 'tier_s1' and not allow_degraded:
        raise ValueError('audit_seat_tier_not_s1')
    fields['tier'] = tier
    family = catalog_profile.get('origin_family')
    if (not isinstance(family, str) or not family.strip()
            or family.strip() in UNKNOWN_FAMILY_SENTINELS):
        raise ValueError('audit_seat_family_unknown')
    _audit_check_family_origin(fields['role'], family, author_ctx)
    valid = read_valid_evidence(root, now_ts=now_ts)
    if (fields['pool'], fields['model'], 'verified_readonly_invocation') not in valid:
        raise ValueError('audit_readonly_evidence_missing')
    executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
    profile = match_executor_profile(
        executors, fields['pool'], fields['model'], mode='ask')
    if (profile is None or profile.get('declared_readonly') is not True
            or not isinstance(profile.get('modes'), (list, tuple))
            or 'ask' not in profile['modes']):
        raise DispatchProfileError('audit_executor_not_readonly')
    validate_executor_model_identity(profile, fields['model'])
    _audit_check_candidate_capability(profile, valid, fields, seat_req)
    valid = _audit_maybe_lazy_reprobe(
        root, args, config_view, fields, seat_req, now_ts, valid, profile)
    req_ro = seat_req['required_tool_access'] == 'readonly_repo'
    req_sri = seat_req['require_sensitive_read_isolation'] is True
    fields['_req_ro'] = req_ro
    fields['_req_sri'] = req_sri
    _enforce_audit_readonly_preflight(
        root, args, fields, profile, valid, req_ro=req_ro, req_sri=req_sri)
    cd_enabled, _ = change_driven_reprobe_enabled(
        resolve_evidence_policy(effective))
    if cd_enabled and not req_ro:
        expected_fp = compute_executor_fingerprint(profile, mode='ask')
        row = (valid.get((fields['pool'], fields['model'],
                          'verified_readonly_invocation'))
               if isinstance(valid, Mapping) else None)
        actual_fp = (row.get('executor_fingerprint')
                     if isinstance(row, Mapping) else None)
        if (isinstance(actual_fp, str) and actual_fp.strip()
                and expected_fp and actual_fp.strip() != expected_fp):
            raise ValueError('audit_readonly_evidence_config_changed')
    return family.strip(), profile


def _write_wp_audit_receipt(args, root, fields, family, digest, prompt_sha,
                            raw_path, raw_sha, executed_seat, verdict, *,
                            dispatch_id=None, attempt_index=1,
                            logical_audit_id=None, wave_id=None,
                            failover_attempts=None) -> None:
    receipt_path = getattr(args, 'receipt', None)
    is_advisory = bool(ADVISORY_ROLE_RE.match(fields['role']))
    seat_tier = fields.get('tier', 'tier_s1')
    seat_obj = {'role': fields['role'], 'pool': fields['pool'],
                'model_id': fields['model'], 'family': family, 'tier': seat_tier}
    pool, model_id = fields.get('pool'), fields.get('model')
    if (isinstance(pool, str) and pool.strip()
            and isinstance(model_id, str) and model_id.strip()):
        seat_obj['profile_id'] = encode_model_key(pool.strip(), model_id.strip())
    if is_advisory:
        seat_obj.update(voting_weight=0, advisory_only=True)
    wp_receipt = {
        'schema': 'wp-audit-receipt/1',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'slice_id': fields['slice_id'],
        'wp_id': fields['wp_id'],
        'code_anchor_commit': fields['code_anchor'],
        'effective_policy_digest': digest,
        'seat': seat_obj,
        'verdict': verdict,
        'open_blockers': 0,
        'raw_receipt_path': _relative_path(raw_path, root),
        'raw_receipt_sha256': raw_sha,
        'audit_dispatch_receipt_path': (
            _relative_path(receipt_path, root) if receipt_path is not None else None),
    }
    if is_advisory:
        wp_receipt['tier'] = seat_tier
        wp_receipt['voting_weight'] = 0
        wp_receipt['advisory_only'] = True
    if dispatch_id is not None:
        wp_receipt['dispatch_id'] = dispatch_id
    wp_receipt['attempt_index'] = attempt_index
    if logical_audit_id:
        wp_receipt['logical_audit_id'] = logical_audit_id
    if wave_id:
        wp_receipt['wave_id'] = wave_id
    if failover_attempts:
        wp_receipt['failover_attempts'] = list(failover_attempts)
    wp_path = Path(args.wp_audit_receipt)
    _publish_with_archive_lock(
        root, (wp_path,),
        lambda: _atomic_write_file_bytes(wp_path, dump_json_bytes(wp_receipt)))


def _audit_credit_resolution(effective, fields, prior=None) -> tuple[float | None, str | None]:
    multipliers = effective.get('model_credit_multipliers') if isinstance(effective, Mapping) else None
    return resolve_config_credit(
        multipliers, fields['model'], 'tier_s1', pool=fields['pool'], prior=prior)


def _audit_credit_multiplier(effective, fields, prior=None) -> float | None:
    return _audit_credit_resolution(effective, fields, prior)[0]


def _audit_timed_out(outcome_map) -> bool:
    if not isinstance(outcome_map, Mapping):
        return False
    return bool(
        outcome_map.get('killed_tree') or outcome_map.get('stall_reason')
        or 'timeout' in str(outcome_map.get('error_code') or '').lower()
    )


def _audit_emit_telemetry(args, root, fields, family, digest, now_ts, *, ok,
                          semantic_state, error_code, timed_out, duration_ms,
                          audit_verdict, token_usage, cost_estimate,
                          credit_multiplier, credit_source=None,
                          dispatch_id=None, config_view=None,
                          plan_id=None, plan_anchor_digest=None,
                          attempt_index=1, logical_audit_id=None, wave_id=None,
                          started_at_ms=None, finished_at_ms=None,
                          pricing_bundle=None) -> None:
    if getattr(args, 'no_record_usage', False):
        return
    project_id = resolve_telemetry_project_id(root, config_view=config_view)
    titles = _resolve_dispatch_semantic_titles(
        root, args, wp_id=fields.get('wp_id'), slice_id=fields.get('slice_id'),
        plan_id=plan_id, plan_anchor_digest=plan_anchor_digest)
    record_dispatch_telemetry(
        root, pool=fields['pool'], model=fields['model'], role=fields['role'],
        ok=ok, semantic_state=semantic_state, error_code=error_code,
        timed_out=timed_out, duration_ms=duration_ms,
        credit_multiplier=credit_multiplier, now_ts=now_ts,
        slice_id=fields['slice_id'], policy_digest=digest,
        audit_verdict=audit_verdict,
        cost_source=credit_source or (cost_estimate or {}).get('cost_source'),
        origin_family=family, token_usage=token_usage,
        cost_estimate=cost_estimate, project_id=project_id,
        source_kind='cli_dispatch', dispatch_id=dispatch_id,
        attempt_index=attempt_index, logical_audit_id=logical_audit_id,
        wave_id=wave_id, started_at_ms=started_at_ms,
        finished_at_ms=finished_at_ms,
        wp_id=fields.get('wp_id'), task_terminal=True, cancelled=False,
        plan_id=plan_id, plan_anchor_digest=plan_anchor_digest,
        task_title=titles.get("task_title"), wp_title=titles.get("wp_title"),
        slice_title=titles.get("slice_title"))
    finish_ts = now_ts
    if finished_at_ms is not None and getattr(args, 'now_ts', None) is None:
        finish_ts = int(finished_at_ms // 1000)
    _maybe_record_quota(
        root, args, pricing_bundle,
        {'pool': fields['pool'], 'model': fields['model'],
         'credit_multiplier': credit_multiplier},
        None, fields['role'], dispatch_id, attempt_index, finish_ts,
        token_usage, cost_estimate)


def _audit_reply_text(outcome) -> str:
    outcome_map = outcome if isinstance(outcome, Mapping) else {}
    reply = outcome_map.get('reply_text', '')
    return reply if isinstance(reply, str) else ''


def _audit_dispatch_id(prompt_sha, fields, start_ts, finish_ts,
                       invoked_ns, output_sha) -> str:
    material = (f"{prompt_sha}|{fields['role']}|{fields['pool']}|{fields['model']}"
                f"|{start_ts}|{finish_ts}|{invoked_ns}|{output_sha}")
    return 'audit-' + hashlib.sha256(material.encode()).hexdigest()[:16]


def _audit_pricing_bundle(root, config_view, *, prior=None) -> dict:
    bundle = load_cost_quota_policy_file(root, global_dir=_policy_global_dir(config_view))
    bundle['public_prior'] = (
        prior if prior is not None else _load_public_prior(root, config_view))
    _freeze_pricing_context(root, bundle, config_view)
    return bundle


def _emit_audit_raw_output_write_failed(
    args, root, fields, telemetry, credit_source, *,
    timed_out=False, duration_ms=0,
) -> None:
    _audit_emit_telemetry(
        args, root, fields, ok=False, semantic_state='io_error',
        error_code='audit_raw_output_write_failed', timed_out=timed_out,
        duration_ms=duration_ms, audit_verdict=None,
        credit_source=credit_source, **telemetry)


def _audit_telemetry_setup(root, args, config_view, effective, fields,
                           family, digest, start_ts, *,
                           pricing_bundle: Mapping | None = None):
    prior = _load_public_prior(root, config_view)
    credit = _audit_credit_multiplier(effective, fields, prior)
    resolved_credit, credit_source = _audit_credit_resolution(effective, fields, prior)
    if resolved_credit != credit:
        credit_source = None
    bundle = (pricing_bundle if pricing_bundle is not None
              else _audit_pricing_bundle(root, config_view, prior=prior))
    plan_id, plan_digest = _resolve_approved_plan_binding(root, args)
    telemetry = dict(family=family, digest=digest, now_ts=start_ts,
                     token_usage=None, cost_estimate=None, credit_multiplier=credit,
                     config_view=config_view, plan_id=plan_id,
                     plan_anchor_digest=plan_digest,
                     pricing_bundle=bundle)
    return telemetry, credit_source, bundle


def _bridge_string_set(value) -> set[str]:
    if isinstance(value, str):
        return {value.strip()} if value.strip() else set()
    if isinstance(value, (list, tuple, set, frozenset)):
        return {item.strip() for item in value
                if isinstance(item, str) and item.strip()}
    return set()


def _read_bridge_nonempty_bytes(path, code: str) -> bytes:
    target = Path(path)
    try:
        if not target.is_file():
            raise ValueError(code)
        data = target.read_bytes()
    except OSError as exc:
        raise ValueError(code) from exc
    if not data:
        raise ValueError(code)
    return data


def _bridge_seat_object(fields, family, tier) -> dict:
    return {
        'role': fields['role'], 'pool': fields['pool'],
        'model_id': fields['model'], 'family': family, 'tier': tier,
        'profile_id': encode_model_key(fields['pool'], fields['model']),
        'voting_weight': 0, 'advisory_only': True,
    }


def _audit_bridge_seat(root, config_view, fields):
    effective = config_view['effective']
    policy = config_view.get('selection_policy') or effective
    pool, model, role = fields['pool'], fields['model'], fields['role']
    if not pool_gate_allows(
            pool, pool_gates=policy.get('pool_gates'),
            default_pool_enabled=policy.get('default_pool_enabled', True),
            enforce_pool_gates=policy.get('enforce_pool_gates', True)):
        raise ValueError('audit_seat_pool_disabled')
    if not evaluate_pool_role_allowed(pool, role, policy):
        raise ValueError('audit_seat_pool_role_disallowed')
    excluded = _bridge_string_set(policy.get('exclude_models'))
    pool_excluded = _bridge_string_set(
        (policy.get('pool_exclude_models') or {}).get(pool))
    if model in excluded or model in pool_excluded:
        raise ValueError('audit_seat_excluded_model')
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    profiles = build_selection_catalog(scan.get('models'))
    profile = next((row for row in profiles
                    if row.get('backend_pool_id') == pool
                    and row.get('model_id') == model), None)
    if profile is None:
        raise ValueError('audit_seat_model_not_found')
    tier = derive_tier(
        model, model_tier_overrides=policy.get('model_tier_overrides') or {},
        probed_tier=profile.get('capability_tier'), pool=pool, allow_prior=False)
    if tier != 'tier_s1':
        raise ValueError('audit_seat_tier_not_s1')
    family = profile.get('origin_family')
    if (not isinstance(family, str) or not family.strip()
            or family.strip() in UNKNOWN_FAMILY_SENTINELS):
        raise ValueError('audit_seat_family_unknown')
    return family.strip(), tier


def _save_bridge_raw_output(raw_output: Path, raw_input: Path,
                            raw_bytes: bytes, root=None) -> Path:
    if raw_output.resolve() == raw_input.resolve():
        try:
            current = raw_output.read_bytes()
        except OSError as exc:
            raise ValueError('advisory_bridge_raw_unreadable') from exc
        if current != raw_bytes:
            raise ValueError('advisory_bridge_raw_output_mismatch')
        return raw_output
    raw_output.parent.mkdir(parents=True, exist_ok=True)
    _publish_with_archive_lock(root, (raw_output,),
                               lambda: _write_bridge_raw_bytes(raw_output, raw_bytes))
    return raw_output


def _write_bridge_raw_bytes(raw_output: Path, raw_bytes: bytes) -> None:
    tmp_path = raw_output.with_name(
        f'.{raw_output.name}.{uuid.uuid4().hex}.tmp')
    try:
        tmp_path.write_bytes(raw_bytes)
        os.replace(tmp_path, raw_output)
    except OSError:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _bridge_dispatch_receipt(fields, family, digest, prompt_info, materials,
                             raw_path, raw_bytes, raw_sha, proof_path,
                             proof_sha, host_ref, verdict) -> dict:
    seat_obj = _bridge_seat_object(fields, family, fields.get('tier', 'tier_s1'))
    receipt = {
        'schema': _RECEIPT_SCHEMA, 'dispatch_kind': 'audit', 'mode': 'ask',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': 'host_attested_advisory',
        'execution_channel': 'host_native_subagent',
        'attestation_mode': 'host_observational',
        'declared_readonly': True,
        'host_attestation_ref': host_ref,
        'host_attestation_proof_path': str(Path(proof_path).resolve()),
        'host_attestation_proof_sha256': proof_sha,
        'effective_policy_digest': digest,
        'wp_id': fields['wp_id'], 'slice_id': fields['slice_id'],
        'prompt': dict(prompt_info),
        'execution': {'exit_code': 0, 'semantic_state': 'ok',
                      'executed_seat': seat_obj},
        'seats': {'execution': [], 'audit': [], 'advisory': [seat_obj]},
        'output': {'file': str(Path(raw_path).resolve()),
                   'bytes': len(raw_bytes), 'sha256': raw_sha},
        'verdict': verdict, 'token_usage': None, 'cost_estimate': None,
    }
    if isinstance(materials, list) and materials:
        receipt['materials'] = list(materials)
    return receipt


def _write_bridge_wp_receipt(args, root, fields, family, digest, raw_path,
                             raw_sha, proof_path, proof_sha, host_ref,
                             verdict) -> None:
    receipt_path = getattr(args, 'receipt', None)
    seat_obj = _bridge_seat_object(fields, family, fields.get('tier', 'tier_s1'))
    wp_receipt = {
        'schema': 'wp-audit-receipt/1',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': 'host_attested_advisory',
        'slice_id': fields['slice_id'], 'wp_id': fields['wp_id'],
        'code_anchor_commit': fields['code_anchor'],
        'effective_policy_digest': digest,
        'seat': seat_obj, 'verdict': verdict, 'open_blockers': 0,
        'raw_receipt_path': _relative_path(raw_path, root),
        'raw_receipt_sha256': raw_sha,
        'audit_dispatch_receipt_path': (
            _relative_path(receipt_path, root)
            if receipt_path is not None else None),
        'tier': 'tier_s1', 'voting_weight': 0, 'advisory_only': True,
        'execution_channel': 'host_native_subagent',
        'attestation_mode': 'host_observational',
        'declared_readonly': True,
        'host_attestation_ref': host_ref,
        'host_attestation_proof_path': str(Path(proof_path).resolve()),
        'host_attestation_proof_sha256': proof_sha,
    }
    wp_path = Path(args.wp_audit_receipt)
    _publish_with_archive_lock(
        root, (wp_path,),
        lambda: _atomic_write_file_bytes(wp_path, dump_json_bytes(wp_receipt)))


def _emit_bridge_telemetry(args, root, fields, family, digest, config_view,
                           now_ts, verdict, prompt_sha, raw_sha) -> None:
    effective = config_view.get('effective') or {}
    prior = _load_public_prior(root, config_view)
    credit = _audit_credit_multiplier(effective, fields, prior)
    dispatch_id = _audit_dispatch_id(
        prompt_sha, fields, now_ts, now_ts, time.time_ns(), raw_sha)
    telemetry = dict(family=family, digest=digest, now_ts=now_ts,
                     token_usage=None, cost_estimate=None,
                     credit_multiplier=credit, config_view=config_view,
                     plan_id=None, plan_anchor_digest=None)
    _audit_emit_telemetry(
        args, root, fields, ok=True, semantic_state='ok', error_code=None,
        timed_out=False, duration_ms=0, audit_verdict=verdict,
        credit_source=None, dispatch_id=dispatch_id, **telemetry)


def _dispatch_host_native_advisory_bridge(args) -> tuple[dict, int]:
    role = getattr(args, 'audit_exec_seat', None)
    if not isinstance(role, str) or not ADVISORY_ROLE_RE.fullmatch(role.strip()):
        raise ValueError('advisory_bridge_forbidden_for_formal_seat')
    fields = _audit_request_fields(args)
    root = _dispatch_root(args)
    config_view = _audit_config_view(root, args)
    effective = config_view['effective']
    digest = compute_effective_governance_policy_digest(effective)
    now_ts = (int(time.time()) if getattr(args, 'now_ts', None) is None
              else int(args.now_ts))
    family, tier = _audit_bridge_seat(root, config_view, fields)
    fields['tier'] = tier
    host_ref = _audit_required_text(
        getattr(args, 'host_attestation_ref', None),
        'host_attestation_ref_required')
    raw_input = Path(args.advisory_bridge_raw)
    raw_bytes = _read_bridge_nonempty_bytes(
        raw_input, 'advisory_bridge_raw_unreadable')
    try:
        raw_text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError('advisory_bridge_raw_not_utf8') from exc
    verdict = _parse_audit_verdict(raw_text, 'ADVISORY_PASS')
    if getattr(args, 'host_attestation_proof', None) is None:
        raise ValueError('host_attestation_proof_required')
    proof_path = Path(args.host_attestation_proof)
    proof_bytes = _read_bridge_nonempty_bytes(
        proof_path, 'host_attestation_proof_unreadable')
    proof_sha = hashlib.sha256(proof_bytes).hexdigest()
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    raw_output = Path(args.raw_output)
    _save_bridge_raw_output(raw_output, raw_input, raw_bytes, root=root)
    task_prompt = load_task_prompt(args.task_file)
    prompt, materials = compose_prompt(
        task_prompt, getattr(args, 'inline_file', []) or [])
    prompt_info = prompt_record(prompt, args.task_file)
    receipt = _bridge_dispatch_receipt(
        fields, family, digest, prompt_info, materials, raw_output,
        raw_bytes, raw_sha, proof_path, proof_sha, host_ref, verdict)
    _write_bridge_wp_receipt(
        args, root, fields, family, digest, raw_output, raw_sha,
        proof_path, proof_sha, host_ref, verdict)
    _emit_bridge_telemetry(
        args, root, fields, family, digest, config_view, now_ts,
        verdict, prompt_info['sha256'], raw_sha)
    return receipt, 0


def _atomic_write_file_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, target)
    except OSError:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _advisory_role_index(role: str) -> int:
    match = re.search(r'(\d+)$', role or '')
    return max(1, int(match.group(1))) if match else 1


def _capture_seat_competitors(fields, selection):
    allocation = selection.get('allocation') or selection
    fields['_eligible_competing_pools_by_seat'] = allocation.get(
        'eligible_competing_pools_by_seat')


def _audit_deficit_kwargs(args, root, effective) -> dict:
    """Persisted audit deficits + P1 policy kwargs when ``select_seats`` accepts them."""
    if getattr(args, 'prior_pool_usage', None) is not None:
        return {}
    kwargs = {'prior_audit_deficits': _load_pool_deficits(root, 'audit'),
              **_p1_policy_kwargs(effective)}
    for key in ('prior_audit_deficits', *_P1_POLICY_KEYS):
        if key in kwargs and not _accepts_keyword(select_seats, key):
            kwargs.pop(key)
    return kwargs


def _select_audit_seat_auto(root, args, config_view, fields, seat_req,
                            author_ctx, now_ts, *,
                            exclude_profiles=frozenset()) -> tuple[str, str, bool]:
    """Select an audit or advisory seat via dispatch_seats for auto/locked-pool tiers."""
    effective = config_view['effective']
    selection_policy = config_view.get('selection_policy') or {}
    role = fields['role']
    is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
    locked_pool = fields.get('pool')
    if locked_pool:
        if not pool_gate_allows(
                locked_pool, pool_gates=selection_policy.get('pool_gates'),
                default_pool_enabled=selection_policy.get('default_pool_enabled', True),
                enforce_pool_gates=selection_policy.get('enforce_pool_gates', True)):
            raise ValueError('audit_seat_pool_disabled')
        if not evaluate_pool_role_allowed(locked_pool, role, selection_policy):
            raise ValueError('audit_seat_pool_role_disallowed')
    if is_adv:
        if not author_ctx['same_origin_families']:
            raise ValueError('audit_same_origin_family_required')
        authors = tuple(sorted(author_ctx['effective_tainted']))
    else:
        if not author_ctx['effective_tainted']:
            raise ValueError('audit_author_family_required')
        authors = tuple(sorted(author_ctx['formal_exclude_families']))
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
    evidence_policy, _ = with_dispatch_evidence_defaults(
        resolve_evidence_policy(effective),
        cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    prior_pool, prior_audit, _ = _prior_pool_usage(args, root)
    quota = _resolve_quota(args, root)[0]
    adv_kw = dict(_advisory_policy_kwargs(effective))
    if is_adv:
        adv_kw['advisory_seats_enabled'] = True
        adv_kw['advisory_seat_count'] = max(
            int(adv_kw.get('advisory_seat_count') or 1), _advisory_role_index(role))
    sel = select_seats(
        root, models=scan.get('models'), selection_policy=selection_policy,
        executors=executors, exec_roles=(),
        audit_roles=() if is_adv else (role,),
        author_families=authors,
        formal_audit_families=frozenset(author_ctx['formal_seat_families']),
        now_ts=now_ts, refresh_stale=bool(getattr(args, 'refresh_stale', False)),
        ttl_seconds=getattr(args, 'evidence_ttl_seconds', None),
        evidence_policy=evidence_policy, quota_evidence=quota,
        prior_pool_usage=prior_pool, prior_audit_usage=prior_audit,
        enforce_exec_le_audit_default=_enforce_default(evidence_policy),
        pool_concurrency_limits=effective.get('pool_concurrency_limits') or None,
        model_credit_multipliers=effective.get('model_credit_multipliers'),
        max_credit_multiplier=getattr(args, 'max_credit_multiplier', None),
        active_cooldowns=_load_active_cooldowns(root, now_ts),
        pool_coverage_probe=True,
        eager_background_probe=_should_eager_background_probe(args, effective),
        probe_budget=_resolve_probe_budget(args, effective),
        public_prior=_load_public_prior(root, config_view),
        explicit_now_ts=getattr(args, 'now_ts', None) is not None,
        restrict_pools=frozenset({locked_pool}) if locked_pool else None,
        exclude_profiles=frozenset(exclude_profiles),
        audit_role_requirements={role: seat_req},
        required_tool_access=seat_req['required_tool_access'],
        advisory_required_tool_access=seat_req['required_tool_access'],
        require_sensitive_read_isolation=seat_req['require_sensitive_read_isolation'],
        audit_purpose=seat_req.get('audit_purpose'),
        **adv_kw, **_audit_deficit_kwargs(args, root, effective))
    _capture_seat_competitors(fields, sel)
    if is_adv:
        adv_seats = sel.get('advisory_seats') or ()
        chosen = next((s for s in adv_seats if s.get('role') == role),
                      adv_seats[0] if adv_seats else None)
        if not isinstance(chosen, Mapping):
            if locked_pool:
                adv_hold = sel.get('advisory_hold') or sel.get('hold')
                if isinstance(adv_hold, Mapping) and adv_hold.get('code') == 'advisory_seat_not_same_origin':
                    raise ValueError('advisory_seat_not_same_origin')
                same_fams = {
                    f.strip().lower() for f in author_ctx['same_origin_families']
                    if isinstance(f, str) and f.strip()
                }
                has_pool_s1 = any(
                    p.get('backend_pool_id') == locked_pool
                    and p.get('capability_tier') == 'tier_s1'
                    and str(p.get('origin_family') or '').strip().lower() not in same_fams
                    for p in build_selection_catalog(scan.get('models'))
                )
                if has_pool_s1:
                    raise ValueError('advisory_seat_not_same_origin')
            raise ValueError('advisory_seat_unavailable')
        return str(chosen['pool']), str(chosen.get('model') or chosen['model_id']), False
    audit_seats = sel.get('audit_seats') or ()
    chosen = next((s for s in audit_seats if s.get('role') == role), None)
    if not sel.get('ok') or not isinstance(chosen, Mapping):
        hold = sel.get('hold')
        if isinstance(hold, Mapping):
            raise ValueError(str(hold.get('code') or 'audit_seat_unavailable'))
        raise ValueError(str(hold or 'audit_seat_unavailable'))
    qsr = sel.get('quorum_shortage_resolution')
    degraded = bool(isinstance(qsr, Mapping) and qsr.get('triggered') is True)
    return str(chosen['pool']), str(chosen.get('model') or chosen['model_id']), degraded


def _prepare_audit_prompt(root, args, fields, seat_req, profile, effective,
                          task_prompt, merged_materials):
    """Build prompt text/materials and verify executor budget; returns (prompt, mats, summary, err, overflow, unsup)."""
    audit_policy = _audit_capability_policy(effective)
    allow_offload = bool(audit_policy.get('allow_attachment_offload', True))
    if seat_req.get('effective_context_mode') == 'packaged_repo':
        base_commit = getattr(args, 'base_commit', None)
        if base_commit is not None:
            if not isinstance(base_commit, str) or re.fullmatch(r'[0-9a-f]{40}', base_commit.strip()) is None:
                raise ValueError('invalid_base_commit')
            base_commit = base_commit.strip()
        ws = _parse_cli_write_set(args)
        if ws is None:
            ws = dgg._extract_write_set(task_prompt) or None
        pkg = build_packaged_repo_context(
            root, code_anchor=fields['code_anchor'], base_commit=base_commit,
            write_set=ws,
            max_bytes=int(audit_policy['packaged_context_max_bytes']),
            max_files=int(audit_policy['packaged_context_max_files']))
        if not pkg.get('ok'):
            return ('', [], None, str(pkg.get('reason') or 'packaged_context_failed'),
                    bool(pkg.get('overflow')), bool(pkg.get('unsupported_object')))
        prompt, materials = compose_prompt_with_blocks(
            task_prompt, merged_materials, pkg['blocks'])
        budget = evaluate_executor_prompt_budget(
            profile, prompt, int(audit_policy['packaged_context_max_bytes']),
            allow_attachment_offload=allow_offload)
        if not budget['fits']:
            return ('', [], None, str(budget['reason'] or 'packaged_context_exceeds_executor_limit'),
                    True, False)
        summary = {**dict(pkg['summary']), 'delivery_channel': budget['delivery_channel']}
        return prompt, materials, summary, None, False, False
    prompt, materials = compose_prompt(task_prompt, merged_materials)
    budget = evaluate_executor_prompt_budget(
        profile, prompt, None, allow_attachment_offload=allow_offload)
    if not budget['fits']:
        return ('', [], None, str(budget['reason'] or 'packaged_context_exceeds_executor_limit'),
                True, False)
    return prompt, materials, None, None, False, False


_TRANSIENT_FAILOVER_ERROR_CODES = frozenset({
    'timeout', 'timed_out', 'wall_timeout', 'idle_timeout',
    'executor_timeout', 'executor_idle_timeout',
    'rate_limited', 'quota_exceeded', 'capacity_exhausted',
    'transient_network_error', 'executor_transient_error', 'upstream_5xx',
    'process_crashed', 'nonzero_exit', 'executor_failed',
})


def _audit_can_failover(receipt, code, outcome_map, tier_mode, audit_policy) -> bool:
    if tier_mode == 'explicit' or not audit_policy.get('audit_auto_failover_enabled', True):
        return False
    if code == 0:
        return False
    status = receipt.get('status') if isinstance(receipt, Mapping) else None
    if status in ('observed_model_mismatch', 'readonly_violation',
                  'readonly_snapshot_unavailable', 'acp_telemetry_incomplete'):
        return False
    if not isinstance(outcome_map, Mapping):
        return False
    if (outcome_map.get('cancelled') is True
            or outcome_map.get('error_code') == 'cancelled_by_user'):
        return False
    if outcome_map.get('qualified_stop_proven') is not True:
        return False
    err_code = str(outcome_map.get('error_code') or '').strip().lower()
    return err_code in _TRANSIENT_FAILOVER_ERROR_CODES


def _audit_failover_record(attempt_idx: int, dispatch_id: str | None, fields,
                           family: str, profile, receipt, error_code: str | None) -> dict:
    diag = _audit_profile_diagnostics(profile)
    rec = receipt if isinstance(receipt, Mapping) else {}
    out = rec.get('output') if isinstance(rec, Mapping) else None
    out_sha = out.get('sha256') if isinstance(out, Mapping) else None
    execution = rec.get('execution') if isinstance(rec, Mapping) else None
    duration_ms = (execution.get('duration_ms')
                   if isinstance(execution, Mapping) else None)
    status = (receipt.get('status') if isinstance(receipt, Mapping) else None) or 'failed'
    if status == 'dispatched':
        status = 'failed'
    return {
        'attempt': attempt_idx, 'attempt_index': attempt_idx,
        'dispatch_id': dispatch_id,
        'pool': fields['pool'], 'model': fields['model'],
        'model_id': fields['model'], 'family': family,
        'tool_access': diag.get('tool_access'), 'error_code': error_code,
        'duration_ms': duration_ms,
        'output_sha256': out_sha, 'status': status,
    }


def _audit_staged_args(args, staging_dir: Path | None, attempt_idx: int):
    if staging_dir is None:
        return args, None, None
    staged = copy.copy(args)
    staged_raw = staging_dir / f'attempt-{attempt_idx}.raw.txt'
    staged_wp = staging_dir / f'attempt-{attempt_idx}.wp.json'
    staged.raw_output = staged_raw
    staged.wp_audit_receipt = staged_wp
    return staged, staged_raw, staged_wp


def _publish_staged_audit_files(args, root: Path, staged_raw: Path | None,
                                staged_wp: Path | None, receipt: dict) -> None:
    _publish_with_archive_lock(
        root,
        (getattr(args, 'raw_output', None), getattr(args, 'wp_audit_receipt', None),
         getattr(args, 'receipt', None)),
        lambda: _publish_staged_audit_files_locked(args, root, staged_raw, staged_wp, receipt))


def _publish_staged_audit_files_locked(args, root: Path, staged_raw: Path | None,
                                       staged_wp: Path | None, receipt: dict) -> None:
    if staged_raw is None:
        return
    raw_data: bytes | None = None
    final_raw = Path(args.raw_output)
    if staged_raw.is_file():
        raw_data = staged_raw.read_bytes()
        _atomic_write_file_bytes(final_raw, raw_data)
        if isinstance(receipt.get('output'), dict):
            receipt['output']['file'] = _repo_rel_if_confined(final_raw, root)
    if staged_wp is not None and staged_wp.is_file():
        wp_data = json.loads(staged_wp.read_text(encoding='utf-8'))
        if isinstance(wp_data, dict):
            wp_data['raw_receipt_path'] = _relative_path(final_raw, root)
            if raw_data is not None:
                wp_data['raw_receipt_sha256'] = hashlib.sha256(raw_data).hexdigest()
            receipt_path = getattr(args, 'receipt', None)
            wp_data['audit_dispatch_receipt_path'] = (
                _relative_path(receipt_path, root) if receipt_path is not None else None)
            _atomic_write_file_bytes(Path(args.wp_audit_receipt), dump_json_bytes(wp_data))
        else:
            _atomic_write_file_bytes(Path(args.wp_audit_receipt), staged_wp.read_bytes())


def _audit_stable_attempt_id(attempt_args) -> str:
    """Return a stable attempt id, caching first generation for replay dedup."""
    cached = getattr(attempt_args, '_audit_attempt_id', None)
    if isinstance(cached, str) and cached.strip():
        return cached.strip()
    caller = getattr(attempt_args, 'attempt_id', None)
    attempt_id = (caller.strip() if isinstance(caller, str) and caller.strip()
                  else str(uuid.uuid4()))
    try:
        setattr(attempt_args, '_audit_attempt_id', attempt_id)
    except (AttributeError, TypeError):
        pass
    return attempt_id


def _audit_finish_ms(started_at_ms):
    if started_at_ms is None:
        return None
    return max(started_at_ms, int(time.time() * 1000))


def _stamp_audit_receipt_identity(receipt, telemetry):
    if not isinstance(receipt, dict):
        return receipt
    for key in ('dispatch_id', 'attempt_index'):
        value = telemetry.get(key)
        if value is not None:
            receipt[key] = value
    for key in ('logical_audit_id', 'wave_id'):
        value = telemetry.get(key)
        if value:
            receipt[key] = value
    return receipt


def _audit_first_attempt_index(args) -> int:
    raw = getattr(args, 'attempt_index', None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return 1


def _record_audit_failover(root, fields, family, profile, receipt,
                           outcome_map, launch_err, exclude_profiles,
                           failover_attempts, attempt_idx, dispatch_id) -> None:
    exclude_profiles.add(encode_model_key(fields['pool'], fields['model']))
    err_code = (type(launch_err).__name__ if launch_err is not None
                else outcome_map.get('error_code'))
    try:
        record_project_model_cooldown(
            root, fields['pool'], fields['model'],
            reason='timeout' if _audit_timed_out(outcome_map) else 'consecutive_failures',
            now_ts=int(time.time()))
    except (ProjectCapabilityMatrixError, OSError, ValueError):
        pass
    failover_attempts.append(_audit_failover_record(
        attempt_idx, dispatch_id, fields, family, profile, receipt, err_code))


def _stamp_staged_wp_audit_receipt(staged_wp, *, dispatch_id, attempt_index,
                                   logical_audit_id, wave_id,
                                   failover_attempts) -> None:
    if staged_wp is None or not staged_wp.is_file():
        return
    try:
        data = json.loads(staged_wp.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    data['dispatch_id'] = dispatch_id
    data['attempt_index'] = attempt_index
    if logical_audit_id:
        data['logical_audit_id'] = logical_audit_id
    if wave_id:
        data['wave_id'] = wave_id
    if failover_attempts:
        data['failover_attempts'] = list(failover_attempts)
    _atomic_write_file_bytes(staged_wp, dump_json_bytes(data))


def _attach_audit_physical_identity(exc: BaseException, telemetry: Mapping) -> None:
    """Carry the emitted telemetry identity on a re-raised executor exception."""
    try:
        exc._audit_physical_identity = {
            'dispatch_id': telemetry.get('dispatch_id'),
            'attempt_index': telemetry.get('attempt_index'),
            'attempt_started_ts_ms': telemetry.get('started_at_ms'),
            'attempt_finished_ts_ms': telemetry.get('finished_at_ms'),
        }
    except (AttributeError, TypeError):
        pass


def _run_audit_single_attempt(attempt_args, root, config_view, effective, digest,
                              fields, family, profile, prompt, materials,
                              task_label, start_ts, *, attempt_idx=1,
                              attempt_started_at_ms=None, logical_audit_id=None,
                              wave_id=None, pricing_bundle: Mapping | None = None):
    invoked_ns = time.time_ns()
    telemetry, credit_source, pricing_bundle = _audit_telemetry_setup(
        root, attempt_args, config_view, effective, fields, family, digest, start_ts,
        pricing_bundle=pricing_bundle)
    telemetry.update(attempt_index=attempt_idx, started_at_ms=attempt_started_at_ms,
                     logical_audit_id=logical_audit_id, wave_id=wave_id)
    prompt_info = prompt_record(prompt, task_label)
    prompt_sha = prompt_info['sha256']
    evidence_policy = resolve_evidence_policy(effective)
    dispatch_policy, policy_meta = with_dispatch_evidence_defaults(
        evidence_policy, cli_ttl_seconds=getattr(attempt_args, 'evidence_ttl_seconds', None))
    runnable, _capability = effective_entry(profile)
    patterns = semantic_failure_patterns(runnable)
    audit_fp = compute_executor_fingerprint(profile, mode='ask')
    invoked_at = _effective_ts(attempt_args)
    ttl_seconds, ttl_source = resolve_effective_dispatch_ttl(
        getattr(attempt_args, 'evidence_ttl_seconds', None), evidence_policy,
        'verified_readonly_invocation')
    options = {'evidence_policy': dispatch_policy}
    if (getattr(attempt_args, 'now_ts', None) is not None
            and _accepts_keyword(run_declarative_executor, 'evidence_now_ts')):
        options['evidence_now_ts'] = int(attempt_args.now_ts)
    if _accepts_keyword(run_declarative_executor, 'invalidation_tier'):
        options['invalidation_tier'] = 'verified_readonly_invocation'
    attempt_id = _audit_stable_attempt_id(attempt_args)
    audit_state = getattr(attempt_args, '_audit_execution_state', None)
    if isinstance(audit_state, dict):
        audit_state.update(attempt_id=attempt_id, process_spawned=False)
    allocation = {'eligible_competing_pools_by_seat': fields.get(
        '_eligible_competing_pools_by_seat')}
    outcome, launch_err, started = None, None, False
    try:
        outcome = run_declarative_executor(runnable, prompt, root, **options)
        outcome_map = outcome if isinstance(outcome, Mapping) else {}
        started = (outcome_map.get('process_spawned') is not False
                   and outcome_map.get('semantic_state') != 'not_started')
        if isinstance(audit_state, dict):
            audit_state['process_spawned'] = started
    except Exception as err:
        launch_err = err
    if started and not getattr(attempt_args, 'no_record_usage', False):
        record_project_pool_dispatch(
            root, audit_pools=[fields['pool']], role=fields['role'],
            model=fields['model'], now_ts=getattr(attempt_args, 'now_ts', None),
            attempt_id=attempt_id,
            audit_deficit_step=_deficit_step_for_seat(allocation, fields['role'], fields['pool']),
            **_deficit_record_options(effective))
    if launch_err is not None:
        err = launch_err
        finish_ts = int(time.time())
        telemetry['dispatch_id'] = _audit_dispatch_id(
            prompt_sha, fields, start_ts, finish_ts, invoked_ns, '')
        telemetry['finished_at_ms'] = _audit_finish_ms(attempt_started_at_ms)
        _audit_emit_telemetry(
            attempt_args, root, fields, ok=False, semantic_state='launch_error',
            error_code=type(err).__name__, timed_out=False, duration_ms=None,
            audit_verdict=None, credit_source=credit_source, **telemetry)
        _attach_audit_physical_identity(err, telemetry)
        return None, 2, {'error_code': type(err).__name__, 'attempt_id': attempt_id,
                         'process_spawned': False}, err, telemetry['dispatch_id']
    finish_ts = int(time.time())
    telemetry['finished_at_ms'] = _audit_finish_ms(attempt_started_at_ms)
    output_sha = hashlib.sha256(
        _audit_reply_text(outcome).encode('utf-8')).hexdigest()
    telemetry['dispatch_id'] = _audit_dispatch_id(
        prompt_sha, fields, start_ts, finish_ts, invoked_ns, output_sha)
    try:
        receipt, code = _audit_after_run(
            attempt_args, root, fields, telemetry, prompt_sha, outcome, patterns,
            pricing_bundle=pricing_bundle, credit_source=credit_source,
            prompt_info=prompt_info, materials=materials,
            invoked_at=invoked_at, executor_fingerprint=audit_fp,
            evidence_policy=evidence_policy, dispatch_policy=dispatch_policy,
            policy_meta=policy_meta, ttl_seconds=ttl_seconds, ttl_source=ttl_source,
            profile=profile)
    except Exception as err:
        _attach_audit_physical_identity(err, telemetry)
        raise
    receipt = _stamp_audit_receipt_identity(receipt, telemetry)
    outcome_map = dict(outcome) if isinstance(outcome, Mapping) else {}
    outcome_map.update(attempt_id=attempt_id, process_spawned=started)
    if isinstance(receipt, dict):
        receipt.update(attempt_id=attempt_id, process_spawned=started)
    return receipt, code, outcome_map, None, telemetry['dispatch_id']


def _attach_audit_receipt_metadata(receipt, seat_req, author_ctx, pkg_summary,
                                   failover_attempts, overflow_rerouted) -> None:
    if not isinstance(receipt, dict):
        return
    if isinstance(receipt.get('execution'), dict):
        receipt['execution']['capability_resolution'] = dict(seat_req)
    if author_ctx.get('author_receipts'):
        receipt['author_receipts'] = list(author_ctx['author_receipts'])
    if pkg_summary is not None:
        receipt['packaged_context'] = dict(pkg_summary)
    if failover_attempts:
        receipt['failover_attempts'] = list(failover_attempts)
    if overflow_rerouted:
        receipt['overflow_rerouted'] = True
        receipt['overflow_reroute_reason'] = (
            'packaged_context_overflow_rerouted_to_readonly_repo')


def _resolve_audit_attempt_context(root, args, config_view, effective, base_fields,
                                   seat_req, author_ctx, tier_mode, now_ts,
                                   exclude_profiles, task_prompt, merged_materials,
                                   overflow_budget):
    """Select seat, validate eligibility, build prompt, and apply auto overflow reroute."""
    fields = dict(base_fields)
    fields['_eligible_competing_pools_by_seat'] = getattr(
        args, '_eligible_competing_pools_by_seat', None)
    fields['_seat_req'] = dict(seat_req)
    fields['_author_ctx'] = author_ctx
    fields['_tier_mode'] = tier_mode
    rerouted = False
    if tier_mode != 'explicit':
        sel_pool, sel_model, degraded = _select_audit_seat_auto(
            root, args, config_view, fields, seat_req, author_ctx, now_ts,
            exclude_profiles=exclude_profiles)
        fields['pool'] = sel_pool
        fields['model'] = sel_model
        fields['_allow_degraded_review'] = degraded
    family, profile = _audit_seat_and_profile(root, args, config_view, fields, now_ts)
    prompt, materials, pkg_summary, p_err, overflow, unsup = _prepare_audit_prompt(
        root, args, fields, seat_req, profile, effective, task_prompt, merged_materials)
    if p_err is not None:
        if (overflow or unsup) and getattr(args, '_wave_scheduled_seat', False) and seat_req.get('requested_context_mode') == 'auto':
            err = ValueError('packaged_context_overflow_needs_reroute')
            err.code = 'packaged_context_overflow_needs_reroute'
            err.packaged_context_overflow = True
            raise err
        can_reroute = (
            (overflow or unsup) and tier_mode == 'auto'
            and seat_req.get('requested_context_mode') == 'auto'
            and seat_req.get('required_tool_access') != 'readonly_repo'
            and overflow_budget.try_consume()
        )
        if not can_reroute:
            raise ValueError(p_err)
        seat_req = {
            **dict(seat_req),
            'required_tool_access': 'readonly_repo',
            'effective_context_mode': 'readonly_repo',
            'effective_source': 'packaged_context_overflow_rerouted_to_readonly_repo',
        }
        rerouted = True
        fields = dict(base_fields)
        fields['_seat_req'] = dict(seat_req)
        fields['_author_ctx'] = author_ctx
        fields['_tier_mode'] = tier_mode
        sel_pool, sel_model, degraded = _select_audit_seat_auto(
            root, args, config_view, fields, seat_req, author_ctx, now_ts,
            exclude_profiles=exclude_profiles)
        fields['pool'] = sel_pool
        fields['model'] = sel_model
        fields['_allow_degraded_review'] = degraded
        family, profile = _audit_seat_and_profile(root, args, config_view, fields, now_ts)
        prompt, materials, pkg_summary, p_err2, _, _ = _prepare_audit_prompt(
            root, args, fields, seat_req, profile, effective, task_prompt, merged_materials)
        if p_err2 is not None:
            raise ValueError(p_err2)
    return fields, seat_req, family, profile, prompt, materials, pkg_summary, rerouted


def _dispatch_audit(args) -> tuple[dict, int]:
    if getattr(args, 'advisory_bridge_raw', None) is not None:
        return _dispatch_host_native_advisory_bridge(args)
    root = (Path(args.project_root).resolve() if Path(args.project_root).exists()
            else Path(args.project_root))
    base_fields = _audit_request_fields(args)
    for key in ('logical_audit_id', 'wave_id'):
        value = getattr(args, key, None)
        if value:
            base_fields[key] = value
    config_view = _audit_config_view(root, args)
    effective = config_view['effective']
    digest = compute_effective_governance_policy_digest(effective)
    author_ctx = _audit_author_context(args)
    seat_req = _audit_seat_requirement(args, effective, base_fields)
    tier_mode = _audit_seat_tier(base_fields)
    audit_policy = _audit_capability_policy(effective)
    overflow_budget = _audit_overflow_budget(args, effective)
    max_retries = (int(audit_policy.get('audit_max_failover_attempts', 1))
                   if (tier_mode != 'explicit'
                       and audit_policy.get('audit_auto_failover_enabled', True))
                   else 0)
    actual_task = (_resolve_actual_read_path(args.task_file, root)
                   if args.task_file is not None else None)
    task_label = (_repo_rel_if_confined(actual_task, root)
                  if actual_task is not None else None)
    exclude_profiles: set[str] = set()
    failover_attempts: list[dict] = []
    use_staging = max_retries > 0
    tmp_ctx = tempfile.TemporaryDirectory(prefix='coop-audit-attempts-') if use_staging else None
    staging_dir = Path(tmp_ctx.name) if tmp_ctx is not None else None
    start_attempt_index = _audit_first_attempt_index(args)
    try:
        frozen_pricing_bundle = _audit_pricing_bundle(root, config_view)
        for local_idx in range(1, max_retries + 2):
            attempt_idx = start_attempt_index + local_idx - 1
            attempt_started_at_ms = int(time.time() * 1000)
            attempt_start_ts = (
                int(args.now_ts) if getattr(args, 'now_ts', None) is not None
                else int(attempt_started_at_ms // 1000))
            task_prompt = load_task_prompt(actual_task) if actual_task is not None else ''
            merged_materials = _merged_dispatch_materials(
                getattr(args, 'inline_file', []) or [], root, ())
            fields, eff_req, family, profile, prompt, materials, pkg_summary, rerouted = (
                _resolve_audit_attempt_context(
                    root, args, config_view, effective, base_fields, seat_req,
                    author_ctx, tier_mode, attempt_start_ts, exclude_profiles,
                    task_prompt, merged_materials, overflow_budget))
            seat_req = eff_req
            try:
                _resolve_safe_local_target(args.raw_output)
            except OSError:
                telemetry, credit_source, _ = _audit_telemetry_setup(
                    root, args, config_view, effective, fields, family, digest,
                    attempt_start_ts, pricing_bundle=frozen_pricing_bundle)
                _emit_audit_raw_output_write_failed(
                    args, root, fields, telemetry, credit_source,
                    timed_out=False, duration_ms=0)
                raise
            attempt_args, staged_raw, staged_wp = _audit_staged_args(
                args, staging_dir, attempt_idx)
            receipt, code, outcome_map, launch_err, disp_id = _run_audit_single_attempt(
                attempt_args, root, config_view, effective, digest, fields, family,
                profile, prompt, materials, task_label, attempt_start_ts,
                attempt_idx=attempt_idx, attempt_started_at_ms=attempt_started_at_ms,
                logical_audit_id=fields.get('logical_audit_id'),
                wave_id=fields.get('wave_id'),
                pricing_bundle=frozen_pricing_bundle)
            if (local_idx <= max_retries
                    and _audit_can_failover(receipt, code, outcome_map, tier_mode, audit_policy)):
                _record_audit_failover(
                    root, fields, family, profile, receipt, outcome_map,
                    launch_err, exclude_profiles, failover_attempts,
                    attempt_idx, disp_id)
                continue
            if launch_err is not None:
                launch_err._process_spawned = bool(outcome_map.get('process_spawned', False))
                raise launch_err
            _stamp_staged_wp_audit_receipt(
                staged_wp, dispatch_id=disp_id, attempt_index=attempt_idx,
                logical_audit_id=fields.get('logical_audit_id'),
                wave_id=fields.get('wave_id'),
                failover_attempts=failover_attempts)
            _publish_staged_audit_files(args, root, staged_raw, staged_wp, receipt)
            _attach_audit_receipt_metadata(
                receipt, seat_req, author_ctx, pkg_summary, failover_attempts, rerouted)
            return receipt, code
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    raise ValueError('audit_seat_unavailable')


def _audit_evidence_context(args, evidence_policy, dispatch_policy, ttl_seconds,
                            ttl_source, invoked_at):
    raw_policy = evidence_policy if isinstance(evidence_policy, Mapping) else None
    if not isinstance(dispatch_policy, Mapping):
        dispatch_policy, _meta = with_dispatch_evidence_defaults(
            raw_policy, cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    if ttl_seconds is None or ttl_source is None:
        ttl_seconds, ttl_source = resolve_effective_dispatch_ttl(
            getattr(args, 'evidence_ttl_seconds', None), raw_policy or {},
            'verified_readonly_invocation')
    if invoked_at is None:
        invoked_at = _effective_ts(args)
    completed_at = _effective_ts(args, min_ts=invoked_at)
    return (raw_policy, dispatch_policy, ttl_seconds, ttl_source,
            invoked_at, completed_at)


def _audit_ttl_block(args, raw_policy, policy_meta) -> dict:
    meta = policy_meta if isinstance(policy_meta, Mapping) else {}
    if not meta:
        _, meta = with_dispatch_evidence_defaults(
            raw_policy or {},
            cli_ttl_seconds=getattr(args, 'evidence_ttl_seconds', None))
    return {
        'cli_arg_seconds': getattr(args, 'evidence_ttl_seconds', None),
        'config_ttl_seconds': (raw_policy.get('ttl_seconds')
                               if isinstance(raw_policy, Mapping) else None),
        'effective_ttl_seconds': meta.get('effective_ttl_seconds'),
        'source': meta.get('ttl_source'),
    }


def _audit_raw_output_block_best_effort(args, reply, root=None) -> dict | None:
    try:
        raw_path, raw_bytes, raw_sha = _save_audit_raw_output(args, reply)
    except OSError:
        return None
    eff_root = root if root is not None else getattr(args, 'project_root', None)
    file_label = (_repo_rel_if_confined(raw_path, eff_root)
                  if eff_root is not None else str(raw_path))
    return {'file': file_label, 'bytes': len(raw_bytes), 'sha256': raw_sha}


def _audit_profile_diagnostics(profile: Mapping | None) -> dict:
    if not isinstance(profile, Mapping):
        return {}
    diag = {}
    try:
        diag['tool_access'] = validate_readonly_tool_access(profile)
    except DispatchProfileError:
        diag['tool_access'] = 'invalid'
    try:
        diag['sensitive_read_isolation'] = resolve_sensitive_read_isolation(profile)
    except DispatchProfileError:
        diag['sensitive_read_isolation'] = 'invalid'
    return diag


def _audit_execution_diagnostics(outcome_map: Mapping | None,
                                 profile: Mapping | None = None) -> dict:
    """Extract non-null diagnostic fields from an audit outcome for receipts."""
    diag = _audit_profile_diagnostics(profile)
    if not isinstance(outcome_map, Mapping):
        return diag
    fields = (
        'error_code', 'duration_ms', 'stderr_excerpt', 'stall_reason',
        'liveness_mode', 'killed_tree', 'qualified_stop_proven',
        'last_activity_age_sec', 'observed_model_id', 'fault_kind',
        'retryable', 'stop_reason',
    )
    for key in fields:
        if key in outcome_map and outcome_map[key] is not None:
            diag[key] = outcome_map[key]
    return diag


def _audit_readonly_gate_receipt(args, fields, telemetry, prompt_sha, exit_code,
                                 status: str, error_code: str, *, outcome_map,
                                 profile, prompt_info, materials, renewal,
                                 invalidation, ttl_block) -> dict:
    family = telemetry['family']
    executed_seat = {
        'role': fields['role'], 'pool': fields['pool'], 'model_id': fields['model'],
        'family': family, 'tier': fields.get('tier', 'tier_s1'),
        'profile_id': encode_model_key(fields['pool'], fields['model']),
    }
    if ADVISORY_ROLE_RE.match(fields['role']):
        executed_seat['voting_weight'] = 0
        executed_seat['advisory_only'] = True
    prompt_record_value = (
        dict(prompt_info) if isinstance(prompt_info, Mapping)
        else {'task_file': str(args.task_file), 'sha256': prompt_sha})
    diag = _audit_execution_diagnostics(outcome_map, profile)
    exec_block = {
        **diag,
        'exit_code': exit_code,
        'semantic_state': status,
        'error_code': error_code,
        'executed_seat': executed_seat,
    }
    if diag.get('error_code') and diag.get('error_code') != error_code:
        exec_block['executor_error_code'] = diag['error_code']
    receipt = {
        'schema': _RECEIPT_SCHEMA, 'dispatch_kind': 'audit', 'mode': 'ask',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': status,
        'prompt': prompt_record_value,
        'execution': exec_block,
        'output': None,
        'token_usage': telemetry['token_usage'],
        'cost_estimate': telemetry['cost_estimate'],
        'evidence_renewal': renewal,
        'evidence_ttl': ttl_block,
    }
    if invalidation is not None:
        receipt['evidence_invalidation'] = {
            **invalidation, 'pool': fields['pool'], 'model': fields['model']}
    if isinstance(materials, list) and materials:
        receipt['materials'] = list(materials)
    return receipt


def _audit_readonly_post_gate(args, root, fields, telemetry, prompt_sha,
                              outcome_map, *, profile, exit_code, duration_ms,
                              timed_out, credit_source, prompt_info, materials,
                              invoked_at, evidence_policy, dispatch_policy,
                              policy_meta, ttl_seconds, ttl_source):
    if fields.get('_req_ro') is not True:
        return None
    before_snap = fields.get('_before_snap')
    excludes = fields.get('_audit_excludes') or ()
    after_snap = capture_git_workspace_snapshot(root, exclude_rel_paths=excludes)
    mutated_tool = (outcome_map.get('mutating_tool_calls') or 0) > 0
    acp_incomplete = (
        isinstance(profile, Mapping)
        and profile.get('output_mode') == 'acp_envelope'
        and (outcome_map.get('tool_telemetry_source') != 'acp_client'
             or outcome_map.get('telemetry_complete') is not True)
    )
    missing_post_reply = (
        (outcome_map.get('tool_calls_count') or 0) > 0
        and outcome_map.get('post_tool_reply_present') is False
    )
    snap_diff = snapshots_content_differ(before_snap, after_snap)
    actual_mutation = mutated_tool or snap_diff
    telemetry_incomplete = acp_incomplete or missing_post_reply
    raw_policy, _dp, _ttl, _src, _inv_at, completed_at = _audit_evidence_context(
        args, evidence_policy, dispatch_policy, ttl_seconds, ttl_source, invoked_at)
    ttl_block = _audit_ttl_block(args, raw_policy, policy_meta)
    if actual_mutation:
        invalidation = None
        try:
            res = mark_stale(
                root, pool=fields['pool'], model=fields['model'],
                reason='audit_workspace_mutated', now_ts=completed_at,
                evidence_tier='verified_readonly_invocation')
            invalidation = {
                'invalidated': True, 'attempted': True,
                'reason': 'audit_workspace_mutated',
                'marked_at': res.get('marked_at', completed_at),
                'evidence_tier': 'verified_readonly_invocation',
            }
        except (OSError, ValueError, TypeError) as err:
            invalidation = {
                'invalidated': False, 'attempted': True,
                'reason': 'audit_workspace_mutated',
                'marked_at': None, 'error': f'{type(err).__name__}:{err}',
            }
        _audit_emit_telemetry(
            args, root, fields, ok=False, semantic_state='readonly_violation',
            error_code='audit_workspace_mutated', timed_out=timed_out,
            duration_ms=duration_ms, audit_verdict=None,
            credit_source=credit_source, **telemetry)
        receipt = _audit_readonly_gate_receipt(
            args, fields, telemetry, prompt_sha, exit_code,
            'readonly_violation', 'audit_workspace_mutated',
            outcome_map=outcome_map, profile=profile,
            prompt_info=prompt_info, materials=materials,
            renewal={'renewed': False, 'reason': 'readonly_violation'},
            invalidation=invalidation, ttl_block=ttl_block)
        return receipt, 2
    if after_snap.get('ok') is not True:
        _audit_emit_telemetry(
            args, root, fields, ok=False,
            semantic_state='readonly_snapshot_unavailable',
            error_code='readonly_snapshot_unavailable', timed_out=timed_out,
            duration_ms=duration_ms, audit_verdict=None,
            credit_source=credit_source, **telemetry)
        receipt = _audit_readonly_gate_receipt(
            args, fields, telemetry, prompt_sha, exit_code,
            'readonly_snapshot_unavailable', 'readonly_snapshot_unavailable',
            outcome_map=outcome_map, profile=profile,
            prompt_info=prompt_info, materials=materials,
            renewal={'renewed': False, 'reason': 'readonly_snapshot_unavailable'},
            invalidation=None, ttl_block=ttl_block)
        return receipt, 2
    if telemetry_incomplete:
        if outcome_map.get('ok') is not True:
            return None
        _audit_emit_telemetry(
            args, root, fields, ok=False,
            semantic_state='acp_telemetry_incomplete',
            error_code='acp_telemetry_incomplete', timed_out=timed_out,
            duration_ms=duration_ms, audit_verdict=None,
            credit_source=credit_source, **telemetry)
        receipt = _audit_readonly_gate_receipt(
            args, fields, telemetry, prompt_sha, exit_code,
            'acp_telemetry_incomplete', 'acp_telemetry_incomplete',
            outcome_map=outcome_map, profile=profile,
            prompt_info=prompt_info, materials=materials,
            renewal={'renewed': False, 'reason': 'acp_telemetry_incomplete'},
            invalidation=None, ttl_block=ttl_block)
        return receipt, 2
    return None


def _audit_mismatch_receipt(args, fields, telemetry, prompt_sha, exit_code,
                            renewal, invalidation, output_block, *,
                            prompt_info=None, materials=None,
                            outcome_map=None) -> dict:
    family = telemetry['family']
    executed_seat = {
        'role': fields['role'], 'pool': fields['pool'], 'model_id': fields['model'],
        'family': family, 'tier': fields.get('tier', 'tier_s1'),
        'profile_id': encode_model_key(fields['pool'], fields['model']),
    }
    if ADVISORY_ROLE_RE.match(fields['role']):
        executed_seat['voting_weight'] = 0
        executed_seat['advisory_only'] = True
    prompt_record_value = (
        dict(prompt_info) if isinstance(prompt_info, Mapping)
        else {'task_file': str(args.task_file), 'sha256': prompt_sha})
    diag = _audit_execution_diagnostics(outcome_map)
    exec_block = {
        **diag,
        'exit_code': exit_code,
        'semantic_state': 'observed_model_mismatch',
        'error_code': 'observed_model_mismatch',
        'executed_seat': executed_seat,
    }
    if diag.get('error_code') and diag.get('error_code') != 'observed_model_mismatch':
        exec_block['executor_error_code'] = diag['error_code']
    receipt = {
        'schema': _RECEIPT_SCHEMA, 'dispatch_kind': 'audit', 'mode': 'ask',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': 'observed_model_mismatch',
        'prompt': prompt_record_value,
        'execution': exec_block,
        'output': output_block,
        'token_usage': telemetry['token_usage'],
        'cost_estimate': telemetry['cost_estimate'],
        'evidence_renewal': renewal,
    }
    if invalidation is not None:
        receipt['evidence_invalidation'] = {
            **invalidation, 'pool': fields['pool'], 'model': fields['model']}
    if isinstance(materials, list) and materials:
        receipt['materials'] = list(materials)
    return receipt


def _audit_handle_model_mismatch(args, root, fields, telemetry, prompt_sha,
                                 outcome_map, *, semantic_state, exit_code,
                                 duration_ms, timed_out, observed, reply,
                                 credit_source=None, prompt_info=None,
                                 materials=None, invoked_at=None,
                                 executor_fingerprint=None,
                                 evidence_policy=None, dispatch_policy=None,
                                 policy_meta=None, ttl_seconds=None,
                                 ttl_source=None) -> tuple[dict, int]:
    raw_policy, dispatch_policy, ttl_seconds, ttl_source, invoked_at, completed_at = (
        _audit_evidence_context(args, evidence_policy, dispatch_policy,
                                ttl_seconds, ttl_source, invoked_at))
    renewal, invalidation = _post_invocation_evidence(
        root, pool=fields['pool'], model=fields['model'],
        tier='verified_readonly_invocation', outcome=outcome_map,
        semantic_state=semantic_state, verdict_ok=False,
        policy=raw_policy, dispatch_policy=dispatch_policy,
        ttl_seconds=ttl_seconds, ttl_source=ttl_source,
        invoked_at=invoked_at, completed_at=completed_at,
        executor_fingerprint=executor_fingerprint)
    output_block = _audit_raw_output_block_best_effort(args, reply, root=root)
    _audit_emit_telemetry(
        args, root, fields, ok=False, semantic_state='observed_model_mismatch',
        error_code='observed_model_mismatch', timed_out=timed_out,
        duration_ms=duration_ms, audit_verdict=None,
        credit_source=credit_source, **telemetry)
    receipt = _audit_mismatch_receipt(
        args, fields, telemetry, prompt_sha, exit_code, renewal, invalidation,
        output_block, prompt_info=prompt_info, materials=materials,
        outcome_map=outcome_map)
    receipt['evidence_ttl'] = _audit_ttl_block(args, raw_policy, policy_meta)
    return receipt, 2


def _audit_evidence_result(args, root, fields, outcome_map, *, semantic_state,
                           verdict_ok, evidence_policy, dispatch_policy,
                           policy_meta, ttl_seconds, ttl_source, invoked_at,
                           executor_fingerprint):
    """Run post-invocation evidence handling and return receipt fields."""
    raw_policy, dispatch_policy, ttl_seconds, ttl_source, invoked_at, completed_at = (
        _audit_evidence_context(args, evidence_policy, dispatch_policy,
                                ttl_seconds, ttl_source, invoked_at))
    renewal, invalidation = _post_invocation_evidence(
        root, pool=fields['pool'], model=fields['model'],
        tier='verified_readonly_invocation', outcome=outcome_map,
        semantic_state=semantic_state, verdict_ok=verdict_ok,
        policy=raw_policy, dispatch_policy=dispatch_policy,
        ttl_seconds=ttl_seconds, ttl_source=ttl_source,
        invoked_at=invoked_at, completed_at=completed_at,
        executor_fingerprint=executor_fingerprint)
    return renewal, invalidation, _audit_ttl_block(args, raw_policy, policy_meta)


def _audit_emit_outcome(args, root, fields, telemetry, outcome_map, reply, *,
                        semantic_state, exit_code, duration_ms, timed_out,
                        credit_source):
    """Parse the verdict for ok runs and emit exactly one outcome telemetry row."""
    verdict = None
    if exit_code == 0 and semantic_state == 'ok':
        try:
            verdict = _parse_audit_verdict(reply, fields['expected'])
        except (ValueError, TypeError):
            _audit_emit_telemetry(
                args, root, fields, ok=False, semantic_state='verdict_parse_error',
                error_code='audit_verdict_parse_failed', timed_out=timed_out,
                duration_ms=duration_ms, audit_verdict=None,
                credit_source=credit_source, **telemetry)
            raise
        _audit_emit_telemetry(
            args, root, fields, ok=True, semantic_state='ok', error_code=None,
            timed_out=timed_out, duration_ms=duration_ms, audit_verdict=verdict,
            credit_source=credit_source, **telemetry)
    else:
        code = outcome_map.get('error_code') or (
            'non_zero_exit' if exit_code not in (0, None) else 'semantic_state_not_ok')
        _audit_emit_telemetry(
            args, root, fields, ok=False, semantic_state=semantic_state,
            error_code=code, timed_out=timed_out, duration_ms=duration_ms,
            audit_verdict=None, credit_source=credit_source, **telemetry)
    return verdict


def _audit_after_run(args, root, fields, telemetry, prompt_sha, outcome,
                     patterns, *, pricing_bundle=None, credit_source=None,
                     prompt_info=None, materials=None, invoked_at=None,
                     executor_fingerprint=None, evidence_policy=None,
                     dispatch_policy=None, policy_meta=None, ttl_seconds=None,
                     ttl_source=None, profile=None) -> tuple[dict, int]:
    outcome_map = outcome if isinstance(outcome, Mapping) else {}
    if telemetry.get('finished_at_ms') is None:
        telemetry['finished_at_ms'] = _audit_finish_ms(telemetry.get('started_at_ms'))
    seat = {'pool': fields['pool'], 'model': fields['model'],
            'model_id': fields['model'], 'role': fields['role']}
    token_usage, cost_estimate = _attempt_usage_cost(
        outcome_map, seat, pricing_bundle or {})
    telemetry.update(token_usage=token_usage, cost_estimate=cost_estimate)
    reply = outcome_map.get('reply_text', '')
    if not isinstance(reply, str):
        reply = ''
    semantic_state = (evaluate_semantic_state(outcome_map, patterns)
                      if isinstance(outcome, Mapping) else 'failed')
    exit_code = outcome_map.get('exit_code')
    duration_ms = outcome_map.get('duration_ms')
    timed_out = _audit_timed_out(outcome_map)
    cancelled = (outcome_map.get('cancelled') is True
                 or outcome_map.get('error_code') == 'cancelled_by_user')
    gate_block = _audit_readonly_post_gate(
        args, root, fields, telemetry, prompt_sha, outcome_map,
        profile=profile, exit_code=exit_code, duration_ms=duration_ms,
        timed_out=timed_out, credit_source=credit_source,
        prompt_info=prompt_info, materials=materials, invoked_at=invoked_at,
        evidence_policy=evidence_policy, dispatch_policy=dispatch_policy,
        policy_meta=policy_meta, ttl_seconds=ttl_seconds, ttl_source=ttl_source)
    if gate_block is not None:
        return gate_block
    observed_raw = outcome_map.get('observed_model_id')
    observed = (observed_raw.strip()
                if isinstance(observed_raw, str) and observed_raw.strip() else None)
    if not cancelled and observed is not None and observed != fields['model']:
        return _audit_handle_model_mismatch(
            args, root, fields, telemetry, prompt_sha, outcome_map,
            semantic_state=semantic_state, exit_code=exit_code,
            duration_ms=duration_ms, timed_out=timed_out, observed=observed,
            reply=reply, credit_source=credit_source, prompt_info=prompt_info,
            materials=materials, invoked_at=invoked_at,
            executor_fingerprint=executor_fingerprint,
            evidence_policy=evidence_policy, dispatch_policy=dispatch_policy,
            policy_meta=policy_meta, ttl_seconds=ttl_seconds,
            ttl_source=ttl_source)
    ok_result = exit_code == 0 and semantic_state == 'ok'
    evidence_ctx = {
        'args': args, 'root': root, 'fields': fields, 'outcome_map': outcome_map,
        'evidence_policy': evidence_policy, 'dispatch_policy': dispatch_policy,
        'policy_meta': policy_meta, 'ttl_seconds': ttl_seconds,
        'ttl_source': ttl_source, 'invoked_at': invoked_at,
        'executor_fingerprint': executor_fingerprint}
    renewal = invalidation = ttl_block = None
    if not ok_result:
        renewal, invalidation, ttl_block = _audit_evidence_result(
            semantic_state=semantic_state, verdict_ok=False, **evidence_ctx)
        if invalidation is not None:
            invalidation = {**invalidation, 'pool': fields['pool'],
                            'model': fields['model']}
    try:
        raw_path, raw_bytes, raw_sha = _save_audit_raw_output(args, reply)
    except OSError as err:
        if renewal is not None or invalidation is not None:
            if renewal is not None:
                setattr(err, 'evidence_renewal', renewal)
            if invalidation is not None:
                setattr(err, 'evidence_invalidation', invalidation)
        _emit_audit_raw_output_write_failed(
            args, root, fields, telemetry, credit_source,
            timed_out=timed_out, duration_ms=duration_ms)
        raise
    verdict = _audit_emit_outcome(
        args, root, fields, telemetry, outcome_map, reply,
        semantic_state=semantic_state, exit_code=exit_code,
        duration_ms=duration_ms, timed_out=timed_out, credit_source=credit_source)
    if ok_result:
        renewal, invalidation, ttl_block = _audit_evidence_result(
            semantic_state=semantic_state,
            verdict_ok=(exit_code == 0 and verdict is not None), **evidence_ctx)
        if invalidation is not None:
            invalidation = {**invalidation, 'pool': fields['pool'],
                            'model': fields['model']}
    receipt, code = _audit_finish_receipt(
        args, root, fields, telemetry, prompt_sha, outcome_map,
        semantic_state, exit_code, reply, verdict,
        raw_path, raw_bytes, raw_sha,
        prompt_info=prompt_info, materials=materials,
        evidence_renewal=renewal, evidence_invalidation=invalidation,
        profile=profile)
    if isinstance(receipt, dict):
        receipt['evidence_ttl'] = ttl_block
    return receipt, code


def _save_audit_raw_output(args, reply: str) -> tuple[Path, bytes, str]:
    _resolve_safe_local_target(args.raw_output)
    raw_path = Path(args.raw_output)
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    _publish_with_archive_lock(
        getattr(args, 'project_root', None), (raw_path,),
        lambda: write_reply(raw_path, reply))
    raw_bytes = raw_path.read_bytes()
    return raw_path, raw_bytes, hashlib.sha256(raw_bytes).hexdigest()


def _audit_finish_receipt(args, root, fields, telemetry, prompt_sha, outcome_map,
                          semantic_state, exit_code, reply, verdict,
                          raw_path, raw_bytes, raw_sha, *,
                          prompt_info=None, materials=None,
                          evidence_renewal=None, evidence_invalidation=None,
                          profile=None) -> tuple[dict, int]:
    family = telemetry['family']
    executed_seat = {
        'role': fields['role'], 'pool': fields['pool'], 'model_id': fields['model'],
        'family': family, 'tier': fields.get('tier', 'tier_s1'),
        'profile_id': encode_model_key(fields['pool'], fields['model']),
    }
    if ADVISORY_ROLE_RE.match(fields['role']):
        executed_seat['voting_weight'] = 0
        executed_seat['advisory_only'] = True
    prompt_record_value = (
        dict(prompt_info) if isinstance(prompt_info, Mapping)
        else {'task_file': str(args.task_file), 'sha256': prompt_sha})
    receipt = {
        'schema': _RECEIPT_SCHEMA, 'dispatch_kind': 'audit', 'mode': 'ask',
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
        'status': 'dispatched',
        'prompt': prompt_record_value,
        'execution': {'exit_code': exit_code, 'semantic_state': semantic_state,
                      'executed_seat': executed_seat,
                      **_audit_execution_diagnostics(outcome_map, profile)},
        'output': {'file': _repo_rel_if_confined(raw_path, root), 'bytes': len(raw_bytes), 'sha256': raw_sha},
        'token_usage': telemetry['token_usage'],
        'cost_estimate': telemetry['cost_estimate'],
    }
    if isinstance(evidence_renewal, Mapping):
        receipt['evidence_renewal'] = dict(evidence_renewal)
    if isinstance(evidence_invalidation, Mapping):
        receipt['evidence_invalidation'] = dict(evidence_invalidation)
    if isinstance(materials, list) and materials:
        receipt['materials'] = list(materials)
    try:
        _write_wp_audit_receipt(
            args, root, fields, family, telemetry['digest'],
            prompt_sha, raw_path, raw_sha, executed_seat, verdict,
            dispatch_id=telemetry.get('dispatch_id'),
            attempt_index=telemetry.get('attempt_index', 1),
            logical_audit_id=telemetry.get('logical_audit_id'),
            wave_id=telemetry.get('wave_id'))
    except OSError as err:
        if isinstance(receipt.get('evidence_renewal'), Mapping):
            setattr(err, 'evidence_renewal', dict(receipt['evidence_renewal']))
        if isinstance(receipt.get('evidence_invalidation'), Mapping):
            setattr(err, 'evidence_invalidation',
                    dict(receipt['evidence_invalidation']))
        raise
    return receipt, 0 if (semantic_state == 'ok' and exit_code == 0) else 2


def _audit_config_view(root, args):
    return _config_view_for_args(root, args)


def execute_dispatch_subcommand(args) -> int:
    audit_state = None
    if getattr(args, 'audit_exec_seat', None) is not None:
        audit_state = {'attempt_id': _audit_stable_attempt_id(copy.copy(args)),
                       'process_spawned': False}
        args._audit_execution_state = audit_state
    try:
        _validate_execution_claim_args(args)
        if getattr(args, 'plan_draft', False):
            receipt, code = _run_plan_draft_command(args)
        elif getattr(args, 'audit_exec_seat', None) is not None:
            receipt, code = _dispatch_audit(args)
        else:
            receipt, code = _dispatch(args)
    except _ERRORS as error:
        receipt = {
            'schema': _RECEIPT_SCHEMA, 'status': 'invalid_dispatch_request',
            'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
            'code': getattr(error, 'code', None) or str(error)[:200],
            'message': str(error)[:400],
            'scheduling_decision': _scheduling_decision(
                'invalid_dispatch_request', {}, None),
        }
        renewal = getattr(error, 'evidence_renewal', None)
        if isinstance(renewal, Mapping):
            receipt['evidence_renewal'] = dict(renewal)
        invalidation = getattr(error, 'evidence_invalidation', None)
        if isinstance(invalidation, Mapping):
            receipt['evidence_invalidation'] = dict(invalidation)
        if getattr(error, 'packaged_context_overflow', False):
            receipt['packaged_context_overflow'] = True
        code = 2
    if audit_state is not None:
        receipt.setdefault('attempt_id', audit_state['attempt_id'])
        receipt.setdefault('process_spawned', audit_state['process_spawned'])
    try:
        receipt = _compact_receipt_diagnostics(receipt, getattr(args, 'project_root', None))
    except SchedulingEvidenceBudgetError as exc:
        receipt['scheduling_evidence_error'] = str(exc)
        receipt['status'] = 'failed'
        code = 2 if code == 0 else code
    _emit(receipt, args.receipt, root=getattr(args, 'project_root', None))
    return code


def _compact_receipt_diagnostics(receipt, root):
    """在 ``_emit`` 前治理等价分流大回执；非法 id/不可解析 root 保持原样内联。"""
    dispatch_id = receipt.get('dispatch_id') if isinstance(receipt, Mapping) else None
    if not isinstance(dispatch_id, str) or not dispatch_id.strip() or root is None:
        return receipt
    try:
        runtime_root = resolve_project_runtime_dir(root)
        return compact_dispatch_receipt_diagnostics(
            receipt, runtime_root=runtime_root, decision_id=dispatch_id,
            inline_threshold_bytes=16384)
    except SchedulingEvidenceBudgetError:
        raise
    except (OSError, ValueError):
        return receipt


def _archive_lock_roots(target_paths, root=None):
    """反推全部落盘目标所属 ``coordination/requests`` 仓库根（规范 POSIX 升序去重）。"""
    roots = set()
    explicit = Path(root).resolve() if root is not None else None
    for raw in target_paths:
        if raw is None:
            continue
        try:
            path = Path(raw).resolve()
        except OSError:
            continue
        parts = path.parts
        for i in range(len(parts) - 3, -1, -1):
            if i >= 1 and parts[i] == 'coordination' and parts[i + 1] == 'requests':
                roots.add(Path(*parts[:i]).resolve().as_posix())
                break
        if explicit is not None:
            try:
                path.relative_to(explicit / 'coordination' / 'requests')
            except ValueError:
                continue
            roots.add(explicit.as_posix())
    return sorted(roots)


@contextlib.contextmanager
def _archive_lock_for_requests(target_paths, root=None):
    """落盘目标落入 ``coordination/requests/<id>/`` 时持有锁 1，与 ``gc coordination-exit apply`` 互斥。"""
    roots = _archive_lock_roots(target_paths, root=root)
    if not roots:
        yield
        return
    with contextlib.ExitStack() as stack:
        for owner_root in roots:
            stack.enter_context(
                request_archive_compressor.request_archive_compression_lock(owner_root))
        yield


def _publish_with_archive_lock(root, target_paths, fn):
    """向 ``coordination/requests/<id>/`` 落盘时与 ``gc coordination-exit apply`` 共用锁 1。"""
    with _archive_lock_for_requests(target_paths, root=root):
        return fn()


def _emit(receipt, receipt_path, root=None) -> None:
    payload = dump_json_bytes(receipt)
    if receipt_path is not None:
        target = Path(receipt_path)
        _publish_with_archive_lock(root, (target,),
                                   lambda: _atomic_write_file_bytes(target, payload))
    stream = getattr(sys.stdout, 'buffer', None)
    if stream is not None:
        stream.write(payload)
        stream.flush()
    else:
        sys.stdout.write(payload.decode('utf-8'))
