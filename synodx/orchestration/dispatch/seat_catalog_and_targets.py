"""Seat catalog, mode classification and capability target helpers."""

import time
from collections.abc import Mapping

from synodx.policy.allocator.capability_discovery_allocator import AUDIT_RANK, EXEC_RANK
from synodx.runtime.evidence.capability_evidence_policy import change_driven_reprobe_enabled
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION, derive_tier, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.orchestration.dispatch.dispatch_executor_profile import DispatchProfileError, compute_executor_fingerprint, compute_executor_fingerprint_pair, has_permission_boundary_marker, legacy_v1_fingerprint_compatible, match_executor_profile, resolve_entry_for_mode, resolve_executor_execution_style, resolve_executor_input_limits, resolve_executor_role_fit, resolve_sensitive_read_isolation, validate_executor_model_identity, validate_readonly_tool_access, validate_work_approval_mode
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key, lookup_active_cooldown
from synodx.policy.routing.user_selection_policy import UNKNOWN_FAMILY_SENTINELS, resolve_effective_family
from synodx.orchestration.dispatch.seat_selection_diagnostics import _READONLY, _WRITE


def _fallback_mode_profile_allowed(entry, mode: str) -> bool:
    if not callable(getattr(entry, 'get', None)):
        return False
    view = resolve_entry_for_mode(entry, mode)
    if view is None:
        return False
    if mode == 'work' and bool(view.get('declared_readonly')):
        return False
    if mode == 'ask' and view.get('declared_readonly') is not True:
        return False
    try:
        if mode == 'ask':
            validate_readonly_tool_access(entry)
        elif mode == 'work':
            validate_work_approval_mode(entry)
    except DispatchProfileError:
        return False
    return True


def _apply_occupancy_impl(base_kwargs: dict, *, claim_ctx) -> None:
    """Apply live pool occupancy and concurrency limits for the current claimed seat."""
    ctx = claim_ctx.get()
    if ctx is None:
        return
    orch, _sid, claim = ctx
    own_profile = claim.get('profile_id') or (claim.get('exec_profile') or {}).get('profile_id')
    own_pool = claim.get('backend_pool_id')
    lock = getattr(orch, '_lock', None)
    if lock is not None:
        with lock:
            busy, counts = orch._merged_in_flight()
    else:
        busy, counts = orch._merged_in_flight()
    busy_set = set(busy or ())
    if isinstance(own_profile, str):
        busy_set.discard(own_profile)
    base_kwargs['denylisted_profiles'] = frozenset(busy_set)

    adj_counts = dict(counts or {})
    if isinstance(own_pool, str) and own_pool in adj_counts:
        adj_counts[own_pool] = max(0, int(adj_counts[own_pool]) - 1)
    pool_ids = tuple(sorted(set(adj_counts.keys()) | ({own_pool} if isinstance(own_pool, str) else set())))
    now_ts = int(time.time())
    effective = orch.pool_tracker.effective_limits(
        pool_ids=pool_ids, now_ts=now_ts, active_in_flight=adj_counts
    )
    existing = base_kwargs.get('pool_concurrency_limits')
    if isinstance(existing, Mapping):
        merged = {}
        for pool_id, limit in existing.items():
            eff = effective.get(pool_id, limit)
            merged[pool_id] = min(limit, eff) if isinstance(limit, int) and isinstance(eff, int) else eff
        for pool_id, eff in effective.items():
            merged.setdefault(pool_id, eff)
        base_kwargs['pool_concurrency_limits'] = merged
    else:
        base_kwargs['pool_concurrency_limits'] = dict(effective)


def _extract_fingerprint_str(expected_fps, key) -> str | None:
    """Extract a live fingerprint string from str, mapping, or absent specs."""
    if not isinstance(expected_fps, Mapping):
        return None
    raw = expected_fps.get(key)
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, Mapping):
        fp = raw.get('fingerprint')
        if isinstance(fp, str):
            return fp.strip() or None
    return None


