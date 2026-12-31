"""Capability-evidence policy from layered config; undeclared values stay unknown."""

from collections.abc import Mapping

from synodx.runtime.discovery.preflight_probe_builder import EVIDENCE_TIERS
from synodx.runtime.evidence.capability_evidence_store import (
    READONLY_MEDIATION_META_KEYS,
    _row_probe_watermark,
    strip_readonly_mediation_meta,
)
from synodx.runtime.io_primitives import HEX64_ANY_RE as _HEX64_RE

EVIDENCE_POLICY_KEY = 'capability_evidence_policy'
_KNOWN_FIELDS = frozenset({
    'ttl_seconds', 'refresh_sec', 'failure_invalidation',
    'family_keep_per_tier', 'enforce_exec_le_audit',
    'passive_renewal', 'change_driven_reprobe',
    'stale_half_open_cooldown_sec', 'quota_half_open_cooldown_sec',
})
_EVIDENCE_SOURCES = frozenset({'fresh', 'cached'})
_FAILURE_INVALIDATION_KEYS = frozenset({
    'error_codes', 'stderr_patterns', 'case_insensitive',
    'invalidate_on_nonzero_exit', 'invalidate_on_semantic_error',
})
_FAILURE_INVALIDATION_BOOL_KEYS = (
    'case_insensitive', 'invalidate_on_nonzero_exit',
    'invalidate_on_semantic_error',
)

DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS = 604800
DEFAULT_STALE_HALF_OPEN_COOLDOWN_SEC = 300
DEFAULT_QUOTA_HALF_OPEN_COOLDOWN_SEC = 3600
DEFAULT_DISPATCH_FAILURE_INVALIDATION = {
    'error_codes': (
        'executor_launch_failed',
        'executor_timeout',
        'executor_idle_timeout',
        'empty_reply',
    ),
    'stderr_patterns': (
        '401', '402', '403', 'unauthorized', 'payment required',
        'payment_required', 'invalid api key', 'invalid_api_key',
        'authentication failed', 'not logged in', 'model not found',
        'model_not_found', 'quota exceeded', 'insufficient_quota',
        'credit balance is too low', 'insufficient balance',
        'insufficient_balance', 'insufficient credits',
        'insufficient_credits', 'out of credits', 'out_of_credits',
        'billing hard limit', 'billing_hard_limit_reached',
        'account in arrears', 'account_in_arrears', 'billing_past_due',
        'rate limit', 'rate_limit', 'account suspended',
    ),
    'case_insensitive': True,
    'invalidate_on_nonzero_exit': True,
    'invalidate_on_semantic_error': True,
}


class CapabilityEvidencePolicyError(ValueError):
    def __init__(self, code: str, message: str = ''):
        super().__init__(message or code)
        self.code = code


class _EvidencePolicy(dict):
    """Resolved policy dict; an absent stale cooldown reads as ``None``."""

    def __missing__(self, key):
        if key in ('stale_half_open_cooldown_sec', 'quota_half_open_cooldown_sec'):
            return None
        raise KeyError(key)


def _positive_int(value) -> int:
    if type(value) is not int or value <= 0:
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    return value


def _ttl(value):
    if value is None:
        return None
    if isinstance(value, Mapping):
        unknown = set(value) - set(EVIDENCE_TIERS)
        if unknown:
            raise CapabilityEvidencePolicyError('evidence_policy_invalid')
        return {str(tier): _positive_int(ttl) for tier, ttl in value.items()}
    return _positive_int(value)


def _string_tuple(value, field) -> tuple:
    if not isinstance(value, (list, tuple)):
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    return tuple(item.strip() for item in value)


def _failure_invalidation(value):
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    unknown = set(value) - _FAILURE_INVALIDATION_KEYS
    if unknown:
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    normalized = {
        'error_codes': _string_tuple(value.get('error_codes', ()), 'error_codes'),
        'stderr_patterns': _string_tuple(value.get('stderr_patterns', ()), 'stderr_patterns'),
    }
    for key in _FAILURE_INVALIDATION_BOOL_KEYS:
        if key not in value or value.get(key) is None:
            continue
        flag = value[key]
        if not isinstance(flag, bool):
            raise CapabilityEvidencePolicyError('evidence_policy_invalid')
        normalized[key] = flag
    return normalized


