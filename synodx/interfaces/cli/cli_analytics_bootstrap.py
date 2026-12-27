"""Layer 6: analytics 自举账本、离线评估与 L2 试用子命令处理器。"""

from pathlib import Path

from synodx.interfaces.cli.cli_json_and_parsers import _emit_json, _json_text, _read_json


def _analytics_bootstrap_emit(args, payload, text):
    if args.as_json or args.format == 'json' or args.output is not None:
        _emit_json(payload, args.output)
    else:
        print(text)
    return 0


def _analytics_bootstrap_error(args, code, message=None):
    payload = {
        'ok': False,
        'status': 'error',
        'error_code': code,
        'error': message or code,
    }
    if code == 'bootstrap_ledger_corrupt':
        payload.update(status='ledger_corrupt', ledger_corrupt=True)
    if args.as_json or args.format == 'json' or args.output is not None:
        _emit_json(payload, args.output)
    else:
        print(f'bootstrap error [{code}]: {message or code}')
    return 2


def _analytics_bootstrap_summary(args):
    from synodx.telemetry.bootstrap.bootstrap_optimization_engine import build_hub_bootstrap_job_descriptor
    from synodx.storage.ledgers.store_bootstrap_lessons import BootstrapLedgerCorruptError, get_bootstrap_summary
    try:
        summary = get_bootstrap_summary(args.project_root)
        hub_job = build_hub_bootstrap_job_descriptor(args.project_root)
    except BootstrapLedgerCorruptError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'bootstrap_ledger_corrupt'), str(error))
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', None) or 'bootstrap_summary_failed',
            str(error))
    payload = {
        'ok': True,
        'schema': 'bootstrap-eval-status/1',
        'status': 'ok',
        'ledger_corrupt': False,
        'summary': summary,
        'hub_job': hub_job,
    }
    text = (
        "bootstrap: observations={observations} lessons={lessons} "
        "holdout_evals={evals} pending_evidence={pending} row_should_run={run}"
    ).format(
        observations=summary.get('observation_count', 0),
        lessons=summary.get('lesson_total', 0),
        evals=summary.get('holdout_eval_count', 0),
        pending=summary.get('has_pending_evidence'),
        run=hub_job.get('should_run'),
    )
    return _analytics_bootstrap_emit(args, payload, text)


def _analytics_lessons(args):
    from synodx.storage.ledgers.store_bootstrap_lessons import BootstrapLedgerCorruptError, list_lessons
    try:
        lessons = [
            {**lesson, 'citation_only': True}
            for lesson in list_lessons(args.project_root)
            if isinstance(lesson, dict)
        ]
    except BootstrapLedgerCorruptError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'bootstrap_ledger_corrupt'), str(error))
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', None) or 'bootstrap_lessons_failed',
            str(error))
    payload = {'ok': True, 'lesson_count': len(lessons), 'lessons': lessons}
    lines = [
        "{0} [{1}] citation_only=true".format(
            lesson.get('lesson_id'), lesson.get('state'))
        for lesson in lessons
    ]
    text = "bootstrap lessons: {0}".format('; '.join(lines) if lines else 'none')
    return _analytics_bootstrap_emit(args, payload, text)


def _analytics_bootstrap_ingest(args):
    from synodx.telemetry.bootstrap.bootstrap_optimization_engine import ingest_runtime_observations
    from synodx.storage.ledgers.store_bootstrap_lessons import BootstrapLedgerCorruptError
    try:
        result = ingest_runtime_observations(args.project_root)
    except BootstrapLedgerCorruptError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'bootstrap_ledger_corrupt'), str(error))
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', None) or 'bootstrap_ingest_failed',
            str(error))
    payload = {'ok': True, **result}
    text = (
        "bootstrap ingest: added={added} skipped={skipped} total={total} "
        "ingested_digest={ingested} consumed_digest={consumed}"
    ).format(
        added=result.get('added', 0),
        skipped=result.get('skipped_duplicates', 0),
        total=result.get('total_observations', 0),
        ingested=result.get('ingested_evidence_digest'),
        consumed=result.get('consumed_evidence_digest'),
    )
    return _analytics_bootstrap_emit(args, payload, text)


def _analytics_eval_options(spec, spec_path):
    from synodx.policy.lifecycle.bootstrap_eval_policy import BootstrapPolicyError
    fields = (
        'lesson_id', 'improver_receipt_path', 'candidate_artifact_path',
        'evaluator_receipt_path', 'holdout_artifact_path', 'result_artifact_path',
    )
    for field in fields:
        value = spec.get(field)
        if not isinstance(value, str) or not value.strip():
            raise BootstrapPolicyError(f'invalid_{field}')
    ratio = spec.get('max_effective_cost_ratio', 1.0)
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        raise BootstrapPolicyError('invalid_max_effective_cost_ratio')
    promote = spec.get('promote_lesson', True)
    if not isinstance(promote, bool):
        raise BootstrapPolicyError('invalid_promote_lesson')

    def resolve(value):
        path = Path(value)
        return path if path.is_absolute() else (spec_path.parent / path)

    return {
        'lesson_id': spec['lesson_id'].strip(),
        'improver_receipt_path': resolve(spec['improver_receipt_path']),
        'candidate_artifact_path': resolve(spec['candidate_artifact_path']),
        'evaluator_receipt_path': resolve(spec['evaluator_receipt_path']),
        'holdout_artifact_path': resolve(spec['holdout_artifact_path']),
        'result_artifact_path': resolve(spec['result_artifact_path']),
        'max_effective_cost_ratio': float(ratio),
        'promote_lesson': promote,
    }


