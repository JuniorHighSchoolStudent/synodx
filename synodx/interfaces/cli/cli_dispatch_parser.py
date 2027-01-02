"""Layer 6 物理子包：``dispatch`` 子命令参数注册与 CLI 参数解析。"""

from __future__ import annotations

import argparse
from pathlib import Path

from synodx.interfaces.cli.dispatch_review_metadata import parse_review_metadata
from synodx.policy.allocator.capability_discovery_allocator import ROLE_RANK
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError
from synodx.policy.routing.user_selection_policy import VALID_AUDIT_CONTEXT_MODES, VALID_AUDIT_PURPOSES


class _ExplicitChoiceAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, f'_{self.dest}_explicit', True)


def register_dispatch_subcommand(commands) -> None:
    command = commands.add_parser('dispatch')
    task_group = command.add_mutually_exclusive_group(required=True)
    task_group.add_argument('--task-file', type=Path, default=None)
    task_group.add_argument('--wave-manifest', type=Path, default=None,
                            help='JSON wave-dispatch-manifest/1 for parallel disjoint worktree execution')
    command.add_argument('--wave-max-workers', type=int, default=None,
                         help='override parallel worker count (1..16) for --wave-manifest')
    command.add_argument('--wave-dry-run', action='store_true', default=False,
                         help='validate --wave-manifest without spawning executors or writing host files')
    command.add_argument('--plan-draft', action='store_true',
                         help='read-only plan draft; no writes, votes or approvals')
    command.add_argument('--inline-file', action='append', type=Path, default=[])
    command.add_argument('--trellis-task', default=None,
                         help='read-only Trellis task id under .trellis/tasks/')
    command.add_argument('--exec-roles', default='auto',
                         help='execution seat roles, e.g. EXEC-E1 (default: auto)')
    command.add_argument('--expected-exec-profile', default=None,
                         help='expected executor profile id for claim validation')
    command.add_argument('--expected-exec-role', default=None,
                         help='expected executor role for claim validation')
    command.add_argument('--audit-roles', default=None,
                         help='omit to derive seats from the config quorum')
    command.add_argument('--author-family', action='append', default=[])
    command.add_argument('--executors', type=Path, default=None)
    command.add_argument('--quota-evidence', type=Path, default=None,
                         help='JSON list of explicit quota/cost declarations')
    command.add_argument('--project-root', type=Path, default=Path('.'))
    command.add_argument('--refresh-stale', action='store_true')
    command.add_argument('--evidence-ttl-seconds', type=int, default=None)
    command.add_argument('--max-credit-multiplier', type=float, default=None)
    command.add_argument('--now-ts', type=int, default=None)
    command.add_argument('--output', type=Path, default=None)
    command.add_argument('--receipt', type=Path, default=None)
    command.add_argument('--prior-pool-usage', type=Path, default=None)
    command.add_argument('--no-record-usage', action='store_true')
    command.add_argument('--sync-matrix', action='store_true')
    command.add_argument('--complexity', choices=('auto', 'simple', 'medium', 'complex'), default='auto')
    command.add_argument('--auto-escalate', action='store_true', default=None)
    command.add_argument('--no-auto-escalate', dest='auto_escalate', action='store_false')
    command.add_argument('--work-workspace', type=Path, default=None,
                         help='explicit isolated worktree for work execution')
    command.add_argument('--ephemeral-worktree', action='store_true', default=False,
                         help='run work execution in an isolated temporary worktree overlay and harvest write-set changes')
    command.add_argument('--working-tree', action='store_true', default=False,
                         help='anchor single-seat audit against uncommitted working-tree write-set bytes')
    command.add_argument('--working-tree-audit', action='store_true', default=False,
                         help='run multi-seat cross-family audit quorum against uncommitted working-tree write-set')
    _register_review_routing(command)
    command.add_argument('--verify-cmd', default=None,
                         help='verification command forwarded to packaged-patch executor')
    command.add_argument('--commit-work', action='store_true',
                         help='enable atomic commit on packaged-patch executor')
    command.add_argument('--commit-message', default=None,
                         help='commit message forwarded to packaged-patch executor')
    command.add_argument('--anchor-id', default=None,
                         help='execution anchor id binding dispatch scheduling')
    command.add_argument('--probe-budget', default=None,
                         help='non-negative probe budget for this dispatch')
    command.add_argument('--probe-all-pools', action='store_true',
                         help='uncapped probe coverage for enabled positive-weight pools')
    command.add_argument('--policy', type=Path, default=None,
                         help='project policy/config path for effective policy binding')
    command.add_argument('--audit-exec-seat', default=None,
                         help='explicit read-only audit seat role (REVIEW-* / SUP-*)')
    command.add_argument('--audit-seat-pool', default=None)
    command.add_argument('--audit-seat-model', default=None)
    command.add_argument('--audit-purpose', choices=sorted(VALID_AUDIT_PURPOSES),
                         default='general', action=_ExplicitChoiceAction)
    command.add_argument('--context-mode', choices=sorted(VALID_AUDIT_CONTEXT_MODES), default=None)
    command.add_argument('--author-receipt', action='append', type=Path, default=[])
    command.add_argument('--exclude-family', action='append', default=[])
    command.add_argument('--formal-seat-family', action='append', default=[])
    command.add_argument('--base-commit', default=None)
    command.add_argument('--sibling-output', action='append', default=[])
    command.add_argument('--require-readonly-repo', action='store_true', default=False,
                         help='require verified readonly_repo audit executor and workspace snapshot gate')
    command.add_argument('--require-sensitive-read-isolation', action='store_true', default=False,
                         help='require enforced sensitive-read isolation (implies --require-readonly-repo)')
    command.add_argument('--raw-output', type=Path, default=None)
    command.add_argument('--advisory-bridge-raw', type=Path, default=None,
                         help='host-native read-only subagent raw audit text file')
    command.add_argument('--host-attestation-ref', default=None,
                         help='host session/subagent trace reference')
    command.add_argument('--host-attestation-proof', type=Path, default=None,
                         help='host attestation proof file bound by SHA-256')
    command.add_argument('--wp-audit-receipt', type=Path, default=None)
    command.add_argument('--task-id', default=None, help='explicit task aggregate id for task-granular cost telemetry')
    command.add_argument('--stage-id', default=None, help='optional stage id for task-granular cost telemetry')
    command.add_argument('--wp-id', default=None)
    command.add_argument('--write-set', action='append', default=None,
                         help='explicit structured write set paths (repeatable or comma-separated)')
    command.add_argument('--slice-id', default=None)
    command.add_argument('--code-anchor', default=None)
    command.add_argument('--plan-id', default=None)
    command.add_argument('--plan-anchor-digest', default=None)
    command.add_argument('--plan-approval-receipt', type=Path, default=None)
    command.add_argument('--task-title', default=None)
    command.add_argument('--wp-title', default=None)
    command.add_argument('--slice-title', default=None)


