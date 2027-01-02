"""Layer 6: CLI JSON 编解码与产品子命令解析器注册。"""

import argparse
import json
from pathlib import Path

from synodx.interfaces.cli.cli_docs_commands import register_docs_subcommand
from synodx.interfaces.cli.cli_gc_commands import register_gc_subcommand
from synodx.interfaces.cli.cli_import_commands import register_import_subcommand
from synodx.interfaces.cli.cli_inbox_commands import register_inbox_subcommand
from synodx.interfaces.cli.cli_lookback_commands import register_lookback_subcommand
from synodx.interfaces.cli.cli_mobile_commands import register_mobile_subcommands
from synodx.interfaces.cli.cli_plan_review_commands import register_plan_review_subcommand
from synodx.interfaces.cli.cli_pool_gate_commands import add_pool_gate_cli_args, register_pool_gate_subcommand
from synodx.interfaces.cli.cli_product_extensions import register_extension_subcommands
from synodx.interfaces.cli.cli_session_commands import register_session_subcommand
from synodx.interfaces.cli.dispatch_command import register_dispatch_subcommand


def _read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))
def _json_default(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')
def _json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=_json_default)
def _emit_json(value, output=None):
    text = _json_text(value)
    if output is not None:
        output.write_text(text + '\n', encoding='utf-8')
    else:
        print(text)
def _roles(value):
    return tuple(part.strip() for part in value.split(',') if part.strip())

def _register_selection(command, exec_roles, audit_roles='REVIEW-SPEC,REVIEW-QUALITY,SUP'):
    command.add_argument('--exec-roles', default=exec_roles)
    command.add_argument('--audit-roles', default=audit_roles)
    command.add_argument('--now-ts', type=int, default=None)
    command.add_argument('--pool-limits', type=Path)
    command.add_argument('--pool-weights', type=Path)
    command.add_argument('--selection-policy', type=Path)
    command.add_argument('--output', type=Path)
    add_pool_gate_cli_args(command)


def _register_discover(commands):
    command = commands.add_parser('discover')
    _register_selection(command, 'EXEC-E1')
    command.add_argument('--spec', type=Path, required=True)
    command.add_argument('--ttl-seconds', type=int, default=3600)
    command.add_argument('--policy-digest', default='policy-v1')

def _register_allocate(commands):
    command = commands.add_parser('allocate')
    _register_selection(command, 'EXEC-E1,EXEC-E2', audit_roles=None)
    command.add_argument('--candidates', type=Path, required=True)
    command.add_argument('--max-credit-multiplier', type=float, default=0.85)
    command.add_argument('--prior-pool-usage', type=Path)
    command.add_argument('--prior-tainted', default='')
    command.add_argument('--project-root', type=Path, default=Path('.'))

def _register_status(commands):
    command = commands.add_parser('project-status')
    command.add_argument('--input', type=Path, default=None)
    command.add_argument('--sync', action='store_true',
                         help='sync project capability matrix before reporting live self-host status')
    command.add_argument('--project-root', '--root', dest='project_root', default=None)
    command.add_argument('--format', choices=('json', 'markdown', 'both'), default='json')
    command.add_argument('--output-json', type=Path)
    command.add_argument('--output-md', type=Path)

def _register_watched(commands):
    command = commands.add_parser('watched-exec')
    command.add_argument('--idle-timeout', type=float, default=60.0)
    command.add_argument('--wall-timeout', type=float, default=300.0)
    command.add_argument('--liveness-mode', default='stdout_stream',
                         choices=('stdout_stream', 'process_activity', 'wall_only'))
    command.add_argument('--cwd', type=Path)
    command.add_argument('--no-scratch-cwd', action='store_true')
    command.add_argument('--protected-path', action='append', type=Path, default=[])
    command.add_argument('--completion-artifact', type=Path)
    command.add_argument('--backend-pool', default=None)
    add_pool_gate_cli_args(command, include_selection_policy=True)
    command.add_argument('cmd', nargs=argparse.REMAINDER)


