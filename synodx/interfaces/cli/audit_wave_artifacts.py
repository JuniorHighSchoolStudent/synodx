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


def _cleanup_staging_paths(staging: Mapping[str, Path], final: Mapping[str, Path]) -> None:
    for attr, spath in staging.items():
        fpath = final.get(attr)
        if spath != fpath:
            try:
                spath.unlink(missing_ok=True)
            except OSError:
                pass
            if (
                (fpath is None or spath.parent != fpath.parent)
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
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic_staging(path: Path, data: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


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
    metadata = _publication_metadata(outcome, failover_records)
    _rebind_json_paths(
        staging['receipt'],
        {'file': str(final['raw_output'])},
        nested_output=True,
    )
    _stamp_json_metadata(staging['receipt'], metadata)
    _rebind_json_paths(
        staging['wp_audit_receipt'],
        {
            'raw_receipt_path': str(final['raw_output']),
            'audit_dispatch_receipt_path': str(final['receipt']),
        },
    )
    _stamp_json_metadata(staging['wp_audit_receipt'], metadata)
    with dc._archive_lock_for_requests(final.values()):
        for attr in ('raw_output', 'wp_audit_receipt', 'receipt'):
            spath, fpath = staging[attr], final[attr]
            if spath != fpath and spath.exists():
                fpath.parent.mkdir(parents=True, exist_ok=True)
                try:
                    spath.replace(fpath)
                except OSError:
                    fpath.write_bytes(spath.read_bytes())
    _cleanup_staging_paths(staging, final)
