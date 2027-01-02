"""Dispatch task input: UTF-8 prompt loading and inline-material composition."""

import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from synodx.orchestration.dispatch.dispatch_executor_profile import (
    effective_entry,
    resolve_entry_for_mode,
    resolve_executor_input_limits,
)
from synodx.policy.context.context_compiler import compile_context
from synodx.policy.routing.user_selection_policy import DEFAULT_PACKAGED_CONTEXT_MAX_BYTES

from synodx.orchestration.dispatch.dispatch_prompt_helpers import (
    _EMPTY_TREE_SHA,
    _base_blob_offenders,
    _batch_check_blob_bytes,
    _normalize_write_set,
    _packaged_fail,
    _parse_diff_tree_entries,
    _read_repo_blobs,
    _resolve_base_commit,
    _verify_git_commit,
    DispatchPromptError,
    load_task_prompt,
    material_record,
    compose_prompt,
    compose_prompt_with_blocks,
)

from synodx.orchestration.dispatch import (
    dispatch_prompt_helpers as _dispatch_prompt_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _stream_anchored_diff(root: Path, base_sha: str, anchor_sha: str,
                          norm_write_set: Sequence[str],
                          remaining_bytes: int) -> tuple[bytes | None, str | None]:
    if base_sha == _EMPTY_TREE_SHA:
        cmd = [
            'git', '-C', str(root), '--literal-pathspecs', '-c', 'core.quotepath=false',
            'diff-tree', '-p', '--root', '--no-commit-id', '--no-ext-diff',
            '--no-textconv', '--no-color', anchor_sha,
        ]
    else:
        cmd = [
            'git', '-C', str(root), '--literal-pathspecs', '-c', 'core.quotepath=false',
            'diff', '--no-ext-diff', '--no-textconv', '--no-color', base_sha, anchor_sha,
        ]
    if norm_write_set:
        cmd.extend(['--', *norm_write_set])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    try:
        chunks: list[bytes] = []
        total = 0
        limit = max(0, remaining_bytes) + 1
        while total < limit:
            chunk = proc.stdout.read(min(8192, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        diff_bytes = b''.join(chunks)
        if len(diff_bytes) > remaining_bytes:
            proc.kill()
            proc.wait()
            return None, 'packaged_context_exceeds_byte_limit'
        proc.communicate()
        if proc.returncode != 0 or b'\x00' in diff_bytes:
            return None, 'packaged_context_unsupported_object'
        try:
            diff_bytes.decode('utf-8')
        except UnicodeDecodeError:
            return None, 'packaged_context_unsupported_object'
        return diff_bytes, None
    finally:
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def build_packaged_repo_context(
    project_root: Path | str,
    *,
    code_anchor: str,
    base_commit: str | None = None,
    write_set: Sequence[str] | None = None,
    max_bytes: int = DEFAULT_PACKAGED_CONTEXT_MAX_BYTES,
    max_files: int = 20,
) -> dict:
    """Build deterministic, in-memory git diff + blob context within byte/file caps."""
    root = Path(project_root)
    anchor_sha = _verify_git_commit(root, code_anchor)
    if anchor_sha is None:
        return _packaged_fail('packaged_context_invalid_commit')
    resolved_base, merge_mode = _resolve_base_commit(root, anchor_sha, base_commit)
    if resolved_base is None:
        return _packaged_fail('packaged_context_invalid_commit')
    norm_ws, bad_ws = _normalize_write_set(write_set)
    if norm_ws is None:
        return _packaged_fail('packaged_context_unsupported_object',
                              unsupported_object=True, offending_paths=bad_ws)
    if resolved_base == _EMPTY_TREE_SHA:
        dt_cmd = [
            'git', '-C', str(root), '--literal-pathspecs', '-c', 'core.quotepath=false',
            'diff-tree', '--root', '-r', '-M', '-z', '--no-commit-id', anchor_sha,
        ]
    else:
        dt_cmd = [
            'git', '-C', str(root), '--literal-pathspecs', '-c', 'core.quotepath=false',
            'diff-tree', '-r', '-M', '-z', '--no-commit-id', resolved_base, anchor_sha,
        ]
    if norm_ws:
        dt_cmd.extend(['--', *norm_ws])
    dt_proc = subprocess.run(dt_cmd, capture_output=True, check=False)
    parsed = _parse_diff_tree_entries(dt_proc.stdout) if dt_proc.returncode == 0 else None
    if parsed is None:
        return _packaged_fail('packaged_context_invalid_commit')
    if parsed['unsupported']:
        return _packaged_fail('packaged_context_unsupported_object',
                              unsupported_object=True, offending_paths=parsed['unsupported'])
    bad_base = _base_blob_offenders(root, resolved_base, parsed['base_blobs'])
    if bad_base:
        return _packaged_fail('packaged_context_unsupported_object',
                              unsupported_object=True, offending_paths=bad_base)
    if parsed['file_count'] > max_files:
        return _packaged_fail('packaged_context_exceeds_file_limit',
                              overflow=True, file_count=parsed['file_count'])
    snapshot_bytes, bad_objs = _batch_check_blob_bytes(root, anchor_sha, parsed['blob_paths'])
    if snapshot_bytes is None:
        return _packaged_fail('packaged_context_unsupported_object',
                              unsupported_object=True, offending_paths=bad_objs)
    if snapshot_bytes > max_bytes:
        return _packaged_fail('packaged_context_exceeds_byte_limit', overflow=True)
    blob_blocks, bad_blobs = _read_repo_blobs(root, anchor_sha, parsed['blob_paths'])
    if blob_blocks is None:
        return _packaged_fail('packaged_context_unsupported_object',
                              unsupported_object=True, offending_paths=bad_blobs)
    diff_bytes, diff_err = _stream_anchored_diff(
        root, resolved_base, anchor_sha, norm_ws, max_bytes - snapshot_bytes)
    if diff_bytes is None:
        return _packaged_fail(
            diff_err or 'packaged_context_unsupported_object',
            overflow=(diff_err == 'packaged_context_exceeds_byte_limit'),
            unsupported_object=(diff_err == 'packaged_context_unsupported_object'),
        )
    diff_rec = {
        'kind': 'anchored_diff',
        'path': f'anchored-diff:{resolved_base[:12]}..{anchor_sha[:12]}',
        'code_anchor': anchor_sha,
        'base_commit': resolved_base,
        'write_set': list(norm_ws),
        'sha256': hashlib.sha256(diff_bytes).hexdigest(),
        'bytes': len(diff_bytes),
    }
    blocks = [(diff_rec, diff_bytes.decode('utf-8')), *blob_blocks]
    return {
        'ok': True, 'overflow': False, 'unsupported_object': False, 'reason': None,
        'blocks': blocks, 'materials': [rec for rec, _ in blocks],
        'summary': {
            'mode': 'packaged_repo', 'code_anchor': anchor_sha,
            'base_commit': resolved_base, 'merge_base_mode': merge_mode,
            'file_count': parsed['file_count'], 'deleted_paths': parsed['deleted_paths'],
            'diff_bytes': len(diff_bytes), 'snapshot_bytes': snapshot_bytes,
            'total_bytes': snapshot_bytes + len(diff_bytes),
            'context_completeness': ('write_set_scoped' if norm_ws else 'commit_diff_scoped'),
            'omitted_refs_note': ('Packaged diff and blobs are scoped to write_set only.'
                                  if norm_ws else 'Packaged diff and blobs are scoped to commit diff only.'),
        },
    }


def evaluate_executor_prompt_budget(
    ask_profile: Mapping,
    prompt_text: str,
    policy_max_bytes: int | None,
    *,
    allow_attachment_offload: bool = True,
) -> dict:
    """Evaluate prompt size against the resolved ask-mode executor protocol limits."""
    resolved = resolve_entry_for_mode(ask_profile, 'ask') or dict(ask_profile)
    final_entry, _ = effective_entry(resolved)
    limits = resolve_executor_input_limits(final_entry, mode='ask')
    char_count = len(prompt_text)
    utf8_bytes = len(prompt_text.encode('utf-8'))
    att = limits['attachment_delivery']
    argv = [str(part) for part in (final_entry.get('argv_template') or ())]
    has_auto_offload = any(
        argv[i] == '--delivery-mode' and argv[i + 1] == 'auto'
        for i in range(len(argv) - 1)
    )
    att_count = att.get('max_attachment_count')
    valid_att_count = (
        isinstance(att_count, int) and not isinstance(att_count, bool)
        and att_count >= 1
    )
    if (final_entry.get('stdin_mode') == 'prompt' and att.get('supported') is True
            and allow_attachment_offload is True
            and valid_att_count and has_auto_offload):
        channel = 'stdin_auto_offload'
        caps = [v for v in (policy_max_bytes, att.get('max_attachment_bytes'),
                            att.get('max_total_attachment_bytes')) if v is not None]
        max_bytes = min(caps) if caps else None
        max_chars = None
    else:
        channel = 'inline_prompt'
        caps = [v for v in (policy_max_bytes, limits.get('max_input_bytes'))
                if v is not None]
        max_bytes = min(caps) if caps else None
        max_chars = limits.get('max_input_chars')
    over_bytes = max_bytes is not None and utf8_bytes > max_bytes
    over_chars = max_chars is not None and char_count > max_chars
    fits = not (over_bytes or over_chars)
    return {
        'fits': fits,
        'reason': None if fits else 'packaged_context_exceeds_executor_limit',
        'delivery_channel': channel,
        'char_count': char_count,
        'utf8_bytes': utf8_bytes,
        'effective_max_bytes': max_bytes,
        'effective_max_chars': max_chars,
    }


def prompt_record(prompt_text: str, task_file) -> dict:
    raw = prompt_text.encode('utf-8')
    return {'task_file': str(task_file), 'sha256': hashlib.sha256(raw).hexdigest(),
            'bytes': len(raw)}


def reply_record(reply_text: str, output_file=None) -> dict:
    raw = (reply_text or '').encode('utf-8')
    record = {'file': None if output_file is None else str(output_file),
              'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw)}
    return record


def write_reply(output_file, reply_text: str) -> None:
    target = Path(output_file)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (reply_text or '').encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(prefix='.reply-', suffix='.tmp', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(raw)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def dump_json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2,
                       default=_json_default) + '\n').encode('utf-8')


def _json_default(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')


_WP_CLARITY_SCHEMA = 'wp-clarity-diagnostics/1'


_WP_CLARITY_MAX_LEAN_FILES = 8


_WP_CLARITY_MAX_PROMPT_CHARS = 12000


def _classify_write_set_clarity(
    write_set,
) -> tuple[str, int | None, bool | None, int, list[str]]:
    if write_set is None:
        return 'unknown', None, None, 0, ['write_set_unknown']
    if isinstance(write_set, (str, bytes)) or not isinstance(
        write_set, (Sequence, set, frozenset)
    ):
        raise TypeError('write_set must be a sequence or set of paths')
    unique: set[str] = set()
    for item in write_set:
        if not isinstance(item, str):
            raise TypeError('write_set entries must be strings')
        cleaned = item.strip().replace('\\', '/')
        if cleaned:
            unique.add(cleaned)
    count = len(unique)
    if count == 0:
        return 'empty', 0, False, 0, ['write_set_empty']
    if count <= _WP_CLARITY_MAX_LEAN_FILES:
        return 'known', count, True, 50, []
    return 'known', count, False, 35, ['write_set_too_wide']


def evaluate_wp_clarity_score(
    prompt_text: str | None,
    *,
    write_set=None,
    verify_cmd: str | None = None,
) -> dict:
    """Pure read-only Lean-WP clarity diagnostic without echoing raw inputs."""
    if prompt_text is not None and not isinstance(prompt_text, str):
        raise TypeError('prompt_text must be str or None')
    if verify_cmd is not None and not isinstance(verify_cmd, str):
        raise TypeError('verify_cmd must be str or None')
    ws_state, ws_count, ws_lean, score, warnings = _classify_write_set_clarity(
        write_set)
    has_verify_cmd = bool(isinstance(verify_cmd, str) and verify_cmd.strip())
    if has_verify_cmd:
        score += 30
    else:
        warnings.append('verify_cmd_missing')
    prompt_chars = len(prompt_text or '')
    if prompt_chars == 0:
        warnings.append('prompt_empty')
    elif prompt_chars <= _WP_CLARITY_MAX_PROMPT_CHARS:
        score += 20
    else:
        warnings.append('prompt_too_large')
    return {
        'schema': _WP_CLARITY_SCHEMA,
        'state': 'ok',
        'clarity_score': score,
        'write_set_state': ws_state,
        'write_set_count': ws_count,
        'write_set_lean': ws_lean,
        'has_verify_cmd': has_verify_cmd,
        'prompt_chars': prompt_chars,
        'warnings': warnings,
    }


def safe_wp_clarity_diagnostics(
    prompt_text: str | None,
    *,
    write_set=None,
    verify_cmd: str | None = None,
) -> dict:
    """Fail-visible wrapper for ``evaluate_wp_clarity_score``."""
    try:
        return evaluate_wp_clarity_score(
            prompt_text, write_set=write_set, verify_cmd=verify_cmd)
    except Exception:
        return {
            'schema': _WP_CLARITY_SCHEMA,
            'state': 'unavailable',
            'clarity_score': None,
            'warnings': ['clarity_evaluation_unavailable'],
        }


def compile_dispatch_prompt(
    *, seg0_static_rules: str, frozen_blocks: Mapping[str, str] | None = None,
    controlled_metadata: Mapping[str, object] | None = None,
    working_items: Sequence[Mapping[str, object]] = (),
    recent_turns: Sequence[Mapping[str, object]] = (),
    required_turn_envelope: str = '', authoritative_binding_digests: Mapping[str, str] | None = None,
    ask_profile: Mapping | None = None, policy_max_bytes: int | None = None,
    protocol_family: str = 'dispatch', prefix_epoch: str | None = None,
) -> dict:
    """Compile a 4-segment cache-friendly dispatch prompt aligned with executor limits."""
    max_bytes, max_chars = policy_max_bytes, None
    if isinstance(ask_profile, Mapping):
        probe_budget = evaluate_executor_prompt_budget(ask_profile, '', policy_max_bytes)
        max_bytes, max_chars = probe_budget.get('effective_max_bytes'), probe_budget.get('effective_max_chars')
    compiled = compile_context(
        seg0_static_rules=seg0_static_rules, seg1_frozen_blocks=frozen_blocks,
        seg1_controlled_metadata=controlled_metadata, seg2_working_items=working_items,
        seg3_recent_turns=recent_turns, required_turn_envelope=required_turn_envelope,
        authoritative_binding_digests=authoritative_binding_digests,
        max_bytes=max_bytes, max_chars=max_chars, protocol_family=protocol_family,
        prefix_epoch=prefix_epoch,
    )
    if isinstance(ask_profile, Mapping):
        compiled['executor_budget'] = evaluate_executor_prompt_budget(
            ask_profile, compiled['compiled_text'], policy_max_bytes)
    return compiled


install_facade_bridge(__name__, (_dispatch_prompt_helpers,))