def _optional_bool(raw: Mapping, key: str):
    value = raw.get(key)
    if value is not None and not isinstance(value, bool):
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    return value


def resolve_evidence_policy(source: Mapping | None) -> dict:
    """Normalize ``capability_evidence_policy`` from a config view.

    Missing policy or fields stay ``None`` (unknown); no silent defaults.
    """
    policy = _EvidencePolicy({
        'ttl_seconds': None, 'refresh_sec': None, 'failure_invalidation': None,
        'family_keep_per_tier': None, 'enforce_exec_le_audit': None,
        'passive_renewal': None, 'change_driven_reprobe': None,
    })
    if source is None:
        return policy
    if not isinstance(source, Mapping):
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    raw = source.get(EVIDENCE_POLICY_KEY)
    if raw is None:
        return policy
    if not isinstance(raw, Mapping):
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    unknown = set(raw) - _KNOWN_FIELDS
    if unknown:
        raise CapabilityEvidencePolicyError('evidence_policy_invalid')
    policy['ttl_seconds'] = _ttl(raw.get('ttl_seconds'))
    policy['refresh_sec'] = _positive_int(raw.get('refresh_sec')) \
        if raw.get('refresh_sec') is not None else None
    policy['failure_invalidation'] = _failure_invalidation(raw.get('failure_invalidation'))
    keep = raw.get('family_keep_per_tier')
    policy['family_keep_per_tier'] = _positive_int(keep) if keep is not None else None
    for key in ('enforce_exec_le_audit', 'passive_renewal', 'change_driven_reprobe'):
        policy[key] = _optional_bool(raw, key)
    for key in ('stale_half_open_cooldown_sec', 'quota_half_open_cooldown_sec'):
        if key in raw:
            cooldown = raw.get(key)
            policy[key] = (
                _positive_int(cooldown) if cooldown is not None else None)
    return policy


def stale_half_open_cooldown_sec(policy: Mapping | None) -> int:
    """Return configured stale half-open cooldown or the default (300s)."""
    value = (policy.get('stale_half_open_cooldown_sec')
             if isinstance(policy, Mapping) else None)
    if type(value) is int and value > 0:
        return value
    return DEFAULT_STALE_HALF_OPEN_COOLDOWN_SEC


def quota_half_open_cooldown_sec(policy: Mapping | None) -> int:
    """Return configured quota/billing half-open cooldown or the default (3600s)."""
    value = (policy.get('quota_half_open_cooldown_sec')
             if isinstance(policy, Mapping) else None)
    if type(value) is int and value > 0:
        return value
    return DEFAULT_QUOTA_HALF_OPEN_COOLDOWN_SEC


def ttl_for_tier(policy: Mapping, evidence_tier: str) -> int | None:
    """TTL for one evidence tier; ``None`` means unknown, never a default."""
    ttl = policy.get('ttl_seconds') if isinstance(policy, Mapping) else None
    if ttl is None:
        return None
    if isinstance(ttl, Mapping):
        return ttl.get(evidence_tier)
    return ttl


def valid_evidence_source(source) -> bool:
    return source in _EVIDENCE_SOURCES


def resolve_effective_dispatch_ttl(cli_ttl_seconds: int | None, policy: Mapping | None,
                                   evidence_tier: str) -> tuple[int, str]:
    """Resolve dispatch evidence TTL while preserving the source of truth."""
    if cli_ttl_seconds is not None:
        if type(cli_ttl_seconds) is not int or cli_ttl_seconds <= 0:
            raise ValueError('evidence_ttl_seconds_invalid')
        return cli_ttl_seconds, 'cli_arg'
    policy_map = policy if isinstance(policy, Mapping) else {}
    tier_ttl = ttl_for_tier(policy_map, evidence_tier)
    if type(tier_ttl) is int and tier_ttl > 0:
        return tier_ttl, 'config'
    if isinstance(policy_map.get('ttl_seconds'), Mapping):
        return DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS, 'config_with_default_fallback'
    return DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS, 'dispatch_default'


