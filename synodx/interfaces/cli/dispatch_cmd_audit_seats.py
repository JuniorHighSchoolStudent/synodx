"""Extracted submodule ``dispatch_cmd_audit_seats`` from ``dispatch_command.py``."""

import contextlib
import os
import uuid
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_ledger import read_valid_evidence
from synodx.runtime.evidence.capability_evidence_policy import (
    change_driven_reprobe_enabled,
    resolve_evidence_policy,
)
from synodx.policy.allocator.capability_discovery_allocator import (
    ADVISORY_ROLE_RE,
    is_audit_candidate_eligible,
)
from synodx.runtime.evidence.capability_evidence_tiers import (
    derive_tier,
    resolve_item_taxonomy_version,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError,
    compute_executor_fingerprint,
    match_executor_profile,
    resolve_executor_execution_style,
    resolve_executor_role_fit,
    resolve_sensitive_read_isolation,
    validate_executor_model_identity,
    validate_readonly_tool_access,
)
from synodx.orchestration.dispatch.dispatch_seats import build_selection_catalog, select_seats
from synodx.telemetry.gc import request_archive_compressor
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key
from synodx.policy.routing.user_selection_policy import (
    UNKNOWN_FAMILY_SENTINELS,
    VALID_AUDIT_CONTEXT_MODES,
    VALID_AUDIT_PURPOSES,
    apply_user_selection_policy,
    evaluate_pool_role_allowed,
)
from synodx.policy.config.model_selection_config_helper import (
    RoleModelBindingAmbiguousError,
    filter_role_bound_options,
)

from synodx.interfaces.cli.dispatch_cmd_receipt_quota import (
    _load_executors,
    _scan_project,
    _use_global_executor_fallbacks,
    _use_global_probe_fallbacks,
)
from synodx.interfaces.cli.dispatch_cmd_package_select import _advisory_policy_kwargs
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import (
    _audit_author_context,
    _audit_binding_matches,
    _audit_capability_policy,
    _audit_seat_deselected,
    _degraded_review_tier_allowed,
    _enforce_audit_readonly_preflight,
    _raise_unmediated_overflow_blocked,
    resolve_audit_seat_capability,
)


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
    req_excl = preset.get('require_readonly_fs_exclusive') is True
    req_sri = (req_excl or bool(preset.get('require_sensitive_read_isolation'))
               or bool(local_req.get('require_sensitive_read_isolation')))
    req_ro = (req_sri
              or preset.get('required_tool_access') == 'readonly_repo'
              or local_req.get('required_tool_access') == 'readonly_repo')
    merged['require_sensitive_read_isolation'] = req_sri
    if req_excl:
        merged['require_readonly_fs_exclusive'] = True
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


def _load_and_validate_audit_profile(root, args, fields, valid, now_ts, req_excl):
    ev_row = valid.get((fields['pool'], fields['model'], 'verified_readonly_invocation'))
    if not isinstance(ev_row, Mapping):
        if req_excl:
            _raise_unmediated_overflow_blocked('audit_readonly_evidence_missing')
        raise ValueError('audit_readonly_evidence_missing')
    ev_exp = ev_row.get('expires_at')
    if req_excl and (type(ev_exp) is not int or ev_exp <= now_ts):
        _raise_unmediated_overflow_blocked('audit_readonly_evidence_expired')
    executors = _load_executors(args, root, _use_global_executor_fallbacks(root))
    profile = match_executor_profile(executors, fields['pool'], fields['model'], mode='ask')
    if (profile is None or profile.get('declared_readonly') is not True
            or not isinstance(profile.get('modes'), (list, tuple))
            or 'ask' not in profile['modes']):
        if req_excl:
            _raise_unmediated_overflow_blocked('audit_executor_not_readonly')
        raise DispatchProfileError('audit_executor_not_readonly')
    try:
        validate_executor_model_identity(profile, fields['model'])
    except DispatchProfileError as exc:
        if req_excl and getattr(exc, 'code', None) == 'executor_resolved_model_mismatch':
            _raise_unmediated_overflow_blocked('executor_resolved_model_mismatch')
        raise
    return profile