def _register_analytics(commands):
    command = commands.add_parser('analytics')
    command.add_argument('--project-root', type=Path, default=Path('.'))
    command.add_argument('--days', type=int, default=30)
    command.add_argument('--json', action='store_true', dest='as_json')
    command.add_argument('--output', type=Path, default=None)
    command.add_argument('--report', action='store_true')
    command.add_argument('--pareto', action='store_true')
    command.add_argument('--shadow-replay', action='store_true', dest='shadow_replay')
    command.add_argument('--full-replay', action='store_true', dest='full_replay')
    command.add_argument('--calibrate', action='store_true')
    command.add_argument('--session-dry-run', action='store_true', dest='session_dry_run',
                         help='read-only dry-run statistical replay over historical host sessions and project ledgers')
    command.add_argument('--sources', default=None,
                         help='comma-separated session sources for --session-dry-run (codex,antigravity,claude-code)')
    command.add_argument('--home-dir', type=Path, default=None,
                         help='optional override home directory containing historical host session logs')
    command.add_argument('--include-all-workspaces', action='store_true',
                         help='include historical sessions across all local workspaces instead of filtering by --project-root')
    command.add_argument('--candidates', type=Path, default=None)
    command.add_argument('--now-ts', type=int, default=None)
    command.add_argument('--since-ts', type=int, default=None)
    command.add_argument('--slice-id', default=None)
    command.add_argument('--task-id', default=None)
    command.add_argument('--format', choices=('text', 'md', 'markdown', 'json'),
                         default=None)
    command.add_argument('--bootstrap-summary', action='store_true')
    command.add_argument('--lessons', action='store_true')
    command.add_argument('--bootstrap-ingest', action='store_true')
    command.add_argument('--eval-holdout', type=Path, default=None)
    command.add_argument('--l2-trial', type=Path, default=None)
    command.add_argument('--l2-rollback', default=None)
    command.add_argument('--reason', default='')
    command.add_argument('--trace-audit', action='store_true', dest='trace_audit')
    command.add_argument('--trace-diff', action='store_true', dest='trace_diff')
    command.add_argument('--trace-fleet', action='store_true', dest='trace_fleet')
    command.add_argument('--trace-file', type=Path, default=None, dest='trace_file')
    command.add_argument('--baseline', type=Path, default=None)
    command.add_argument('--candidate', type=Path, default=None)
    command.add_argument('--diff-mode', choices=('exact_replay', 'cross_version'), default='cross_version', dest='diff_mode')
    command.add_argument('--golden-id', default=None, dest='golden_id')
    command.add_argument('--replay-mode', choices=('no_subprocess_isolated_fs', 'hermetic_local_git'), default='no_subprocess_isolated_fs', dest='replay_mode')


def _register_patch_apply_exec(commands):
    command = commands.add_parser('patch-apply-exec')
    command.add_argument('--workspace', type=Path, default=Path('.'))
    command.add_argument('--prompt-file', type=Path, default=None)
    command.add_argument('--stdin', action='store_true')
    command.add_argument('--context-file', action='append', default=[])
    command.add_argument('--allow-path', action='append', default=[])
    command.add_argument('--verify-cmd', default=None)
    command.add_argument('--commit', action='store_true')
    command.add_argument('--commit-message', default=None)
    command.add_argument('--max-retries', type=int, default=1)
    command.add_argument('--timeout-sec', type=int)
    command.add_argument('--json', action='store_true')
    command.add_argument('backend_command', nargs=argparse.REMAINDER)


def _register_acp_exec(commands):
    command = commands.add_parser('acp-exec')
    command.add_argument('--workspace', type=Path, default=Path('.'))
    command.add_argument('--probe-models', action='store_true')
    command.add_argument('--prompt-file', type=Path, default=None)
    command.add_argument('--stdin', action='store_true')
    command.add_argument('--model', default=None)
    command.add_argument('--effort', default=None)
    command.add_argument('--session-mode', default=None)
    command.add_argument('--permission-policy', default='deny_all',
                         choices=('deny_all', 'allow_readonly', 'allow_all'))
    command.add_argument('--session-meta-json', default=None)
    command.add_argument('--models-method', default=None)
    command.add_argument('--session-info-method', default=None)
    command.add_argument('--usage-method', default=None)
    command.add_argument('--permission-log-filter', default=None)
    command.add_argument('--unset-env', action='append', default=[])
    command.add_argument('--env', action='append', default=[])
    command.add_argument('--idle-timeout', type=float, default=120.0)
    command.add_argument('--wall-timeout', type=float, default=480.0)
    command.add_argument('--command-timeout', type=float, default=30.0)
    command.add_argument('--capacity-retries', type=int, default=1)
    command.add_argument('--capacity-backoff-sec', type=float, default=5.0)
    command.add_argument(
        '--max-readonly-tool-calls', type=int, default=None,
        help='max client-mediated readonly tool calls (enforced only under --permission-policy allow_readonly; allow_all/deny_all report unconfigured)',
    )
    command.add_argument(
        '--max-readonly-return-bytes', type=int, default=None,
        help='max client fs/read_text_file UTF-8 return bytes (enforced only under --permission-policy allow_readonly; allow_all/deny_all report unconfigured)',
    )
    command.add_argument('--heartbeat-stderr', action='store_true')
    command.add_argument('backend_command', nargs=argparse.REMAINDER)


def _register_audit_wave(commands):
    command = commands.add_parser('audit-wave')
    command.add_argument('--spec', type=Path, required=True)
    command.add_argument('--project-root', type=Path, default=None)
    command.add_argument('--output', type=Path, default=None)


def register_product_subcommands(commands):
    _register_analytics(commands)
    _register_patch_apply_exec(commands)
    _register_acp_exec(commands)
    _register_discover(commands)
    _register_allocate(commands)
    register_pool_gate_subcommand(commands)
    _register_status(commands)
    _register_watched(commands)
    register_docs_subcommand(commands)
    register_gc_subcommand(commands)
    register_import_subcommand(commands)
    register_inbox_subcommand(commands)
    register_session_subcommand(commands)
    register_plan_review_subcommand(commands)
    register_extension_subcommands(commands)
    register_mobile_subcommands(commands)
    register_dispatch_subcommand(commands)
    register_lookback_subcommand(commands)
    _register_audit_wave(commands)
