"""Advisory seat planning, budget settlement and cap handling (Layer 6)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from synodx.interfaces.cli import dispatch_command as dc
from synodx.policy.config import layered_config_manager as lcm
from synodx.interfaces.cli.audit_wave_validation import _req_attr, _validate_request_entry

def _advisory_allowed_roles(effective: Mapping[str, Any]) -> set[str]:
    try:
        count = int(effective.get('advisory_seat_count') or 0)
    except (TypeError, ValueError):
        count = 0
    return {f'ADVISORY-{index}' for index in range(1, max(0, count) + 1)}


def _effective_policy_digest(view: Mapping[str, Any]) -> str:
    try:
        return lcm.compute_effective_governance_policy_digest(view)
    except (lcm.LayeredConfigError, KeyError, TypeError):
        pass
    effective = view.get('effective') if isinstance(view, Mapping) else None
    if isinstance(effective, Mapping):
        try:
            return lcm.compute_effective_governance_policy_digest(effective)
        except (lcm.LayeredConfigError, KeyError, TypeError):
            pass
    return dc.compute_effective_governance_policy_digest(view)


def _set_req_attr(req: Any, name: str, value: Any) -> Any:
    if isinstance(req, Mapping):
        updated = dict(req)
        updated[name] = value
        return updated
    setattr(req, name, value)
    return req


def _read_task_summary(task_path: Path, max_lines: int = 20, max_chars: int = 1000) -> str:
    try:
        raw = task_path.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return ''
    lines = [line.rstrip() for line in raw.splitlines() if line.strip()][:max_lines]
    summary = '\n'.join(lines).strip()
    if len(summary) > max_chars:
        summary = summary[:max_chars].rstrip() + '\n...'
    return summary


def _plan_advisory_task_file(
    wp_id: str,
    role: str,
    req: Any,
    seen_outputs: set[str],
) -> tuple[str, str]:
    """Plan an advisory task file path and content without writing to disk."""
    anchor = (
        _req_attr(req, 'raw_output')
        or _req_attr(req, 'receipt')
        or _req_attr(req, 'wp_audit_receipt')
        or _req_attr(req, 'task_file')
    )
    out_dir = Path(str(anchor)).parent
    suffix = role.lower().replace('_', '-')
    base_stem = f'{wp_id.lower()}-{suffix}-advisory-task'
    candidate = out_dir / f'{base_stem}.md'
    index = 1
    while (str(candidate.resolve()) in seen_outputs) or candidate.exists():
        candidate = out_dir / f'{base_stem}-{index}.md'
        index += 1
    orig_task_raw = str(_req_attr(req, 'task_file') or '').strip()
    orig_summary = _read_task_summary(Path(orig_task_raw)) if orig_task_raw else ''
    lines = [
        f'# Advisory Audit Task: {wp_id} ({role})',
        '',
        '## Seat Contract',
        f'- `wp_id`: `{wp_id}`',
        f'- `seat_role`: `{role}`',
        '- `voting_weight`: `0`',
        '- `advisory_only`: `true`',
        '- 本席为 0 票权只读咨询席，不参与正式法定 quorum 计票；请勿输出正式投票行的 `VERDICT:`。',
        '- **第 1 行输出协议（必遵）**：回复第 1 行必须输出 `ADVISORY_VERDICT: PASS|CLEAR|CONCERNS` 之一（例如 `ADVISORY_VERDICT: CLEAR`）。',
        '',
        '## Reference Task',
        f'- `source_task_file`: `{orig_task_raw}`',
    ]
    if orig_summary:
        lines.extend([
            '',
            '### Reference Summary (for context only; follow the advisory output protocol above)',
            '```text',
            orig_summary,
            '```',
        ])
    seen_outputs.add(str(candidate.resolve()))
    return str(candidate), '\n'.join(lines) + '\n'


def _write_advisory_task_file(
    wp_id: str,
    role: str,
    req: Any,
    seen_outputs: set[str],
) -> str:
    candidate_str, content = _plan_advisory_task_file(wp_id, role, req, seen_outputs)
    candidate = Path(candidate_str)
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_text(content, encoding='utf-8')
    return candidate_str


def _materialize_advisory_task_files(pending: Mapping[str, Mapping[str, Any]]) -> None:
    """Write all planned advisory task files after preflight passes; rollback on error."""
    written: list[Path] = []
    try:
        for state in pending.values():
            for req in state['spec']['requests'].values():
                planned = _req_attr(req, '_planned_advisory_task')
                if not planned:
                    continue
                path_str, content = planned
                target = Path(path_str)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding='utf-8')
                written.append(target)
    except Exception:
        for path in written:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _clone_request_for_advisory(wp_id: str, req: Any, role: str, seen_outputs: set[str]) -> Any:
    cloned = copy.deepcopy(req)
    cloned = _set_req_attr(cloned, 'audit_exec_seat', role)
    suffix = role.lower().replace('_', '-')
    for attr in ('raw_output', 'receipt', 'wp_audit_receipt'):
        value = _req_attr(cloned, attr)
        if value is None or not str(value).strip():
            continue
        path = Path(str(value))
        candidate = path.with_name(f'{path.stem}-{suffix}{path.suffix}')
        index = 1
        while (str(candidate.resolve()) in seen_outputs) or candidate.exists():
            candidate = path.with_name(f'{path.stem}-{suffix}-{index}{path.suffix}')
            index += 1
        cloned = _set_req_attr(cloned, attr, str(candidate))
    advisory_task, content = _plan_advisory_task_file(wp_id, role, cloned, seen_outputs)
    cloned = _set_req_attr(cloned, 'task_file', advisory_task)
    cloned = _set_req_attr(cloned, '_planned_advisory_task', (advisory_task, content))
    return cloned


def _add_auto_advisory_requests(
    wp_id: str,
    requests: dict[str, Any],
    sample_req: Any,
    advisory_roles: set[str],
    effective: Mapping[str, Any],
    seen_outputs: set[str],
) -> bool:
    """Synthesize per-role advisory requests when enabled and none were supplied."""
    if advisory_roles or effective.get('advisory_seats_enabled') is not True:
        return False
    for role in sorted(_advisory_allowed_roles(effective)):
        if role in requests:
            continue
        candidate = _clone_request_for_advisory(wp_id, sample_req, role, seen_outputs)
        ok, reason = _validate_request_entry(wp_id, role, candidate, seen_outputs)
        if not ok:
            raise ValueError(f'{wp_id}:{reason}')
        requests[role] = candidate
        advisory_roles.add(role)
    return True


def _update_formal_expected_cost(state: dict[str, Any], seats_iter: Any) -> None:
    state['formal_expected_cost'] = float(state.get('inherited_exec_cost', 0.0)) + sum(
        float(seat.get('credit_multiplier') or 0.0) for seat in seats_iter
    )


def _advisory_budget_remaining(state: Mapping[str, Any]) -> float:
    return max(0.0, state['formal_expected_cost'] * state['advisory_paid_cost_cap_ratio']
               - state['spent_advisory_cost'] - state['locked_advisory_cost'])


def _record_advisory_attempt_settlement(
    state: dict[str, Any], role: str, seat_cost: float, result_dict: Mapping[str, Any],
) -> None:
    state['locked_advisory_costs'].pop(role, 0.0)
    state['locked_advisory_cost'] = sum(state['locked_advisory_costs'].values())
    spawned = result_dict.get('process_spawned')
    if spawned is True or (spawned is None and result_dict.get('status') == 'completed'):
        attempt_id = result_dict.get('attempt_id')
        if attempt_id is None:
            attempt_id = f'{role}:{id(result_dict)}'
        state['spent_advisory_attempts'].setdefault(attempt_id, float(seat_cost))
        state['spent_advisory_cost'] = sum(state['spent_advisory_attempts'].values())


def _cap_exceeded(result: Any) -> bool:
    if not isinstance(result, Mapping):
        return False
    code = 'advisory_paid_cost_cap_exceeded'
    return any(code in str(result.get(key) or '') for key in ('hold', 'error', 'reasons'))


def _optional_cap_omitted(result: Any) -> bool:
    if not isinstance(result, Mapping):
        return False
    allocation = result.get('allocation') or {}
    diagnostics = result.get('selection_diagnostics') or allocation.get('selection_diagnostics') or {}
    return (diagnostics.get('advisory_cap_omitted') is True
            or 'advisory_paid_cost_cap_exceeded' in str(diagnostics))


def _confirm_optional_cap(
    state, role, excluded, busy, limits, selection, *, select_for_state_fn=None,
):
    if select_for_state_fn is None:
        raise ValueError("select_for_state_fn_required")
    if _optional_cap_omitted(selection) or _cap_exceeded(selection):
        return True
    probe_state = dict(state)
    probe_state['advisory_role_sources'] = {**state['advisory_role_sources'], role: 'explicit_required'}
    confirmed = select_for_state_fn(
        probe_state, (), excluded, busy, limits, strict=True, advisory_role=role)
    return _cap_exceeded(confirmed) or _optional_cap_omitted(confirmed)


def _handle_advisory_cap(state: dict[str, Any], role: str) -> None:
    if state.get('advisory_role_sources', {}).get(role, 'optional') == 'optional':
        if role in state['remaining_advisory_roles']:
            state['remaining_advisory_roles'].remove(role)
        if role not in state['omitted_optional_advisory_roles']:
            state['omitted_optional_advisory_roles'].append(role)
    else:
        state['advisory_cap_hold'] = 'advisory_paid_cost_cap_exceeded'
        if 'advisory_paid_cost_cap_exceeded' not in state['reasons']:
            state['reasons'].append('advisory_paid_cost_cap_exceeded')
