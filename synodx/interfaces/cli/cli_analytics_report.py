"""Layer 6: analytics 参数校验、切片映射与报表/汇总子命令。"""

import sys

from synodx.storage.analytics.dispatch_analytics import build_execution_cost_report, build_pareto_calibration_report, build_shadow_replay_report, format_analytics_text, format_execution_cost_report_markdown, format_pareto_markdown, format_shadow_replay_markdown, resolve_telemetry_project_id, summarize_dispatch_analytics
from synodx.interfaces.cli.cli_analytics_bootstrap import _analytics_bootstrap_ingest, _analytics_bootstrap_summary, _analytics_eval_holdout, _analytics_l2_rollback, _analytics_l2_trial, _analytics_lessons
from synodx.interfaces.cli.cli_json_and_parsers import _emit_json


def _analytics_validate_args(args):
    days = getattr(args, 'days', None)
    since_ts = getattr(args, 'since_ts', None)
    error_code = message = None
    if days is not None and days < 0:
        error_code, message = 'invalid_days', '--days must be >= 0'
    elif since_ts is not None and since_ts < 0:
        error_code, message = 'invalid_since_ts', '--since-ts must be >= 0'
    if error_code is None:
        return 0
    payload = {'ok': False, 'status': 'error',
               'error_code': error_code, 'error': message}
    if (getattr(args, 'as_json', False) or getattr(args, 'format', None) == 'json'
            or getattr(args, 'output', None) is not None):
        _emit_json(payload, args.output)
    else:
        print(f'{error_code}: {message}')
    return 2


def _analytics_project_id(args):
    if getattr(args, 'all_projects', False):
        return None
    return resolve_telemetry_project_id(args.project_root)


def _analytics_slice_map(args):
    if not getattr(args, 'slice_id', None):
        return None
    project_id = _analytics_project_id(args)
    if not project_id:
        return {}
    from synodx.telemetry.trace import trace_lane_registry
    return trace_lane_registry.build_verified_dispatch_slice_map(
        args.project_root, project_id)


def _analytics_report(args):
    error_code = _analytics_validate_args(args)
    if error_code:
        return error_code
    slice_map = _analytics_slice_map(args)
    report = build_execution_cost_report(
        args.project_root, since_ts=args.since_ts, slice_id=args.slice_id,
        window_days=args.days, project_id=_analytics_project_id(args),
        dispatch_slice_map=slice_map)
    if args.as_json or args.format == 'json':
        _emit_json(report, args.output)
    else:
        text = format_execution_cost_report_markdown(report)
        if args.output is not None:
            args.output.write_text(text, encoding='utf-8')
        else:
            sys.stdout.write(text)
    return 0


def _analytics_mode_conflict(args):
    if not (getattr(args, 'pareto', False)
            or getattr(args, 'shadow_replay', False)):
        return None
    active = sum(1 for name in (
        'report', 'pareto', 'shadow_replay', 'bootstrap_summary',
        'lessons', 'bootstrap_ingest') if getattr(args, name, False))
    active += sum(1 for name in (
        'eval_holdout', 'l2_trial', 'l2_rollback')
        if getattr(args, name, None) is not None)
    if active > 1:
        return 'conflicting_analytics_modes'
    if (getattr(args, 'as_json', False)
            and getattr(args, 'format', None) in ('text', 'md', 'markdown')):
        return 'conflicting_format_options'
    return None


def _analytics_reject_mode(args, error_code):
    message = {
        'conflicting_analytics_modes': 'analytics modes are mutually exclusive',
        'conflicting_format_options': '--json conflicts with --format text/md/markdown',
    }[error_code]
    payload = {'ok': False, 'status': 'error',
               'error_code': error_code, 'error': message}
    if (getattr(args, 'as_json', False)
            or getattr(args, 'format', None) == 'json'):
        _emit_json(payload)
    else:
        print(f'{error_code}: {message}')
    return 2


def _emit_analytics_payload(args, payload, markdown_formatter):
    if getattr(args, 'as_json', False) or getattr(args, 'format', None) == 'json':
        _emit_json(payload, args.output)
        return
    text = markdown_formatter(payload)
    if args.output is not None:
        args.output.write_text(text, encoding='utf-8')
    else:
        sys.stdout.write(text)


def _analytics_pareto(args):
    report = build_pareto_calibration_report(
        args.project_root, since_ts=args.since_ts, slice_id=args.slice_id,
        window_days=args.days, project_id=_analytics_project_id(args),
        dispatch_slice_map=_analytics_slice_map(args),
        now_ts=getattr(args, 'now_ts', None))
    _emit_analytics_payload(args, report, format_pareto_markdown)
    return 0


def _analytics_shadow_replay(args):
    report = build_shadow_replay_report(
        args.project_root, since_ts=args.since_ts, slice_id=args.slice_id,
        window_days=args.days, project_id=_analytics_project_id(args),
        dispatch_slice_map=_analytics_slice_map(args),
        now_ts=getattr(args, 'now_ts', None))
    _emit_analytics_payload(args, report, format_shadow_replay_markdown)
    return 0


def _analytics(args):
    error_code = _analytics_validate_args(args)
    if error_code:
        return error_code
    conflict = _analytics_mode_conflict(args)
    if conflict is not None:
        return _analytics_reject_mode(args, conflict)
    if getattr(args, 'pareto', False):
        return _analytics_pareto(args)
    if getattr(args, 'shadow_replay', False):
        return _analytics_shadow_replay(args)
    if getattr(args, 'report', False):
        return _analytics_report(args)
    if getattr(args, 'bootstrap_summary', False):
        return _analytics_bootstrap_summary(args)
    if getattr(args, 'lessons', False):
        return _analytics_lessons(args)
    if getattr(args, 'bootstrap_ingest', False):
        return _analytics_bootstrap_ingest(args)
    if getattr(args, 'eval_holdout', None) is not None:
        return _analytics_eval_holdout(args)
    if getattr(args, 'l2_trial', None) is not None:
        return _analytics_l2_trial(args)
    if getattr(args, 'l2_rollback', None) is not None:
        return _analytics_l2_rollback(args)
    from synodx.storage.ledgers.store_project_capability_matrix import load_project_active_cooldowns
    slice_map = _analytics_slice_map(args)
    payload = summarize_dispatch_analytics(
        args.project_root, window_days=args.days, since_ts=args.since_ts,
        slice_id=args.slice_id, project_id=_analytics_project_id(args),
        dispatch_slice_map=slice_map)
    cooldowns = {}
    try:
        cooldowns = load_project_active_cooldowns(args.project_root)
    except Exception:
        cooldowns = {}
    payload['active_cooldowns'] = list(cooldowns.values())
    if args.as_json or args.output is not None:
        _emit_json(payload, args.output)
    else:
        text = format_analytics_text(payload)
        if cooldowns:
            text += f'\nActive Cooldowns: {len(cooldowns)}'
        print(text)
    return 0