def _filter_cooldowns_impl(wanted, active_cooldowns, now_ts, expected_fps=None,
                           refresh_stale: bool = False, *, extract_fingerprint_str_fn=None) -> tuple[list, list]:
    """Split cooled-down models out of ``wanted`` using scoped cooldown lookup."""
    extract = extract_fingerprint_str_fn or _extract_fingerprint_str
    if not active_cooldowns:
        return wanted, []
    kept, cooldown_skipped = [], []
    for item in wanted:
        key = (item['pool'], item['model'], item['evidence_tier'])
        expected_fp = extract(expected_fps, key)
        info = lookup_active_cooldown(
            active_cooldowns, item['pool'], item['model'],
            evidence_tier=item.get('evidence_tier'), fingerprint=expected_fp)
        if not isinstance(info, Mapping):
            kept.append(item)
            continue
        quarantined = info.get('quarantined') is True
        if quarantined and not refresh_stale:
            cooldown_skipped.append({
                'pool': item['pool'], 'model': item['model'],
                'reason': (f"model_in_cooldown:{info.get('cooldown_reason') or 'quarantined'}"
                           ":quarantined"),
                'cooldown_until': None, 'remaining_sec': None,
                'quarantined': True})
            continue
        if quarantined and refresh_stale:
            kept.append(item)
            continue
        rem = int(info.get('remaining_sec') or 0)
        until = int(info.get('cooldown_until') or 0)
        if rem > 0 or until > now_ts:
            cooldown_skipped.append({
                'pool': item['pool'], 'model': item['model'],
                'reason': f"model_in_cooldown:{info.get('cooldown_reason') or 'timeout'}:{rem}s",
                'cooldown_until': info.get('cooldown_until'),
                'remaining_sec': rem})
        else:
            kept.append(item)
    return kept, cooldown_skipped


def _filter_cooldowns(wanted, active_cooldowns, now_ts, expected_fps=None,
                      refresh_stale: bool = False) -> tuple[list, list]:
    """Split cooled-down models out of ``wanted`` using scoped cooldown lookup."""
    return _filter_cooldowns_impl(
        wanted, active_cooldowns, now_ts, expected_fps=expected_fps,
        refresh_stale=refresh_stale,
        extract_fingerprint_str_fn=_extract_fingerprint_str)


def _expected_fingerprints(wanted, executors, evidence_policy) -> tuple[dict | None, set]:
    """Compute per-key capability fingerprints and identity conflicts fail-closed."""
    enabled, _ = change_driven_reprobe_enabled(evidence_policy)
    conflict_keys, fingerprints = set(), {}
    for item in wanted:
        key = (item['pool'], item['model'], item['evidence_tier'])
        mode = ('work' if item['evidence_tier'] == _WRITE
                else 'ask' if item['evidence_tier'] == _READONLY else None)
        entry = match_executor_profile(executors or (), item['pool'], item['model'], mode=mode)
        if entry is None:
            continue
        try:
            validate_executor_model_identity(entry, item['model'])
        except DispatchProfileError:
            conflict_keys.add(key)
            continue
        if not executors:
            continue
        has_boundary = has_permission_boundary_marker(entry, mode=mode)
        if not (enabled or has_boundary):
            continue
        fp, v1_fp = compute_executor_fingerprint_pair(entry, mode=mode)
        if fp:
            tool_access, sri = None, None
            if mode == 'ask':
                try:
                    tool_access = validate_readonly_tool_access(entry)
                    sri = resolve_sensitive_read_isolation(entry)
                except DispatchProfileError:
                    conflict_keys.add(key)
                    continue
            legacy_ok = legacy_v1_fingerprint_compatible(entry, mode=mode)
            if has_boundary:
                spec = {
                    'fingerprint': fp, 'require_present': True,
                    'boundary_enforced': True, 'legacy_v1_fingerprint': v1_fp,
                    'legacy_v1_allowed': legacy_ok,
                    'declared_tool_access': tool_access,
                    'declared_sensitive_isolation': sri,
                }
                if mode == 'ask' and tool_access == 'readonly_repo':
                    spec['required_tool_access'] = 'readonly_repo'
                    if sri == 'enforced':
                        spec['required_sensitive_isolation'] = 'enforced'
                fingerprints[key] = spec
            elif v1_fp and v1_fp != fp:
                fingerprints[key] = {
                    'fingerprint': fp, 'require_present': False,
                    'boundary_enforced': False, 'legacy_v1_fingerprint': v1_fp,
                    'legacy_v1_allowed': legacy_ok,
                }
            else:
                fingerprints[key] = fp
        elif enabled:
            fingerprints[key] = fp
    if not executors:
        return None, conflict_keys
    return (fingerprints if fingerprints else ({} if enabled else None)), conflict_keys


