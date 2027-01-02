"""Layer 1 versioned executor-fingerprint matching and monotonic record-revision CAS."""

from __future__ import annotations

from collections.abc import Mapping

CURRENT_EVIDENCE_FINGERPRINT_VERSION = 2
_VALID_TOOL_ACCESS = frozenset({"none", "readonly_repo", "legacy_unspecified", "not_applicable"})
_VALID_SENSITIVE_ISOLATION = frozenset({"enforced", "unverified_host_user", "not_applicable"})


def _optional_fingerprint(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("executor_fingerprint_invalid")
    return value.strip()


def _optional_choice(value, allowed: frozenset, error_code: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() not in allowed:
        raise ValueError(error_code)
    return value.strip()


def _validate_record_metadata(
    executor_fingerprint,
    evidence_origin,
    last_invoked_at,
    verified_tool_access=None,
    verified_sensitive_read_isolation=None,
):
    fingerprint = _optional_fingerprint(executor_fingerprint)
    if evidence_origin not in (None, "probe", "real_invocation"):
        raise ValueError("evidence_origin_invalid")
    if last_invoked_at is not None and type(last_invoked_at) is not int:
        raise ValueError("last_invoked_at_invalid")
    tool_access = _optional_choice(
        verified_tool_access, _VALID_TOOL_ACCESS, "verified_tool_access_invalid"
    )
    isolation = _optional_choice(
        verified_sensitive_read_isolation,
        _VALID_SENSITIVE_ISOLATION,
        "verified_sensitive_read_isolation_invalid",
    )
    return fingerprint, tool_access, isolation


def next_record_revision(existing: Mapping | None) -> int:
    """Return a strictly increasing integer revision for one evidence slot."""
    if not isinstance(existing, Mapping):
        return 1
    cur = existing.get("record_revision")
    return (cur + 1) if (type(cur) is int and cur >= 1) else 1


def revision_or_config_barrier_blocks(
    existing: Mapping | None,
    *,
    barrier_ts: int,
    executor_fingerprint: str | None,
    expected_record_revision: int | None = None,
) -> bool:
    """Prevent stale in-flight attempts from overwriting newer same-second configs."""
    if not isinstance(existing, Mapping):
        return False
    if expected_record_revision is not None:
        cur_rev = existing.get("record_revision")
        actual_rev = cur_rev if (type(cur_rev) is int and cur_rev >= 0) else 0
        if actual_rev != expected_record_revision:
            return True
    if existing.get("status") != "valid":
        return False
    ex_fp = existing.get("executor_fingerprint")
    rec_ts = existing.get("recorded_at")
    if (
        type(rec_ts) is int
        and rec_ts >= barrier_ts
        and isinstance(ex_fp, str)
        and bool(ex_fp.strip())
        and isinstance(executor_fingerprint, str)
        and bool(executor_fingerprint.strip())
        and ex_fp.strip() != executor_fingerprint.strip()
    ):
        return True
    return False


def _legacy_v1_row_compatible(row: Mapping, spec: Mapping, actual_fp: str) -> bool:
    if not bool(spec.get("legacy_v1_allowed")):
        return False
    if bool(spec.get("require_readonly_fs_exclusive")):
        return False
    legacy_fp = spec.get("legacy_v1_fingerprint")
    if not isinstance(legacy_fp, str) or not legacy_fp.strip():
        return False
    if actual_fp != legacy_fp.strip():
        return False
    fp_ver = row.get("fingerprint_version")
    if fp_ver not in (None, 1):
        return False
    dec_ta = spec.get("declared_tool_access")
    if isinstance(dec_ta, str) and dec_ta and dec_ta != "not_applicable":
        if row.get("verified_tool_access") != dec_ta:
            return False
    dec_sri = spec.get("declared_sensitive_isolation")
    if isinstance(dec_sri, str) and dec_sri and dec_sri != "not_applicable":
        if row.get("verified_sensitive_read_isolation") != dec_sri:
            return False
    return True


def _fingerprint_mismatched(row, expected_fp) -> bool:
    require_present, req_tool, req_sri = False, None, None
    spec_map = expected_fp if isinstance(expected_fp, Mapping) else None
    if spec_map is not None:
        require_present = bool(spec_map.get("require_present"))
        req_tool = spec_map.get("required_tool_access")
        req_sri = spec_map.get("required_sensitive_isolation")
        expected_fp = spec_map.get("fingerprint")
    if not isinstance(row, Mapping):
        return False
    if isinstance(expected_fp, str) and expected_fp.strip():
        actual = row.get("executor_fingerprint")
        if not isinstance(actual, str) or not actual.strip():
            if require_present:
                return True
        elif actual.strip() != expected_fp.strip():
            if spec_map is None or not _legacy_v1_row_compatible(row, spec_map, actual.strip()):
                return True
    if isinstance(req_tool, str) and req_tool and row.get("verified_tool_access") != req_tool:
        return True
    if (
        isinstance(req_sri, str)
        and req_sri
        and row.get("verified_sensitive_read_isolation") != req_sri
    ):
        return True
    return False


def _expected_fingerprint_for(expected_fingerprints, pool: str, model: str, tier: str):
    if not isinstance(expected_fingerprints, Mapping):
        return None
    for key in ((pool, model, tier), (pool, model), f"{pool}:{model}", f"{pool}/{model}", model):
        if key in expected_fingerprints:
            return expected_fingerprints[key]
    nested = expected_fingerprints.get(pool)
    return nested[model] if isinstance(nested, Mapping) and model in nested else None


def evidence_fingerprint_changed(row: Mapping | None, expected_fp) -> bool:
    """True only when both row and expected fingerprints are non-empty and incompatible."""
    if not isinstance(row, Mapping):
        return False
    spec_map = expected_fp if isinstance(expected_fp, Mapping) else None
    raw_expected = spec_map.get("fingerprint") if spec_map is not None else expected_fp
    expected = raw_expected.strip() if isinstance(raw_expected, str) else ""
    raw_actual = row.get("executor_fingerprint")
    actual = raw_actual.strip() if isinstance(raw_actual, str) else ""
    if not (expected and actual) or actual == expected:
        return False
    if spec_map is not None and _legacy_v1_row_compatible(row, spec_map, actual):
        return False
    return True
