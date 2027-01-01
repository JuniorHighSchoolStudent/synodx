"""Escalation attempt handoff prompt assembly (Layer 4)."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.dispatch.escalation_workspace import _capture_escalation_workspace_state, _check_escalation_workspace, _escalation_hold, _git_capture_bytes


def _is_git_workspace(exec_root) -> bool:
    marker = Path(exec_root) / '.git'
    if marker.is_file():
        return True
    return marker.is_dir() and (marker / 'HEAD').is_file()


def _resolve_git_toplevel(exec_root, *, run_subprocess=None) -> Path | None:
    if exec_root is None:
        return None
    try:
        runner = subprocess.run if run_subprocess is None else run_subprocess
        res = runner(
            ['git', '-C', str(exec_root), 'rev-parse', '--show-toplevel'],
            capture_output=True, text=True, timeout=runtime_timeout("GIT_DIFF"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if res.returncode != 0:
        return None
    raw = (res.stdout or '').strip()
    return Path(raw) if raw else None


def _maybe_capture_baseline_state(
    state, plan, total_steps, *, run_subprocess=None,
    capture_workspace_state_fn=None,
):
    if total_steps <= 1:
        return None
    exec_root = state.get('exec_root') or state.get('root')
    git_root = _resolve_git_toplevel(exec_root, run_subprocess=run_subprocess)
    state['escalation_git_root'] = git_root
    if git_root is None:
        return None
    capture_fn = (_capture_escalation_workspace_state
                  if capture_workspace_state_fn is None
                  else capture_workspace_state_fn)
    kw = {'run_subprocess': run_subprocess} if run_subprocess is not None else {}
    return capture_fn(git_root, **kw)


def _append_handoff_summary(state, attempt_index, exec_seat, receipt) -> None:
    execution = receipt.get('execution')
    execution = execution if isinstance(execution, Mapping) else {}
    verification = receipt.get('verification')
    verification = verification if isinstance(verification, Mapping) else {}
    verify_text = ('none' if not verification else
                   f"{verification.get('status')}/{verification.get('exit_code')}")
    summary = (f"- Attempt {attempt_index}: {exec_seat.get('role')} "
               f"{exec_seat.get('pool')}:{exec_seat.get('model')} "
               f"semantic={execution.get('semantic_state')} "
               f"error={execution.get('error_code')} verify={verify_text}")
    state.setdefault('handoff_summaries', []).append(summary)


def _escalation_diff_stat(
    exec_root, baseline_head, allowed_paths, *, run_subprocess=None,
) -> str:
    if not baseline_head or not allowed_paths:
        return ''
    raw = _git_capture_bytes(
        exec_root, 'diff', '--stat', str(baseline_head), '--', *allowed_paths,
        run_subprocess=run_subprocess)
    if raw is None:
        return ''
    return raw.decode('utf-8', errors='replace').strip()


def _truncate_head_tail(body: str, room: int, *, tail_ratio: float) -> str:
    """Asymmetric head+tail truncation per HarnessTax Rule 3 (e.g. 25% head / 75% tail)."""
    if room <= 0:
        return ""
    if len(body) <= room:
        return body
    if room < 80:
        return body[-room:] if tail_ratio >= 0.5 else body[:room]
    omitted_est = len(body) - room
    marker = f"\n...[truncated {omitted_est} chars]...\n"
    usable = room - len(marker)
    if usable <= 16:
        return body[-room:] if tail_ratio >= 0.5 else body[:room]
    tail_len = max(8, min(usable - 8, int(round(usable * tail_ratio))))
    head_len = usable - tail_len
    actual_omitted = len(body) - head_len - tail_len
    exact_marker = f"\n...[truncated {actual_omitted} chars]...\n"
    if len(exact_marker) > len(marker):
        diff = len(exact_marker) - len(marker)
        if tail_len > head_len:
            tail_len = max(4, tail_len - diff)
        else:
            head_len = max(4, head_len - diff)
        exact_marker = f"\n...[truncated {len(body) - head_len - tail_len} chars]...\n"
    return body[:head_len] + exact_marker + body[-tail_len:]


def _rebuild_handoff_prompt(
    state, changed_paths, receipt, baseline_state, *, run_subprocess=None,
) -> str:
    policy = state.get('cascade_policy')
    policy = policy if isinstance(policy, Mapping) else {}
    try:
        max_chars = int(policy.get('handoff_max_chars', 4000))
    except (TypeError, ValueError):
        max_chars = 4000
    if max_chars <= 0:
        max_chars = 4000
    git_root = state.get('escalation_git_root') or state.get('exec_root') or state.get('root')
    baseline_head = (baseline_state.get('head')
                     if isinstance(baseline_state, Mapping) else None)
    allowed = sorted(changed_paths)
    stat_text = _escalation_diff_stat(
        git_root, baseline_head, allowed, run_subprocess=run_subprocess)
    verification = receipt.get('verification')
    verification = verification if isinstance(verification, Mapping) else {}
    excerpt = verification.get('output_excerpt')
    excerpt = excerpt if isinstance(excerpt, str) else ''
    sections = []
    summaries = state.get('handoff_summaries') or []
    if summaries:
        sections.append(('Previous attempts:', '\n'.join(summaries)))
    if stat_text:
        sections.append(('Diff stat:', stat_text))
    if excerpt:
        sections.append(('Verification output:', excerpt))
    block = '## Prior Attempt Handoff (Escalated)'
    for title, body in sections:
        body = str(body).strip()
        if not body:
            continue
        prefix = f"\n{title}\n"
        room = max_chars - len(block) - len(prefix)
        if room <= 0:
            break
        if len(body) > room:
            ratio = 0.75 if title == 'Verification output:' else 0.25
            body = _truncate_head_tail(body, room, tail_ratio=ratio)
        block += prefix + body
    if len(block) > max_chars:
        block = block[:max_chars]
    base_prompt = state.get('base_prompt')
    if not isinstance(base_prompt, str):
        base_prompt = state.get('prompt') if isinstance(state.get('prompt'), str) else ''
    state['prompt'] = base_prompt + ('\n\n' if base_prompt else '') + block
    return block


def _prepare_escalation_handoff(
    receipt, state, selection, trace, attempt_index, exec_seat, code, *,
    run_subprocess=None, capture_workspace_state_fn=None,
):
    _append_handoff_summary(state, attempt_index, exec_seat, receipt)
    exec_root = state.get('exec_root') or state.get('root')
    git_root = state.get('escalation_git_root') or exec_root
    baseline_state = state.get('baseline_workspace_state')
    if baseline_state is None:
        if state.get('resolved_ws'):
            return _escalation_hold(
                'escalation_snapshot_unverifiable',
                'baseline workspace snapshot unavailable for declared write set')
        _rebuild_handoff_prompt(
            state, set(), receipt, {}, run_subprocess=run_subprocess)
        trace['handoff_injected'] = True
        trace['touched_paths'] = []
        return None
    capture_fn = (_capture_escalation_workspace_state
                  if capture_workspace_state_fn is None
                  else capture_workspace_state_fn)
    kw = {'run_subprocess': run_subprocess} if run_subprocess is not None else {}
    after_state = capture_fn(git_root, **kw)
    hold, changed = _check_escalation_workspace(
        git_root, baseline_state, after_state, state.get('resolved_ws'),
        run_subprocess=run_subprocess)
    if hold is not None:
        return hold
    _rebuild_handoff_prompt(
        state, changed, receipt, baseline_state,
        run_subprocess=run_subprocess)
    trace['handoff_injected'] = True
    trace['touched_paths'] = sorted(changed)
    return None