def _analytics_eval_holdout(args):
    from synodx.policy.lifecycle.bootstrap_eval_policy import BootstrapPolicyError
    from synodx.telemetry.bootstrap.bootstrap_optimization_engine import run_offline_holdout_eval
    from synodx.storage.ledgers.store_bootstrap_lessons import BootstrapLedgerCorruptError
    try:
        spec = _read_json(args.eval_holdout)
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, 'invalid_eval_holdout_spec', str(error))
    if not isinstance(spec, dict):
        return _analytics_bootstrap_error(args, 'invalid_eval_holdout_spec')
    try:
        options = _analytics_eval_options(spec, args.eval_holdout)
        result = run_offline_holdout_eval(args.project_root, **options)
    except BootstrapLedgerCorruptError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'bootstrap_ledger_corrupt'), str(error))
    except BootstrapPolicyError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'eval_holdout_failed'), str(error))
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', None) or 'eval_holdout_failed',
            str(error))
    if result.get('promoted') is True and result.get('lesson_state') is None:
        payload = {'ok': False, **result, 'error_code': 'lesson_not_found'}
        return _analytics_eval_failure(args, payload)
    payload = {'ok': True, **result}
    if result.get('promoted') is not True:
        payload['ok'] = False
        payload['error_code'] = result.get('reason') or 'holdout_not_promoted'
    if payload['ok'] is not True:
        return _analytics_eval_failure(args, payload)
    text = (
        "holdout eval: lesson={lesson} promoted={promoted} reason={reason} "
        "lesson_state={state} cost_comparison={comparison}"
    ).format(
        lesson=result.get('lesson_id'),
        promoted=result.get('promoted'),
        reason=result.get('reason'),
        state=result.get('lesson_state'),
        comparison=result.get('cost_comparison'),
    )
    return _analytics_bootstrap_emit(args, payload, text)


def _analytics_eval_failure(args, payload):
    if args.as_json or args.format == 'json' or args.output is not None:
        _emit_json(payload, args.output)
    else:
        print("holdout eval blocked [{0}] for lesson {1}".format(
            payload.get('error_code'), payload.get('lesson_id')))
    return 2


def _analytics_l2_trial(args):
    from synodx.policy.lifecycle.bootstrap_eval_policy import BootstrapPolicyError
    from synodx.storage.ledgers.store_bootstrap_lessons import BootstrapLedgerCorruptError, start_l2_trial
    try:
        spec = _read_json(args.l2_trial)
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, 'invalid_l2_trial_spec', str(error))
    if not isinstance(spec, dict):
        return _analytics_bootstrap_error(args, 'invalid_l2_trial_spec')
    try:
        trial = start_l2_trial(args.project_root, spec)
    except BootstrapLedgerCorruptError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'bootstrap_ledger_corrupt'), str(error))
    except BootstrapPolicyError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'invalid_l2_trial_spec'), str(error))
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', None) or 'l2_trial_failed', str(error))
    payload = {'ok': True, 'trial': trial}
    text = "l2 trial started: trial_id={0} status={1}".format(
        trial.get('trial_id'), trial.get('status'))
    return _analytics_bootstrap_emit(args, payload, text)


def _analytics_l2_rollback(args):
    from synodx.policy.lifecycle.bootstrap_eval_policy import BootstrapPolicyError
    from synodx.storage.ledgers.store_bootstrap_lessons import BootstrapLedgerCorruptError, stop_or_rollback_l2_trial
    trial_id = args.l2_rollback
    if not isinstance(trial_id, str) or not trial_id.strip():
        return _analytics_bootstrap_error(args, 'invalid_trial_id')
    try:
        result = stop_or_rollback_l2_trial(
            args.project_root, trial_id=trial_id.strip(),
            reason=args.reason or 'manual_cli_rollback', rollback=True)
    except BootstrapLedgerCorruptError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'bootstrap_ledger_corrupt'), str(error))
    except BootstrapPolicyError as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', 'l2_rollback_failed'), str(error))
    except (OSError, ValueError) as error:
        return _analytics_bootstrap_error(
            args, getattr(error, 'code', None) or 'l2_rollback_failed',
            str(error))
    payload = {'ok': True, **result}
    text = "l2 rollback: trial_id={0} status={1} baseline_snapshot={2}".format(
        result.get('trial_id'), result.get('status'), _json_text(
            result.get('baseline_snapshot')))
    return _analytics_bootstrap_emit(args, payload, text)
