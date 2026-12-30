"""Audit wave receipt verification and terminal seat artifact publication (Layer 6)."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.policy.allocator import capability_discovery_allocator as cda
from synodx.interfaces.cli import dispatch_command as dc
from synodx.runtime.evidence.capability_evidence_tiers import CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version
from synodx.runtime.io_primitives import _fsync_parent_dir, atomic_write_bytes
from synodx.runtime.paths import git_root, resolve_git_common_dir, resolve_project_runtime_dir
from synodx.interfaces.cli.audit_wave_validation import _normalize_family, _req_attr, _sha256_file

def _validate_advisory_receipt_contract(wp_receipt: Mapping[str, Any],
                                        wp_seat: Mapping[str, Any]) -> str:
    for label, holder in (('receipt', wp_receipt), ('seat', wp_seat)):
        if holder.get('tier') != 'tier_s1':
            return f'advisory_{label}_tier_invalid'
        weight = holder.get('voting_weight')
        if type(weight) is not int or weight != 0:
            return f'advisory_{label}_voting_weight_invalid'
        if holder.get('advisory_only') is not True:
            return f'advisory_{label}_advisory_only_invalid'
    if wp_receipt.get('verdict') not in ('PASS', 'CLEAR', 'CONCERNS'):
        return 'advisory_verdict_invalid'
    return ''


def _verify_audit_receipts(wp_id: str, role: str, seat: Mapping[str, Any], req: Any, payload: Mapping[str, Any]) -> tuple[bool, str]:
    if payload.get('status') != 'dispatched':
        return False, 'receipt_status_not_dispatched'
    execution = payload.get('execution')
    if not isinstance(execution, Mapping):
        return False, 'missing_execution'
    if execution.get('exit_code') != 0 or execution.get('semantic_state') != 'ok':
        return False, 'execution_not_ok'
    exec_seat = execution.get('executed_seat')
    if not isinstance(exec_seat, Mapping):
        return False, 'missing_executed_seat'
    for key in ('role', 'pool', 'model_id', 'family', 'profile_id'):
        expected = seat.get('model' if key == 'model_id' else key)
        if key == 'role':
            expected = role
        if expected is not None and exec_seat.get(key) != expected:
            return False, f'executed_seat_mismatch:{key}'

    raw_path = Path(str(_req_attr(req, 'raw_output')))
    wp_receipt_path = Path(str(_req_attr(req, 'wp_audit_receipt')))
    if not raw_path.is_file():
        return False, 'missing_raw_output'
    if not wp_receipt_path.is_file():
        return False, 'missing_wp_audit_receipt'
    try:
        wp_receipt = json.loads(wp_receipt_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return False, 'wp_audit_receipt_unreadable'
    if not isinstance(wp_receipt, Mapping):
        return False, 'wp_audit_receipt_not_mapping'
    if wp_receipt.get('wp_id') != wp_id:
        return False, 'wp_audit_receipt_wp_mismatch'
    expected_anchor = str(_req_attr(req, 'code_anchor')).strip()
    if wp_receipt.get('code_anchor_commit') != expected_anchor:
        return False, 'wp_audit_receipt_anchor_mismatch'
    wp_seat = wp_receipt.get('seat')
    if not isinstance(wp_seat, Mapping):
        return False, 'wp_audit_receipt_missing_seat'
    for key in ('role', 'pool', 'model_id', 'family'):
        expected = seat.get('model' if key == 'model_id' else key)
        if key == 'role':
            expected = role
        if wp_seat.get(key) != expected:
            return False, f'wp_audit_receipt_seat_mismatch:{key}'
    if cda.ADVISORY_ROLE_RE.fullmatch(role):
        contract_error = _validate_advisory_receipt_contract(wp_receipt, wp_seat)
        if contract_error:
            return False, contract_error
    expected_sha = _sha256_file(raw_path)
    if wp_receipt.get('raw_receipt_sha256') != expected_sha:
        return False, 'raw_receipt_sha256_mismatch'
    return True, ''


def _seat_metadata(seat: Mapping[str, Any]) -> dict[str, Any]:
    ver = resolve_item_taxonomy_version(seat, default=1)
    return {
        'profile_id': str(seat.get('profile_id') or '').strip(),
        'pool': str(seat.get('pool') or seat.get('pool_id') or '').strip(),
        'model_id': str(seat.get('model') or seat.get('model_id') or '').strip(),
        'origin_family': _normalize_family(seat.get('family') or seat.get('origin_family')),
        'tier': normalize_capability_tier(
            seat.get('tier') or seat.get('capability_tier'), taxonomy_version=ver),
        'tier_taxonomy_version': CURRENT_TIER_TAXONOMY_VERSION,
    }


def _new_wave_id() -> str:
    return f'wave-{uuid.uuid4().hex[:16]}'


def _logical_audit_id(wave_id: str | None, wp_id: str, role: str) -> str | None:
    if not wave_id:
        return None
    return f'{wave_id}:{wp_id}:{role}'


def _fallback_attempt_dispatch_id(
    wave_id: str | None, wp_id: str, role: str, attempt_idx: int,
) -> str:
    material = f'{wave_id or "wave-unbound"}:{wp_id}:{role}:{attempt_idx}'
    return 'audit-attempt-' + hashlib.sha256(material.encode()).hexdigest()[:16]


def _payload_dispatch_id(payload: Any) -> str | None:
    if isinstance(payload, Mapping):
        value = payload.get('dispatch_id')
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _payload_execution(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    execution = payload.get('execution')
    return execution if isinstance(execution, Mapping) else {}


def _payload_duration_ms(payload: Any) -> float | int | None:
    execution = _payload_execution(payload)
    value = execution.get('duration_ms')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(payload, Mapping):
        value = payload.get('duration_ms')
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def _payload_error_code(payload: Any) -> str | None:
    execution = _payload_execution(payload)
    value = execution.get('error_code')
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(payload, Mapping):
        value = payload.get('error_code')
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _staging_paths_for_attempt(req: Any, attempt_idx: int) -> tuple[dict[str, Path], dict[str, Path]]:
    final_paths = {
        attr: Path(str(_req_attr(req, attr)))
        for attr in ('raw_output', 'receipt', 'wp_audit_receipt')
    }
    if attempt_idx <= 0:
        return final_paths, dict(final_paths)
    stage_dir = Path(tempfile.mkdtemp(prefix=f'coop-wave-attempt-{attempt_idx}-'))
    staging = {
        attr: stage_dir / f'{attr}-{path.name}'
        for attr, path in final_paths.items()
    }
    return final_paths, staging


def _assert_repo_isolated_path(
    repo_root: Path,
    candidate: Path,
    *,
    error_code: str,
) -> Path:
    """Verify resolved candidate sits under unresolved .git/synodx or outside repo_root."""
    resolved_repo = repo_root.resolve(strict=False)
    std_git_meta = resolved_repo / '.git' / 'synodx'
    resolved = candidate.resolve(strict=False)
    if not (resolved.is_relative_to(std_git_meta) or not resolved.is_relative_to(resolved_repo)):
        raise OSError(error_code)
    return resolved


def _resolve_isolated_staging_dir(target: Path) -> Path | None:
    """Resolve sibling-isolated same-volume staging dir without side effects."""
    repo_root = git_root(target.parent.resolve(strict=False))
    if repo_root is None:
        return None
    common_dir = resolve_git_common_dir(repo_root)
    if common_dir is None:
        raise OSError('git_common_dir_unavailable')
    return _assert_repo_isolated_path(
        repo_root,
        common_dir / 'synodx' / 'wave-publish-staging',
        error_code='wave_publish_staging_visible_in_worktree',
    )


def _validate_pre_lock_isolation(final: Mapping[str, Any]) -> None:
    """Validate writer staging and real archive-lock paths before acquiring archive lock."""
    for fpath in final.values():
        if isinstance(fpath, Path):
            _resolve_isolated_staging_dir(fpath)
    for owner_root_str in dc._archive_lock_roots(final.values()):
        owner_root = Path(owner_root_str)
        repo_root = git_root(owner_root.resolve(strict=False))
        if repo_root is None:
            continue
        runtime_dir = resolve_project_runtime_dir(owner_root)
        lock_dir = runtime_dir / 'locks'
        lock_file = lock_dir / 'request-archive-compressor.lock'
        _assert_repo_isolated_path(
            repo_root, lock_dir, error_code='wave_publish_archive_lock_visible_in_worktree',
        )
        _assert_repo_isolated_path(
            repo_root, lock_file, error_code='wave_publish_archive_lock_visible_in_worktree',
        )


def _write_bytes_isolated_atomic(target: Path, data: bytes) -> None:
    """Atomically write bytes without ever dropping .tmp files inside a Git worktree."""
    stage_dir = _resolve_isolated_staging_dir(target)
    atomic_write_bytes(target, data, prefix='.wave-pub-', temp_dir=stage_dir)


def _cleanup_staging_paths(staging: Mapping[str, Path], final: Mapping[str, Path]) -> None:
    for attr, spath in staging.items():
        if not isinstance(spath, Path):
            continue
        fpath = final.get(attr)
        if spath != fpath:
            try:
                spath.unlink(missing_ok=True)
            except OSError:
                pass
            if (
                (not isinstance(fpath, Path) or spath.parent != fpath.parent)
                and spath.parent.name.startswith('coop-wave-attempt-')
            ):
                shutil.rmtree(spath.parent, ignore_errors=True)


def _rebind_json_paths(path: Path, updates: Mapping[str, str], *, nested_output: bool = False) -> None:
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return
    if not isinstance(data, dict):
        return
    if nested_output:
        out = data.get('output')
        if isinstance(out, dict) and 'file' in updates:
            out['file'] = updates['file']
    else:
        for k, v in updates.items():
            if k in data or v:
                data[k] = v
    _write_bytes_isolated_atomic(
        path, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
    )


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic_staging(path: Path, data: Mapping[str, Any]) -> None:
    _write_bytes_isolated_atomic(
        path, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
    )


def _stamp_json_metadata(path: Path, metadata: Mapping[str, Any] | None) -> None:
    if not metadata:
        return
    data = _read_json_mapping(path)
    if data is None:
        return
    data.update(metadata)
    _write_json_atomic_staging(path, data)


def _fallback_dispatch_id(outcome: Mapping[str, Any]) -> str | None:
    value = outcome.get('dispatch_id')
    if isinstance(value, str) and value.strip():
        return value.strip()
    staging = outcome.get('_staging_paths')
    if isinstance(staging, Mapping):
        for attr in ('wp_audit_receipt', 'receipt'):
            path = staging.get(attr)
            if isinstance(path, Path):
                data = _read_json_mapping(path)
                candidate = data.get('dispatch_id') if data else None
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
    return None


def _publication_metadata(
    outcome: Mapping[str, Any],
    failover_records: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    dispatch_id = _fallback_dispatch_id(outcome)
    if dispatch_id is not None:
        metadata['dispatch_id'] = dispatch_id
    for key in ('attempt_index', 'wave_id', 'logical_audit_id',
                'started_at_ms', 'finished_at_ms'):
        value = outcome.get(key)
        if value is not None:
            metadata[key] = value
    if failover_records is not None:
        metadata['failover_attempts'] = list(failover_records)
    return metadata


def _publish_terminal_seat_artifacts(
    outcome: Mapping[str, Any],
    failover_records: list[dict[str, Any]] | None = None,
) -> None:
    staging = outcome.get('_staging_paths')
    final = outcome.get('_final_paths')
    if not isinstance(staging, Mapping) or not isinstance(final, Mapping):
        return
    try:
        _validate_pre_lock_isolation(final)
        metadata = _publication_metadata(outcome, failover_records)
        with dc._archive_lock_for_requests(final.values()):
            s_rec, f_raw = staging.get('receipt'), final.get('raw_output')
            if isinstance(s_rec, Path):
                if isinstance(f_raw, Path):
                    _rebind_json_paths(s_rec, {'file': str(f_raw)}, nested_output=True)
                _stamp_json_metadata(s_rec, metadata)
            s_wp, f_rec = staging.get('wp_audit_receipt'), final.get('receipt')
            if isinstance(s_wp, Path):
                wp_updates: dict[str, str] = {}
                if isinstance(f_raw, Path):
                    wp_updates['raw_receipt_path'] = str(f_raw)
                if isinstance(f_rec, Path):
                    wp_updates['audit_dispatch_receipt_path'] = str(f_rec)
                if wp_updates:
                    _rebind_json_paths(s_wp, wp_updates)
                _stamp_json_metadata(s_wp, metadata)
            for attr in ('raw_output', 'wp_audit_receipt', 'receipt'):
                spath, fpath = staging.get(attr), final.get(attr)
                if isinstance(spath, Path) and isinstance(fpath, Path) and spath != fpath and spath.exists():
                    fpath.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        spath.replace(fpath)
                    except OSError:
                        _write_bytes_isolated_atomic(fpath, spath.read_bytes())
                    else:
                        _fsync_parent_dir(fpath.parent)
    finally:
        _cleanup_staging_paths(staging, final)
