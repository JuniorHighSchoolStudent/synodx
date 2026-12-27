"""Extracted submodule ``dispatch_cmd_dispatch_loop_ext`` from ``dispatch_command.py``."""

import hashlib
import json
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from synodx.interfaces.governance import dispatch_governance_gate as dgg
from synodx.policy.routing.user_selection_policy import (
    SelectionPolicyError,
    UNKNOWN_FAMILY_SENTINELS,
    normalize_family_tokens,
)
from synodx.orchestration.dispatch import escalation_handoff as _eh, escalation_workspace as _ew

from synodx.interfaces.cli.dispatch_cmd_constants import (
    _audit_expected_verdict,
    _audit_required_text,
)


_append_handoff_summary = _eh._append_handoff_summary


def _git_capture_bytes(work_dir, *args, run_subprocess=None):
    return _ew._git_capture_bytes(work_dir, *args, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _commit_changed_paths(exec_root, old_head, new_head, *, run_subprocess=None):
    return _ew._commit_changed_paths(
        exec_root, old_head, new_head, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _check_escalation_workspace(exec_root, baseline_state, after_state,
                                resolved_ws, *, run_subprocess=None):
    return _ew._check_escalation_workspace(
        exec_root, baseline_state, after_state, resolved_ws, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _resolve_git_toplevel(exec_root, *, run_subprocess=None) -> Path | None:
    return _eh._resolve_git_toplevel(exec_root, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _escalation_diff_stat(exec_root, baseline_head, allowed_paths, *,
                          run_subprocess=None) -> str:
    return _eh._escalation_diff_stat(
        exec_root, baseline_head, allowed_paths, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _rebuild_handoff_prompt(state, changed_paths, receipt, baseline_state, *,
                            run_subprocess=None) -> str:
    return _eh._rebuild_handoff_prompt(
        state, changed_paths, receipt, baseline_state, run_subprocess=subprocess.run if run_subprocess is None else run_subprocess)


def _audit_request_fields(args) -> dict:
    role = _audit_required_text(
        getattr(args, 'audit_exec_seat', None), 'invalid_audit_seat_role')
    expected = _audit_expected_verdict(role)
    pool_raw = getattr(args, 'audit_seat_pool', None)
    model_raw = getattr(args, 'audit_seat_model', None)
    pool = (pool_raw.strip() if isinstance(pool_raw, str)
            and pool_raw.strip() and pool_raw.strip() != 'auto' else None)
    model = (model_raw.strip() if isinstance(model_raw, str)
             and model_raw.strip() else None)
    if model is not None and pool is None:
        raise ValueError('audit_seat_pool_required')
    if getattr(args, 'raw_output', None) is None:
        raise ValueError('audit_raw_output_required')
    if getattr(args, 'wp_audit_receipt', None) is None:
        raise ValueError('audit_wp_receipt_required')
    wp_id = _audit_required_text(getattr(args, 'wp_id', None), 'wp_id_required')
    slice_id = _audit_required_text(getattr(args, 'slice_id', None), 'slice_id_required')
    code_anchor = _audit_required_text(
        getattr(args, 'code_anchor', None), 'invalid_code_anchor')
    if re.fullmatch(r'[0-9a-f]{40}', code_anchor) is None:
        raise ValueError('invalid_code_anchor')
    return {'role': role, 'expected': expected, 'pool': pool, 'model': model,
            'wp_id': wp_id, 'slice_id': slice_id, 'code_anchor': code_anchor}


def _normalize_audit_families(values) -> set[str]:
    if values is None or isinstance(values, (list, tuple, set, frozenset)) and not values:
        return set()
    try:
        tokens = normalize_family_tokens(values)
    except SelectionPolicyError:
        raise ValueError('audit_family_invalid') from None
    out = {token.lower() for token in tokens}
    if not out or any(token in UNKNOWN_FAMILY_SENTINELS for token in out):
        raise ValueError('audit_family_invalid')
    return out


def _audit_author_receipts(args) -> tuple[set[str], list[dict]]:
    """Validate --author-receipt files and extract the complete author taint set."""
    from synodx.interfaces.cli import dispatch_audit_wave as daw
    families: set[str] = set()
    rows: list[dict] = []
    wp_id = getattr(args, 'wp_id', None)
    for raw in getattr(args, 'author_receipt', None) or ():
        try:
            path = Path(raw)
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            payload = json.loads(data.decode('utf-8'))
        except (OSError, ValueError, UnicodeError):
            raise ValueError('audit_author_receipt_invalid') from None
        if not isinstance(payload, Mapping):
            raise ValueError('audit_author_receipt_invalid')
        ok, _reason = daw._validate_author_receipt_payload(payload, path, wp_id)
        if not ok:
            raise ValueError('audit_author_receipt_invalid')
        renewal = payload.get('evidence_renewal')
        if (isinstance(renewal, Mapping)
                and renewal.get('reason') == 'observed_model_mismatch'):
            raise ValueError('audit_author_receipt_invalid')
        extracted = {
            fam.strip().lower()
            for fam in dgg.extract_author_taint_families(payload)
            if isinstance(fam, str) and fam.strip()
        }
        if not extracted or any(fam in UNKNOWN_FAMILY_SENTINELS for fam in extracted):
            raise ValueError('audit_author_receipt_invalid')
        families.update(extracted)
        rows.append({'path': str(path), 'sha256': digest,
                     'extracted_families': sorted(extracted)})
    return families, rows