def resolve_effective_failure_invalidation(policy: Mapping | None) -> tuple[dict, str]:
    """Return configured failure invalidation rules or dispatch defaults."""
    if isinstance(policy, Mapping) and isinstance(policy.get('failure_invalidation'), Mapping):
        return dict(policy['failure_invalidation']), 'config'
    return dict(DEFAULT_DISPATCH_FAILURE_INVALIDATION), 'dispatch_default'


def passive_renewal_enabled(policy: Mapping | None) -> tuple[bool, str]:
    """Return explicit passive renewal policy or the dispatch default (on)."""
    if isinstance(policy, Mapping) and isinstance(policy.get('passive_renewal'), bool):
        return policy['passive_renewal'], 'config'
    return True, 'dispatch_default'


def change_driven_reprobe_enabled(policy: Mapping | None) -> tuple[bool, str]:
    """Return explicit change-driven reprobe policy or the default (on)."""
    if isinstance(policy, Mapping) and isinstance(policy.get('change_driven_reprobe'), bool):
        return policy['change_driven_reprobe'], 'config'
    return True, 'dispatch_default'


def with_dispatch_evidence_defaults(policy: Mapping | None, *,
                                    cli_ttl_seconds: int | None = None) -> tuple[dict, dict]:
    """Build effective dispatch policy plus source metadata for every default."""
    effective = dict(policy) if isinstance(policy, Mapping) else {}
    meta = {}
    raw_ttl = policy.get('ttl_seconds') if isinstance(policy, Mapping) else None
    if cli_ttl_seconds is not None:
        if type(cli_ttl_seconds) is not int or cli_ttl_seconds <= 0:
            raise ValueError('evidence_ttl_seconds_invalid')
        effective['ttl_seconds'] = cli_ttl_seconds
        meta['ttl_source'] = 'cli_arg'
        meta['effective_ttl_seconds'] = cli_ttl_seconds
    elif raw_ttl is None:
        effective['ttl_seconds'] = DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS
        meta['ttl_source'] = 'dispatch_default'
        meta['effective_ttl_seconds'] = DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS
    elif isinstance(raw_ttl, Mapping):
        filled = dict(raw_ttl)
        added = False
        for tier in ('verified_isolated_write', 'verified_readonly_invocation'):
            if tier not in filled:
                filled[tier] = DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS
                added = True
        effective['ttl_seconds'] = filled
        meta['ttl_source'] = 'config_with_default_fallback' if added else 'config'
        meta['effective_ttl_seconds'] = dict(filled)
    else:
        effective['ttl_seconds'] = raw_ttl
        meta['ttl_source'] = 'config'
        meta['effective_ttl_seconds'] = raw_ttl
    rules, fi_source = resolve_effective_failure_invalidation(policy)
    effective['failure_invalidation'] = rules
    meta['failure_invalidation_source'] = fi_source
    renewal, renewal_source = passive_renewal_enabled(policy)
    effective['passive_renewal'] = renewal
    meta['passive_renewal_source'] = renewal_source
    reprobe, reprobe_source = change_driven_reprobe_enabled(policy)
    effective['change_driven_reprobe'] = reprobe
    meta['change_driven_reprobe_source'] = reprobe_source
    return effective, meta


_VALID_MEDIATION_STATES = frozenset({'readonly_fs_exclusive', 'unmediated_readonly'})


def validate_readonly_mediation_proof(
    mediation=None, adapter_version=None, mechanism=None, artifact_sha256=None,
) -> dict:
    """Validate optional positive readonly-FS mediation proof fields fail-closed."""
    if all(v is None for v in (mediation, adapter_version, mechanism, artifact_sha256)):
        return {}
    if mediation == 'unmediated_readonly' and all(
            v is None for v in (adapter_version, mechanism, artifact_sha256)):
        return {'verified_readonly_fs_mediation': 'unmediated_readonly'}
    if mediation != 'readonly_fs_exclusive':
        raise ValueError('verified_readonly_fs_mediation_invalid')
    if not isinstance(adapter_version, str) or not adapter_version.strip():
        raise ValueError('verified_adapter_version_invalid')
    if not isinstance(mechanism, str) or not mechanism.strip():
        raise ValueError('verified_mediation_mechanism_invalid')
    sha = artifact_sha256.strip().lower() if isinstance(artifact_sha256, str) else ''
    if not _HEX64_RE.fullmatch(sha):
        raise ValueError('verified_adapter_artifact_sha256_invalid')
    return {
        'verified_readonly_fs_mediation': 'readonly_fs_exclusive',
        'verified_adapter_version': adapter_version.strip(),
        'verified_mediation_mechanism': mechanism.strip(),
        'verified_adapter_artifact_sha256': sha,
    }