def _register_review_routing(command):
    command.set_defaults(_review_scope_explicit=False)
    command.add_argument('--review-metadata', type=parse_review_metadata, help='JSON work identity and approved parent')
    command.add_argument('--review-scope', choices=('major', 'milestone', 'routine'),
                         default='major', action=_ExplicitChoiceAction,
                         help='risk-tiered review scope (major=always+S1, milestone=deep+S2, routine=lightweight+S2)')


def _replace_cli_option(argv, flag: str, value: str) -> list:
    out, index = [], 0
    while index < len(argv):
        item = argv[index]
        if item == flag:
            index += 2
            continue
        if isinstance(item, str) and item.startswith(flag + '='):
            index += 1
            continue
        out.append(item)
        index += 1
    out.extend((flag, value))
    return out


def _strip_cli_option(argv, flag: str) -> list:
    """Remove every occurrence of ``flag`` (and its value) from argv."""
    out, index = [], 0
    while index < len(argv):
        item = argv[index]
        if item == flag:
            index += 2
            continue
        if isinstance(item, str) and item.startswith(flag + '='):
            index += 1
            continue
        out.append(item)
        index += 1
    return out


def _parse_probe_budget(raw):
    if raw is None:
        return None, False
    if isinstance(raw, bool):
        raise ValueError('invalid_probe_budget')
    text = str(raw).strip()
    if not text or not text.isdigit():
        raise ValueError('invalid_probe_budget')
    return int(text), True


def _normalize_structured_writeset_path(raw_path: str) -> str:
    """Normalize a relative write-set path and reject .git or control chars."""
    if not isinstance(raw_path, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_path):
        raise DispatchProfileError('invalid_writeset_path')
    from synodx.storage.fencing.disjoint_writeset_claims import ClaimConflictError, normalize_rel_path
    try:
        rel = normalize_rel_path(raw_path)
    except ClaimConflictError as exc:
        raise DispatchProfileError('invalid_writeset_path') from exc
    if any(part.casefold() == '.git' for part in rel.split('/')):
        raise DispatchProfileError('invalid_writeset_path')
    return rel