def _audit_seat_and_profile(root, args, config_view, fields, now_ts):
    effective = config_view['effective']
    selection_policy = config_view.get('selection_policy') or {}
    seat_req = fields.get('_seat_req') or _audit_seat_requirement(args, effective, fields)
    fields.setdefault('_seat_req', seat_req)
    fields['_now_ts'] = now_ts
    req_excl = seat_req.get('require_readonly_fs_exclusive') is True
    author_ctx = fields.get('_author_ctx') or _audit_author_context(args)
    scan = _scan_project(root, effective, _use_global_probe_fallbacks(root))
    from synodx.storage.ledgers.store_project_capability_matrix import load_project_known_quota
    if not fields.get('pool') or not fields.get('model'):
        raise ValueError('audit_seat_unavailable')
    ident = fields['pool'], fields['model']
    if (fields['pool'] in getattr(args, '_failed_audit_pools', ())
            or load_project_known_quota(root).get(ident, {}).get('quota_exhausted') is True):
        raise ValueError('audit_seat_quota_exhausted')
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
    probed_version = resolve_item_taxonomy_version(catalog_profile, default=1)
    tier = derive_tier(
        fields['model'], model_tier_overrides=overrides,
        probed_tier=catalog_profile.get('capability_tier'),
        pool=fields['pool'], allow_prior=False,
        probed_taxonomy_version=probed_version)
    from synodx.policy.plan_review.plan_shortage import is_scoped_review_candidate_allowed, known_candidate_credit_multiplier
    from synodx.policy.plan_review.routine_review_scope_policy import allowed_tiers_for_seat
    scope_tiers, is_adv_role = getattr(args, '_effective_audit_role_min_tiers', None), bool(ADVISORY_ROLE_RE.fullmatch(fields['role']))
    tier_pol = 'legacy' if is_adv_role else getattr(args, '_scoped_tier_policy', 's2_only' if getattr(args, '_prevent_routine_s1_spillover', False) else 'legacy')
    allow_paid = True if is_adv_role else bool(getattr(args, '_scoped_allow_paid', True))
    if not is_adv_role and (tier_pol != 'legacy' or not allow_paid):
        from synodx.interfaces.cli.dispatch_cmd_holds import _load_public_prior
        seat_cost = known_candidate_credit_multiplier(catalog_profile, effective.get('model_credit_multipliers'), tier=tier, prior=_load_public_prior(root, config_view))
        if not is_scoped_review_candidate_allowed(tier, seat_cost, tier_policy=tier_pol, allow_paid=allow_paid):
            raise ValueError('paid_review_seat_disallowed' if (not allow_paid and seat_cost != 0.0) else 'routine_s1_spillover_blocked')
    allowed_scope_tiers = allowed_tiers_for_seat(fields['role'], scope_tiers, tier_policy=tier_pol) if isinstance(scope_tiers, Mapping) else ('tier_s1',)
    allow_degraded = (
        fields.get('_allow_degraded_review') is True
        or _degraded_review_tier_allowed(
            effective, fields['role'], tier,
            shortage_decision=getattr(args, '_shortage_decision', None),
            profile_id=encode_model_key(fields['pool'], fields['model']),
            policy_digest=config_view.get('effective_policy_digest'))
    )
    if tier not in allowed_scope_tiers and not allow_degraded:
        raise ValueError('audit_seat_tier_not_s1')
    fields['tier'] = tier
    family = catalog_profile.get('origin_family')
    if (not isinstance(family, str) or not family.strip()
            or family.strip() in UNKNOWN_FAMILY_SENTINELS):
        raise ValueError('audit_seat_family_unknown')
    _audit_check_family_origin(fields['role'], family, author_ctx)
    valid = read_valid_evidence(root, now_ts=now_ts)
    profile = _load_and_validate_audit_profile(root, args, fields, valid, now_ts, req_excl)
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


def _atomic_write_file_bytes(target: Path, data: bytes) -> None:
    from synodx.runtime.io_primitives import atomic_write_bytes
    atomic_write_bytes(target, data, prefix=f'.{target.name}.')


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


def _retry_context(args, fields, family, anchor, root, config_view):
    from synodx.orchestration.dispatch.working_tree_diff import compute_working_tree_anchor
    from synodx.interfaces.cli.dispatch_cmd_audit_telemetry import _audit_credit_multiplier

    failed = getattr(args, '_failed_audit_pools', None)
    ceiling = getattr(args, 'max_credit_multiplier', None)
    if not failed or not fields.get('pool') or not fields.get('model') or ceiling is None:
        raise ValueError('audit_retry_context_missing')
    if fields['pool'] in failed:
        raise ValueError('audit_retry_pool_repeated')
    if anchor and compute_working_tree_anchor(root, anchor['write_set']) != anchor:
        raise ValueError('working_tree_drifted')
    prior = getattr(args, '_audit_public_prior', None)
    cost = _audit_credit_multiplier(config_view['effective'], fields, prior)
    if cost is not None and cost > ceiling:
        raise ValueError('audit_retry_credit_exceeded')