def extract_valid_readonly_mediation_meta(
    existing, *, executor_fingerprint: str | None,
    now_ts: int | None = None, check_expiry: bool = True,
) -> dict | None:
    """Extract valid non-extending 6-key positive mediation proof, or None fail-closed."""
    if not isinstance(existing, Mapping) or existing.get('status') != 'valid':
        return None
    fp = executor_fingerprint.strip() if isinstance(executor_fingerprint, str) else ''
    ex_fp = existing.get('executor_fingerprint')
    if not fp or not isinstance(ex_fp, str) or ex_fp.strip() != fp:
        return None
    if (existing.get('verified_tool_access') != 'readonly_repo'
            or existing.get('verified_sensitive_read_isolation') != 'enforced'):
        return None
    try:
        proof = validate_readonly_mediation_proof(
            existing.get('verified_readonly_fs_mediation'),
            existing.get('verified_adapter_version'),
            existing.get('verified_mediation_mechanism'),
            existing.get('verified_adapter_artifact_sha256'),
        )
    except ValueError:
        return None
    if proof.get('verified_readonly_fs_mediation') != 'readonly_fs_exclusive':
        return None
    is_real_inv = existing.get('evidence_origin') == 'real_invocation'
    rec = existing.get('verified_readonly_fs_mediation_recorded_at')
    if type(rec) is not int:
        rec = None if is_real_inv else existing.get('recorded_at')
    exp = existing.get('verified_readonly_fs_mediation_expires_at')
    if type(exp) is not int:
        exp = None if is_real_inv else existing.get('expires_at')
    if type(rec) is not int or type(exp) is not int:
        return None
    if check_expiry and type(now_ts) is int and exp <= now_ts:
        return None
    return {
        **proof,
        'verified_readonly_fs_mediation_recorded_at': rec,
        'verified_readonly_fs_mediation_expires_at': exp,
    }


def apply_monotonic_global_probe_watermark(
    existing, new_row: Mapping, *, extra_probe_ts: int | None = None,
) -> dict:
    """Persist non-regressing `last_probe_recorded_at` across probe/stale/renewal global writes."""
    out = dict(new_row)
    cands = [
        ts for ts in (
            _row_probe_watermark(existing),
            _row_probe_watermark(out),
            extra_probe_ts if type(extra_probe_ts) is int else None,
        )
        if type(ts) is int
    ]
    if cands:
        out['last_probe_recorded_at'] = max(cands)
    return out


def reconcile_project_local_mediation_on_merge(
    picked, *, local_row, global_row, require_global_present: bool = False,
) -> dict:
    """Keep mediation proof strictly project-local and invalidated by global probe watermarks."""
    out = strip_readonly_mediation_meta(picked) if isinstance(picked, Mapping) else {}
    if out.get('status') != 'valid' or not isinstance(local_row, Mapping):
        return out
    local_fp = local_row.get('executor_fingerprint')
    if not isinstance(local_fp, str) or not local_fp.strip():
        return out
    local_med = extract_valid_readonly_mediation_meta(
        local_row, executor_fingerprint=local_fp, check_expiry=False)
    if local_med is None:
        return out
    proof_rec = local_med['verified_readonly_fs_mediation_recorded_at']
    if not isinstance(global_row, Mapping):
        return out if require_global_present else {**out, **local_med}
    global_probe_ts = _row_probe_watermark(global_row)
    if require_global_present and global_probe_ts is None:
        return out
    if global_probe_ts is not None and global_probe_ts > proof_rec:
        return out
    g_rec = global_row.get('recorded_at')
    global_ts = g_rec if type(g_rec) is int else 0
    if global_ts < proof_rec or (
        global_row.get('status') == 'valid'
        and global_row.get('executor_fingerprint') == local_fp
        and global_row.get('verified_tool_access') == 'readonly_repo'
        and global_row.get('verified_sensitive_read_isolation') == 'enforced'
    ):
        return {**out, **local_med}
    return out