def build_selection_catalog(models) -> list[dict]:
    container_ver = (models.get('tier_taxonomy_version')
                     if isinstance(models, Mapping) else None)
    rows = models
    if isinstance(models, Mapping):
        rows = next((models[key] for key in ('models', 'candidates', 'profiles')
                     if key in models), list(models.values()))
    profiles = []
    for model in rows or ():
        if not isinstance(model, Mapping):
            continue
        pool = str(model.get('pool') or model.get('backend_pool_id') or model.get('runtime') or '').strip()
        model_id = str(model.get('model_id') or model.get('exact_model_id') or '').strip()
        if not pool or not model_id or model_id == pool:
            continue
        obs = obs_val.strip() if isinstance(obs_val := model.get('observed_model_id'), str) and obs_val.strip() else None
        df = df_val.strip() if isinstance(df_val := model.get('declared_family'), str) and df_val.strip() else None
        clean_df = df if df not in UNKNOWN_FAMILY_SENTINELS else None
        fam = resolve_effective_family(model)
        ver = resolve_item_taxonomy_version(model, container_ver, default=1)
        tier = normalize_capability_tier(model.get('capability_tier'), taxonomy_version=ver)
        profile_row = {
            'profile_id': encode_model_key(pool, model_id), 'runtime_id': str(model.get('runtime') or pool),
            'model_id': model_id, 'exact_model_id': model_id, 'backend_pool_id': pool,
            'origin_family': fam, 'declared_family': clean_df, 'observed_model_id': obs, 'model_source': model.get('model_source') or 'official',
            'capability_tier': tier,
            'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
            'available': model.get('available', True)}
        if isinstance(model.get('supported_efforts'), (list, tuple)):
            profile_row['supported_efforts'] = list(model['supported_efforts'])
        profiles.append(profile_row)
    return profiles

_selection_profiles = build_selection_catalog

def _classify_tier(profile, overrides, prior):
    """Prior may qualify exec tiers only; formal audit tiers need evidence."""
    model, pool = profile['model_id'], profile.get('backend_pool_id')
    probed = profile.get('capability_tier')
    base = derive_tier(model, model_tier_overrides=overrides, probed_tier=probed,
                       pool=pool, prior=None, allow_prior=False)
    if base is not None:
        return base
    candidate = derive_tier(model, model_tier_overrides=overrides, probed_tier=probed,
                            pool=pool, prior=prior, allow_prior=True)
    kind = 'exec' if candidate in EXEC_RANK else ('audit' if candidate in AUDIT_RANK else None)
    if kind is None:
        return None
    return derive_tier(model, model_tier_overrides=overrides, probed_tier=probed,
                       pool=pool, prior=prior, allow_prior=(kind != 'audit'))


def _ask_capability_metadata(entry) -> dict:
    """Resolve declared ask-mode capability metadata fail-closed."""
    if not isinstance(entry, Mapping):
        return {
            'declared_tool_access': 'not_applicable', 'declared_sri': 'not_applicable',
            'execution_style': 'unspecified', 'recommended_roles': [],
            'excluded_roles': [], 'has_ask_profile': False,
            'capability_config_error': None,
        }
    try:
        tool_access = validate_readonly_tool_access(entry)
        sri = resolve_sensitive_read_isolation(entry)
        style = resolve_executor_execution_style(entry, mode='ask')
        fit = resolve_executor_role_fit(entry, mode='ask')
        resolve_executor_input_limits(entry, mode='ask')
        return {
            'declared_tool_access': tool_access, 'declared_sri': sri,
            'execution_style': style,
            'recommended_roles': list(fit['recommended_roles']),
            'excluded_roles': list(fit['excluded_roles']), 'has_ask_profile': True,
            'capability_config_error': None,
        }
    except DispatchProfileError as error:
        reason = str(error).strip() or 'capability_config_invalid'
        return {
            'declared_tool_access': 'none', 'declared_sri': 'unverified_host_user',
            'execution_style': 'unspecified', 'recommended_roles': [],
            'excluded_roles': [], 'has_ask_profile': False,
            'capability_config_error': reason,
        }


def _declared_mode_profile(executors, pool, model, mode) -> dict | None:
    """Resolve a profile only when its real modes allow ``mode``.

    The cross-mode fallback inside ``match_executor_profile`` is not a
    permission grant: a work candidate needs an explicit work mode and must
    not be declared readonly; an ask candidate needs an explicit ask mode.
    """
    entry = match_executor_profile(executors, pool, model, mode=mode)
    if entry is None or not _fallback_mode_profile_allowed(entry, mode):
        return None
    return entry


def _audit_capability_entry(entry, executors, pool, model) -> dict:
    ask = _declared_mode_profile(executors, pool, model, 'ask')
    ask_fp = compute_executor_fingerprint(ask, mode='ask') if ask is not None else None
    return {**entry, **_ask_capability_metadata(ask), '_ask_profile': ask, '_ask_fingerprint': ask_fp}


