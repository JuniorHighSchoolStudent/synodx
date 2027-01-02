"""Extracted submodule ``dispatch_cmd_audit_preflight`` from ``dispatch_command.py``."""

import threading
from collections.abc import Mapping
from pathlib import Path
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION,
    normalize_capability_tier,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    DispatchProfileError, capture_git_workspace_snapshot, compute_executor_fingerprint_pair,
    legacy_v1_fingerprint_compatible, resolve_readonly_fs_mediation,
    resolve_sensitive_read_isolation, validate_readonly_tool_access,
)
from synodx.policy.config.layered_config_manager import shortage_advisory_allowed
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key
from synodx.policy.routing.user_selection_policy import resolve_audit_capability_requirement
from synodx.policy.config.model_selection_config_helper import (
    _role_binding_matches,
    parse_role_binding_target,
)

from synodx.orchestration.dispatch.working_tree_audit import (
    compute_working_tree_anchor,
)
from synodx.interfaces.cli.dispatch_cmd_package_select import (
    _DEFAULT_DEGRADED_FALLBACK_TIERS,
    _normalized_degraded_fallback_tiers,
)
from synodx.interfaces.cli.dispatch_cmd_dispatch_loop_ext import (
    _audit_author_receipts,
    _normalize_audit_families,
)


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
    from synodx.policy.routing.user_selection_policy import normalize_audit_capability_policy
    raw = effective.get('audit_capability_policy') if isinstance(effective, Mapping) else None
    return normalize_audit_capability_policy(raw)


class _OverflowBudget:
    """Thread-safe wave-scoped overflow reroute quota (shared across deep copies)."""

    def __init__(self, max_count: int) -> None:
        self.max = max(0, int(max_count))
        self.used = 0
        self._reserved: set[str] = set()
        self._committed: set[str] = set()
        self._lock = threading.Lock()

    def try_consume(self) -> bool:
        with self._lock:
            if (self.used + len(self._reserved)) >= self.max:
                return False
            self.used += 1
            return True

    def try_reserve(self, key: str) -> bool:
        k = str(key or '').strip()
        if not k:
            return False
        with self._lock:
            if k in self._reserved or k in self._committed:
                return True
            if (self.used + len(self._reserved)) >= self.max:
                return False
            self._reserved.add(k)
            return True

    def commit(self, key: str) -> bool:
        k = str(key or '').strip()
        if not k:
            return False
        with self._lock:
            if k in self._committed:
                return True
            if k in self._reserved:
                self._reserved.remove(k)
                self._committed.add(k)
                self.used += 1
                return True
            return False

    def release(self, key: str) -> bool:
        k = str(key or '').strip()
        if not k:
            return False
        with self._lock:
            if k in self._reserved:
                self._reserved.remove(k)
                return True
            return False

    def __deepcopy__(self, memo):
        return self


def _raise_unmediated_overflow_blocked(cause: str | None = None) -> None:
    msg = (
        f'overflow_unmediated_readonly_blocked:{cause}'
        if isinstance(cause, str) and cause.strip()
        else 'overflow_unmediated_readonly_blocked'
    )
    err = DispatchProfileError('overflow_unmediated_readonly_blocked', message=msg)
    err._process_spawned = False
    raise err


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
    seat_req = fields.get('_seat_req') if isinstance(fields, Mapping) else None
    req_excl = (
        isinstance(seat_req, Mapping)
        and seat_req.get('require_readonly_fs_exclusive') is True
    )
    if not (req_ro or req_excl):
        return
    try:
        tool_access = validate_readonly_tool_access(profile)
    except DispatchProfileError:
        if req_excl:
            _raise_unmediated_overflow_blocked('audit_executor_not_readonly_repo')
        raise DispatchProfileError('audit_executor_not_readonly_repo') from None
    if tool_access != 'readonly_repo':
        if req_excl:
            _raise_unmediated_overflow_blocked('audit_executor_not_readonly_repo')
        raise DispatchProfileError('audit_executor_not_readonly_repo')
    if req_sri or req_excl:
        try:
            isolation = resolve_sensitive_read_isolation(profile)
        except DispatchProfileError:
            if req_excl:
                _raise_unmediated_overflow_blocked('audit_sensitive_read_isolation_unverified')
            raise DispatchProfileError('audit_sensitive_read_isolation_unverified') from None
        if isolation != 'enforced':
            if req_excl:
                _raise_unmediated_overflow_blocked('audit_sensitive_read_isolation_unverified')
            raise DispatchProfileError('audit_sensitive_read_isolation_unverified')
    row = (valid.get((fields['pool'], fields['model'], 'verified_readonly_invocation'))
           if isinstance(valid, Mapping) else None)
    expected_fp, v1_fp = compute_executor_fingerprint_pair(profile, mode='ask')
    actual_fp = (row.get('executor_fingerprint').strip()
                 if isinstance(row, Mapping) and isinstance(row.get('executor_fingerprint'), str) else '')
    v1_ok = (not req_excl and legacy_v1_fingerprint_compatible(profile, mode='ask')
             and isinstance(row, Mapping) and row.get('fingerprint_version') in (None, 1)
             and bool(v1_fp) and actual_fp == v1_fp)
    if not actual_fp or not expected_fp or (actual_fp != expected_fp and not v1_ok):
        if req_excl:
            _raise_unmediated_overflow_blocked('audit_readonly_evidence_config_changed')
        raise ValueError('audit_readonly_evidence_config_changed')
    if not isinstance(row, Mapping) or row.get('verified_tool_access') != 'readonly_repo':
        if req_excl:
            _raise_unmediated_overflow_blocked('audit_readonly_repo_evidence_missing')
        raise ValueError('audit_readonly_repo_evidence_missing')
    if (req_sri or req_excl) and row.get('verified_sensitive_read_isolation') != 'enforced':
        if req_excl:
            _raise_unmediated_overflow_blocked('audit_sensitive_read_isolation_unverified')
        raise ValueError('audit_sensitive_read_isolation_unverified')
    mediation = resolve_readonly_fs_mediation(
        profile, evidence_row=row, expected_fingerprint=expected_fp,
        now_ts=fields.get('_now_ts'), project_root=root)
    fields['_executor_fingerprint'], fields['_readonly_fs_mediation'] = expected_fp, mediation
    if req_excl and mediation != 'readonly_fs_exclusive':
        _raise_unmediated_overflow_blocked('readonly_fs_mediation_unverified')
    excludes = _audit_exclude_rel_paths(args, root)
    before_snap = capture_git_workspace_snapshot(root, exclude_rel_paths=excludes)
    fields['_before_snap'] = before_snap
    fields['_audit_excludes'] = excludes
    if before_snap.get('is_git') is not True or before_snap.get('ok') is not True:
        raise ValueError('readonly_snapshot_unavailable')
    if fields.get('working_tree') is True:
        wt_anchor = fields.get('working_tree_anchor') or {}
        if before_snap.get('head_sha') != wt_anchor.get('head_commit'):
            raise ValueError('audit_code_anchor_mismatch')
        live_anchor = compute_working_tree_anchor(root, wt_anchor.get('write_set'))
        if live_anchor['code_anchor'] != fields['code_anchor']:
            raise ValueError('audit_code_anchor_mismatch')
        return
    if before_snap.get('head_sha') != fields['code_anchor']:
        raise ValueError('audit_code_anchor_mismatch')
    entries = before_snap.get('entries') or {}
    if any(isinstance(meta, (list, tuple)) and meta and meta[0] != '??'
           for meta in entries.values()):
        raise ValueError('audit_worktree_dirty')
