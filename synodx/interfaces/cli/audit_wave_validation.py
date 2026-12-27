"""Audit wave request, receipt and author-binding validation (Layer 6)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.interfaces.governance import dispatch_governance_gate as dgg
from synodx.policy.routing.user_selection_policy import UNKNOWN_FAMILY_SENTINELS

_REQUIRED_REQ_ATTRS = (
    'project_root',
    'wp_id',
    'slice_id',
    'code_anchor',
    'policy',
    'task_file',
    'inline_file',
    'raw_output',
    'receipt',
    'wp_audit_receipt',
)

_VALID_EXEC_ROLES = frozenset(('EXEC-E1', 'EXEC-E2', 'EXEC-E3'))

_HEX40_RE = re.compile(r'^[0-9a-f]{40}$')


def _normalize_family(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned or None


def _req_attr(req: Any, name: str, default: Any = None) -> Any:
    if isinstance(req, Mapping):
        return req.get(name, default)
    return getattr(req, name, default)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _has_preset_pool_or_model(req: Any) -> bool:
    for attr in ('audit_seat_pool', 'audit_seat_model'):
        val = _req_attr(req, attr, None)
        if val is not None and str(val).strip() != '':
            return True
    return False


def _validate_request_entry(wp_id: str, role: str, req: Any, seen_outputs: set[str]) -> tuple[bool, str]:
    if req is None:
        return False, f'missing_request:{role}'
    req_seat = _req_attr(req, 'audit_exec_seat')
    if str(req_seat or '').strip() != role:
        return False, f'role_mismatch:{role}'
    if _has_preset_pool_or_model(req):
        return False, f'preset_seat_forbidden:{role}'
    for attr in _REQUIRED_REQ_ATTRS:
        val = _req_attr(req, attr)
        if val is None or not str(val).strip():
            return False, f'missing_req_attr:{role}:{attr}'
    req_wp = str(_req_attr(req, 'wp_id')).strip()
    if req_wp != wp_id:
        return False, f'wp_id_mismatch:{role}'
    for attr in ('raw_output', 'receipt', 'wp_audit_receipt'):
        val = _req_attr(req, attr)
        norm = str(Path(val).resolve())
        if norm in seen_outputs:
            return False, f'output_path_conflict:{role}:{attr}'
        seen_outputs.add(norm)
        if Path(val).exists():
            return False, f'output_exists:{role}:{attr}'
    return True, ''


def _validate_package_entry(wp_id: Any, spec: Any, seen_outputs: set[str] | None = None) -> tuple[bool, str]:
    if not isinstance(wp_id, str) or not wp_id.strip():
        return False, 'invalid_wp_id'
    if not isinstance(spec, Mapping):
        return False, 'invalid_package_spec'
    authors = spec.get('authors')
    if not isinstance(authors, (list, tuple)) or not authors:
        return False, 'missing_authors'
    extra_families = spec.get('extra_families')
    if extra_families is not None and not isinstance(extra_families, (list, tuple, set, frozenset)):
        return False, 'invalid_extra_families'
    requests = spec.get('requests')
    if not isinstance(requests, Mapping) or not requests:
        return False, 'missing_requests'
    anchors: set[str] = set()
    roots: set[str] = set()
    wp_ids: set[str] = set()
    shared_outputs: set[str] = seen_outputs if seen_outputs is not None else set()
    for role, req in requests.items():
        if not isinstance(role, str) or not role.strip():
            return False, 'invalid_role'
        ok, reason = _validate_request_entry(wp_id, role, req, shared_outputs)
        if not ok:
            return False, reason
        req_wp = str(_req_attr(req, 'wp_id') or '').strip()
        if req_wp != wp_id:
            return False, f'wp_id_mismatch:{role}'
        wp_ids.add(req_wp)
        anchors.add(str(_req_attr(req, 'code_anchor')).strip())
        roots.add(str(Path(_req_attr(req, 'project_root')).resolve()))
    if len(wp_ids) != 1:
        return False, 'inconsistent_wp_id'
    if len(anchors) != 1:
        return False, 'inconsistent_code_anchor'
    if len(roots) != 1:
        return False, 'inconsistent_project_root'
    return True, ''


def _task_file_matches_wp(payload: Mapping[str, Any], wp_id: str) -> bool:
    prompt = payload.get('prompt')
    if not isinstance(prompt, Mapping):
        return False
    task_file = prompt.get('task_file')
    if not isinstance(task_file, str) or not task_file.strip():
        return False
    stem = Path(task_file).stem.lower()
    wp_norm = wp_id.strip().lower()
    if not wp_norm:
        return False
    candidates = {wp_norm}
    if wp_norm.startswith('wp-'):
        candidates.add(wp_norm[3:])
    pattern = re.compile(r'^(?:[-_.]\d+)+(?:[-_.].*)?$')
    for cand in candidates:
        if not cand:
            continue
        if stem == cand:
            return True
        if stem.startswith(cand):
            suffix = stem[len(cand):]
            if pattern.match(suffix):
                return True
    return False


def _author_receipt_wp_matches(payload: Mapping[str, Any], wp_id: str | None) -> bool:
    """Match an author receipt's structured WP identity against the audited scope."""
    explicit_wp_id = payload.get('wp_id')
    if explicit_wp_id is not None:
        if not isinstance(explicit_wp_id, str) or not explicit_wp_id.strip():
            return False
    trellis_pkg = payload.get('trellis_package')
    trellis_wp_id: str | None = None
    if isinstance(trellis_pkg, Mapping) and 'wp_id' in trellis_pkg and trellis_pkg['wp_id'] is not None:
        trellis_wp_id = trellis_pkg['wp_id']
        if not isinstance(trellis_wp_id, str) or not trellis_wp_id.strip():
            return False
    if (explicit_wp_id is not None and trellis_wp_id is not None
            and explicit_wp_id.strip().lower() != trellis_wp_id.strip().lower()):
        return False
    structured_wp = explicit_wp_id or trellis_wp_id
    if wp_id is None or not str(wp_id).strip():
        return True
    target = str(wp_id).strip().lower()
    if target in ('__integration__', 'integration'):
        return True
    if structured_wp is not None:
        return structured_wp.strip().lower() == target
    return _task_file_matches_wp(payload, str(wp_id))