def _evidence_capabilities(item, evidence, meta) -> tuple[str, str]:
    """Resolve ledger-evidenced tool access and SRI; declared potential never leaks."""
    declared_ta = meta.get('declared_tool_access')
    verified_ta = evidence.get('verified_tool_access')
    tool_access = ('readonly_repo' if declared_ta == 'readonly_repo'
                   and verified_ta == 'readonly_repo' else 'none')
    declared_sri = meta.get('declared_sri')
    verified_sri = evidence.get('verified_sensitive_read_isolation')
    if declared_sri == 'enforced' and verified_sri == 'enforced':
        return tool_access, 'enforced'
    if verified_sri in ('not_applicable', 'unverified_host_user'):
        return tool_access, verified_sri
    if verified_sri == 'enforced' and declared_sri != 'enforced':
        return tool_access, 'unverified_host_user'
    return tool_access, ('unverified_host_user' if declared_sri == 'enforced'
                         else 'not_applicable')


def _append_audit_or_skip_invalid(wanted, skipped, entry, executors, pool, model,
                                  note, tier) -> bool:
    item = _audit_capability_entry(entry, executors, pool, model)
    cap_err = item.get('capability_config_error')
    if cap_err:
        skipped.setdefault('capability_config_invalid', []).append({
            **note, 'tier': tier, 'family': entry['family'],
            'reason': f'capability_config_invalid:{cap_err}',
            'error': cap_err,
        })
        return False
    wanted.append({**item, 'kind': 'audit', 'evidence_tier': _READONLY})
    return True


def _classify_package_impl(selected, executors, overrides, prior, *,
                           purpose: str = 'work', mode_profile_allowed_fn=None) -> tuple[list, dict]:
    """Expand each profile into work/ask candidacies by its declared modes.

    A tier only governs capability matching and audit floors; it never gates
    work by a hard-coded S/E split. One model with two legal profiles yields
    two evidence keys so the probes stay independent.
    """
    allowed = mode_profile_allowed_fn or _fallback_mode_profile_allowed
    wanted, skipped = [], {'tier_unknown': [], 'family_unknown': [],
                           'model_unavailable': [], 'no_executor_profile': []}
    mode_specs = ((('ask', 'audit', _READONLY),)
                  if purpose == 'plan'
                  else (('work', 'exec', _WRITE), ('ask', 'audit', _READONLY)))
    for profile in selected:
        pool, model = profile['backend_pool_id'], profile['model_id']
        note = {'pool': pool, 'model': model}
        tier = _classify_tier(profile, overrides, prior)
        if tier is None:
            skipped['tier_unknown'].append({**note, 'probed_tier': profile.get('capability_tier')})
            continue
        if profile.get('origin_family') in (None, *UNKNOWN_FAMILY_SENTINELS):
            skipped['family_unknown'].append({**note, 'tier': tier})
            continue
        if profile.get('available') is not True:
            skipped['model_unavailable'].append({**note, 'tier': tier})
            continue
        entry = {'pool': pool, 'model': model, 'family': profile['origin_family'],
                 'tier': tier, 'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
                 'runtime_id': profile['runtime_id'],
                 'preferred_rank': profile.get('preferred_rank'),
                 'bound_roles': list(profile.get('bound_roles') or ()),
                 'observed_model_id': profile.get('observed_model_id'),
                 'declared_family': profile.get('declared_family')}
        for key in ('default_auto_call_disabled', 'explicit_pool_bound_roles'):
            if key in profile:
                entry[key] = profile[key]
        if isinstance(profile.get('supported_efforts'), (list, tuple)):
            entry['supported_efforts'] = list(profile['supported_efforts'])
        found = False
        for mode, kind, evidence_tier in mode_specs:
            entry_profile = match_executor_profile(executors, pool, model, mode=mode)
            if entry_profile is not None and allowed(entry_profile, mode):
                if kind == 'audit':
                    _append_audit_or_skip_invalid(
                        wanted, skipped, entry, executors, pool, model, note, tier)
                else:
                    wanted.append({**entry, 'kind': kind, 'evidence_tier': evidence_tier})
                found = True
        if not found:
            skipped['no_executor_profile'].append({**note, 'tier': tier})
    return wanted, skipped


def _classify(selected, executors, overrides, prior=None) -> tuple[list, dict]:
    """Split profiles using the same declared-mode expansion as package calls."""
    return _classify_package_impl(selected, executors, overrides, prior, purpose='work')


def _classify_package(selected, executors, overrides, prior, *,
                      purpose: str = 'work') -> tuple[list, dict]:
    return _classify_package_impl(
        selected, executors, overrides, prior, purpose=purpose)
