"""Extracted submodule ``dispatch_cmd_constants`` from ``dispatch_command.py``."""

import re
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.routing.cost_quota_policy import CostQuotaPolicyError
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.orchestration.dispatch.dispatch_prompt import DispatchPromptError
from synodx.interfaces.cli.cli_dispatch_parser import (
    _parse_probe_budget,
    _replace_cli_option,
    _strip_cli_option,
)
from synodx.policy.config.layered_config_manager import LayeredConfigError
from synodx.orchestration.mobile.mobile_task_executor import TaskTurnError
from synodx.storage.ledgers.store_project_capability_matrix import (
    ProjectCapabilityMatrixError,
    load_project_pool_deficits,
)
from synodx.storage.ledgers.store_semantic_checkpoints import ProjectSemanticStoreError
from synodx.policy.routing.user_selection_policy import VALID_TASK_TRAITS, normalize_family_tokens


_RECEIPT_SCHEMA = 'dispatch-receipt/1'


_SCHEDULING_DECISION_SCHEMA = 'dispatch-scheduling-decision/1'


_PRE_LAUNCH_ERRORS = frozenset((
    'non_interactive_unsupported', 'executor_not_found', 'launch_failed_before_spawn'))


_ERRORS = (DispatchPromptError, DispatchProfileError, LayeredConfigError,
           CostQuotaPolicyError, TaskTurnError, ProjectCapabilityMatrixError,
           ProjectSemanticStoreError, OSError, ValueError)


from synodx.policy.allocator.allocator_shortage_policy import (
    P1_OBJECTIVE_POLICY_KEYS as _P1_POLICY_KEYS,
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


def _extract_packaged_write_set_raw(prompt: str) -> list[str]:
    """Read raw backticked tokens from the declared write-set section before filtering."""
    if not isinstance(prompt, str):
        return []
    tokens: list[str] = []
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
            val = raw.strip()
            if val and val not in tokens:
                tokens.append(val)
    return tokens


def _extract_packaged_write_set(prompt: str) -> list[str]:
    """Read the declared write-set section; unsafe or non-relative paths are dropped."""
    write_set: list[str] = []
    for raw in _extract_packaged_write_set_raw(prompt):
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