def _validate_author_receipt_payload(payload: Mapping[str, Any], raw_path: Any, wp_id: str | None) -> tuple[bool, str]:
    if payload.get('schema') != 'dispatch-receipt/1':
        return False, f'author_receipt_invalid_schema:{raw_path}'
    dispatch_id = payload.get('dispatch_id')
    if not isinstance(dispatch_id, str) or not dispatch_id.strip():
        return False, f'author_receipt_invalid_dispatch_id:{raw_path}'
    if payload.get('status') != 'dispatched':
        return False, f'author_receipt_not_dispatched:{raw_path}'
    execution = payload.get('execution')
    if not isinstance(execution, Mapping):
        return False, f'author_receipt_missing_execution:{raw_path}'
    if execution.get('exit_code') != 0 or execution.get('semantic_state') != 'ok':
        return False, f'author_receipt_execution_failed:{raw_path}'
    renewal = payload.get('evidence_renewal')
    if (isinstance(renewal, Mapping)
            and renewal.get('reason') == 'observed_model_mismatch'):
        return False, f'author_receipt_model_mismatch:{raw_path}'
    seats = payload.get('seats')
    exec_seats = seats.get('execution') if isinstance(seats, Mapping) else None
    if not isinstance(exec_seats, list) or len(exec_seats) != 1:
        return False, f'author_receipt_invalid_exec_seats:{raw_path}'
    seat = exec_seats[0]
    if not isinstance(seat, Mapping):
        return False, f'author_receipt_invalid_seat:{raw_path}'
    role = seat.get('role')
    if not isinstance(role, str) or role.strip() not in _VALID_EXEC_ROLES:
        return False, f'author_receipt_invalid_role:{raw_path}'
    role_norm = role.strip()
    profile_id = seat.get('profile_id')
    if not isinstance(profile_id, str) or not profile_id.strip():
        return False, f'author_receipt_invalid_profile:{raw_path}'
    family = _normalize_family(seat.get('family'))
    if not family or family in UNKNOWN_FAMILY_SENTINELS:
        return False, f'author_receipt_missing_family:{raw_path}'
    ran_seat_role = execution.get('ran_seat_role')
    if ran_seat_role is not None:
        if not isinstance(ran_seat_role, str) or ran_seat_role.strip() != role_norm:
            return False, f'author_receipt_ran_role_mismatch:{raw_path}'
    exec_seat_obj = execution.get('executed_seat')
    if isinstance(exec_seat_obj, Mapping):
        exec_role = exec_seat_obj.get('role')
        if exec_role is not None and str(exec_role).strip() != role_norm:
            return False, f'author_receipt_invalid_role:{raw_path}'
        exec_profile = exec_seat_obj.get('profile_id')
        if exec_profile is not None and str(exec_profile).strip() != profile_id.strip():
            return False, f'author_receipt_invalid_profile:{raw_path}'
    if not _author_receipt_wp_matches(payload, wp_id):
        return False, f'author_receipt_wp_mismatch:{raw_path}'
    return True, ''


