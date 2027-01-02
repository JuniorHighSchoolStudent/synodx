"""Extracted submodule ``dispatch_cmd_audit_telemetry`` from ``dispatch_command.py``."""

import hashlib
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.runtime.evidence.capability_evidence_tiers import (
    ALL_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
    derive_tier,
    normalize_capability_tier,
    pool_gate_allows,
)
from synodx.policy.routing.cost_routing_policy import resolve_config_credit
from synodx.storage.analytics.analytics_task_cost import extract_review_task_context
from synodx.storage.analytics.dispatch_analytics import (
    record_dispatch_telemetry,
    resolve_telemetry_project_id,
)
from synodx.orchestration.dispatch.dispatch_prompt import dump_json_bytes
from synodx.orchestration.dispatch.dispatch_seats import build_selection_catalog
from synodx.storage.ledgers.store_cost_quota_ledger import load_cost_quota_policy_file
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key
from synodx.policy.routing.user_selection_policy import (
    UNKNOWN_FAMILY_SENTINELS,
    evaluate_pool_role_allowed,
)

from synodx.interfaces.cli.dispatch_cmd_constants import _RECEIPT_SCHEMA, _relative_path
from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _maybe_record_quota,
    _scan_project,
    _use_global_probe_fallbacks,
)
from synodx.interfaces.cli.dispatch_cmd_holds import (
    _freeze_pricing_context,
    _load_public_prior,
    _policy_global_dir,
)
from synodx.interfaces.cli.dispatch_cmd_plan_binding import (
    _resolve_approved_plan_binding,
    _resolve_dispatch_semantic_titles,
)
from synodx.interfaces.cli.dispatch_cmd_audit_seats import (
    _atomic_write_file_bytes,
    _publish_with_archive_lock,
)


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


def _audit_resolved_tier(effective, fields) -> str:
    """Prefer a canonical seat tier, then a trusted override, else tier_s1."""
    raw_tier = fields.get('tier') if isinstance(fields, Mapping) else None
    if isinstance(raw_tier, str) and raw_tier.strip():
        normalized = normalize_capability_tier(
            raw_tier.strip(), taxonomy_version=CURRENT_TIER_TAXONOMY_VERSION)
        if normalized in ALL_TIERS:
            return normalized
    overrides = effective.get('model_tier_overrides') if isinstance(effective, Mapping) else None
    model = fields.get('model') if isinstance(fields, Mapping) else None
    if isinstance(overrides, Mapping) and isinstance(model, str) and model.strip():
        try:
            derived = derive_tier(
                model, model_tier_overrides=overrides,
                pool=fields.get('pool'), allow_prior=False)
        except (TypeError, ValueError):
            derived = None
        if derived in ALL_TIERS:
            return derived
    return 'tier_s1'


def _audit_credit_resolution(effective, fields, prior=None) -> tuple[float | None, str | None]:
    multipliers = effective.get('model_credit_multipliers') if isinstance(effective, Mapping) else None
    resolved_tier = _audit_resolved_tier(effective, fields)
    return resolve_config_credit(
        multipliers, fields['model'], resolved_tier, pool=fields['pool'], prior=prior)


def _telemetry_cost_balance_mode(config_view) -> str | None:
    if not isinstance(config_view, Mapping):
        return None
    for key in ('selection_policy', 'effective'):
        section = config_view.get(key)
        if not isinstance(section, Mapping):
            continue
        mode = section.get('cost_balance_mode')
        if isinstance(mode, str) and mode.strip():
            return mode.strip()
    return None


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
    effective = config_view.get('effective') if isinstance(config_view, Mapping) else None
    task_id, stage_id = extract_review_task_context(args, root=root, plan_id=plan_id)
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
        slice_title=titles.get("slice_title"),
        review_scope=getattr(args, 'review_scope', None),
        cost_balance_mode=_telemetry_cost_balance_mode(config_view),
        task_id=task_id, stage_id=stage_id,
        tier=_audit_resolved_tier(effective, fields))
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