def _normalize_structured_writeset_list(raw_items, *, empty_code='declared_write_set_empty') -> list[str]:
    """Validate and normalize a sequence of structured write-set paths."""
    if raw_items is None or not isinstance(raw_items, (list, tuple)) or not all(isinstance(x, str) for x in raw_items):
        raise DispatchProfileError('declared_write_set_invalid')
    if not raw_items:
        raise DispatchProfileError(empty_code)
    return sorted({_normalize_structured_writeset_path(item) for item in raw_items})


def _parse_cli_write_set(args) -> list[str] | None:
    """Parse repeatable/comma-separated --write-set CLI flags; None if omitted."""
    raw = getattr(args, 'write_set', None)
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or not all(isinstance(x, str) for x in raw):
        raise DispatchProfileError('declared_write_set_invalid')
    if not raw:
        raise DispatchProfileError('declared_write_set_empty')
    if getattr(args, '_structured_write_set', False):
        for part in raw:
            if part == '' or part.strip() == '':
                raise DispatchProfileError('declared_write_set_empty')
            if part != part.strip():
                raise DispatchProfileError('invalid_writeset_path')
        return _normalize_structured_writeset_list(raw)
    items = []
    for entry in raw:
        if entry == '':
            raise DispatchProfileError('declared_write_set_empty')
        for part in entry.split(','):
            if part == '' or part.strip() == '':
                raise DispatchProfileError('declared_write_set_empty')
            if part != part.strip():
                raise DispatchProfileError('invalid_writeset_path')
            items.append(_normalize_structured_writeset_path(part))
    return sorted(set(items))


def _validate_execution_claim_args(args) -> None:
    wave_manifest = getattr(args, 'wave_manifest', None)
    wave_dry_run = bool(getattr(args, 'wave_dry_run', False))
    wave_max_workers = getattr(args, 'wave_max_workers', None)
    if wave_manifest is not None:
        if (getattr(args, 'task_file', None) is not None
                or getattr(args, 'working_tree', False) or getattr(args, 'working_tree_audit', False)
                or getattr(args, 'plan_draft', False) or getattr(args, 'ephemeral_worktree', False)
                or getattr(args, 'audit_exec_seat', None) is not None
                or getattr(args, 'advisory_bridge_raw', None) is not None
                or getattr(args, 'write_set', None) is not None
                or getattr(args, 'work_workspace', None) is not None
                or getattr(args, 'expected_exec_profile', None) is not None
                or getattr(args, 'expected_exec_role', None) is not None):
            raise ValueError('conflicting_wave_manifest_flags')
        if wave_dry_run and (getattr(args, 'receipt', None) is not None or getattr(args, 'output', None) is not None):
            raise ValueError('conflicting_wave_dry_run_output_flags')
        return
    if wave_dry_run or wave_max_workers is not None:
        raise ValueError('wave_manifest_required')
    wt = bool(getattr(args, 'working_tree', False))
    wta = bool(getattr(args, 'working_tree_audit', False))
    adv = getattr(args, 'advisory_bridge_raw', None) is not None
    if (wt or adv) and (wta or getattr(args, 'plan_draft', False) or getattr(args, 'ephemeral_worktree', False)):
        raise ValueError('conflicting_working_tree_audit_flags')
    if wta and (getattr(args, 'plan_draft', False) or getattr(args, 'ephemeral_worktree', False)):
        raise ValueError('conflicting_working_tree_audit_flags')
    if wt or adv:
        seat = getattr(args, 'audit_exec_seat', None)
        if not isinstance(seat, str) or not seat.strip():
            raise ValueError('invalid_audit_seat_role')
    profile = getattr(args, 'expected_exec_profile', None)
    role = getattr(args, 'expected_exec_role', None)
    if profile is None and role is None:
        return
    if not isinstance(profile, str) or not isinstance(role, str):
        raise DispatchProfileError('invalid_execution_claim')
    if not profile or profile != profile.strip():
        raise DispatchProfileError('invalid_execution_claim')
    role_clean = role.strip()
    if role != role_clean or not role_clean or role_clean not in ROLE_RANK:
        raise DispatchProfileError('invalid_execution_claim')
    wp_id = getattr(args, 'wp_id', None)
    if not isinstance(wp_id, str) or not wp_id.strip():
        raise DispatchProfileError('invalid_execution_claim')
    exec_roles = str(getattr(args, 'exec_roles', 'auto') or '').strip().lower()
    if exec_roles != 'auto':
        raise DispatchProfileError('invalid_execution_claim')
    if bool(getattr(args, 'plan_draft', False)):
        raise DispatchProfileError('invalid_execution_claim')
    if getattr(args, 'audit_exec_seat', None) is not None:
        raise DispatchProfileError('invalid_execution_claim')