def _validate_author_binding(raw_path: str, binding: Any, payload: Mapping[str, Any]) -> tuple[bool, str]:
    """Verify one trusted per-author binding against the original receipt bytes."""
    if not isinstance(binding, Mapping):
        return False, f'author_binding_invalid:{raw_path}'
    try:
        receipt_sha = _sha256_file(Path(raw_path))
    except OSError:
        return False, f'author_receipt_unreadable:{raw_path}'
    bound_receipt = binding.get('receipt_sha256')
    if not isinstance(bound_receipt, str) or bound_receipt.strip().lower() != receipt_sha:
        return False, f'author_binding_receipt_sha_mismatch:{raw_path}'
    prompt = payload.get('prompt')
    prompt_sha = prompt.get('sha256') if isinstance(prompt, Mapping) else None
    bound_prompt = binding.get('prompt_sha256')
    if not isinstance(bound_prompt, str) or not bound_prompt.strip():
        return False, f'author_binding_prompt_sha_missing:{raw_path}'
    if not isinstance(prompt_sha, str) or prompt_sha.strip().lower() != bound_prompt.strip().lower():
        return False, f'author_binding_prompt_sha_mismatch:{raw_path}'
    anchor = binding.get('code_anchor')
    if not isinstance(anchor, str) or not _HEX40_RE.match(anchor.strip().lower()):
        return False, f'author_binding_invalid_code_anchor:{raw_path}'
    anchor_norm = anchor.strip().lower()
    for key in ('code_anchor', 'code_anchor_commit'):
        explicit = payload.get(key)
        if explicit is None:
            continue
        if not isinstance(explicit, str) or explicit.strip().lower() != anchor_norm:
            return False, f'author_binding_code_anchor_mismatch:{raw_path}'
    return True, ''


def _validate_author_bindings(
    spec: Mapping[str, Any],
    payloads: list[tuple[str, Mapping[str, Any]]],
) -> tuple[bool, str]:
    """Trusted author_bindings list, one entry per author in ``authors`` order."""
    bindings = spec.get('author_bindings')
    if bindings is None:
        return False, 'missing_author_bindings'
    if not isinstance(bindings, (list, tuple)) or len(bindings) != len(payloads):
        return False, 'invalid_author_bindings'
    for (raw_path, payload), binding in zip(payloads, bindings):
        ok, reason = _validate_author_binding(raw_path, binding, payload)
        if not ok:
            return False, reason
    return True, ''


def _extract_author_families(spec: Mapping[str, Any], wp_id: str | None = None) -> tuple[bool, set[str], str]:
    families: set[str] = set()
    for fam in spec.get('extra_families') or ():
        norm = _normalize_family(fam)
        if not norm:
            return False, set(), 'invalid_extra_family'
        families.add(norm)
    authors = spec.get('authors') or ()
    if not authors:
        return False, set(), 'missing_authors'
    payloads: list[tuple[str, Mapping[str, Any]]] = []
    for raw_path in authors:
        path = Path(raw_path)
        if not path.is_file():
            return False, set(), f'author_receipt_missing:{raw_path}'
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError, UnicodeError):
            return False, set(), f'author_receipt_unreadable:{raw_path}'
        if not isinstance(payload, Mapping):
            return False, set(), f'author_receipt_not_mapping:{raw_path}'
        ok, reason = _validate_author_receipt_payload(payload, raw_path, wp_id)
        if not ok:
            return False, set(), reason
        exec_seats = payload['seats']['execution']
        for seat in exec_seats:
            if not isinstance(seat, Mapping):
                return False, set(), f'author_receipt_invalid_seat:{raw_path}'
            norm = _normalize_family(seat.get('family'))
            if not norm:
                return False, set(), f'author_receipt_missing_family:{raw_path}'
            families.add(norm)
        extracted = dgg.extract_author_taint_families(payload)
        for fam in extracted:
            norm = _normalize_family(fam)
            if not norm or norm in UNKNOWN_FAMILY_SENTINELS:
                return False, set(), f'author_receipt_invalid_family:{raw_path}'
            families.add(norm)
        payloads.append((str(raw_path), payload))
    ok, reason = _validate_author_bindings(spec, payloads)
    if not ok:
        return False, set(), reason
    return True, families, ''
