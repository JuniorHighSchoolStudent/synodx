"""Dispatch task input: UTF-8 prompt loading and inline-material composition."""

import codecs
import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from .dispatch_executor_profile import (
    effective_entry, resolve_entry_for_mode, resolve_executor_input_limits,
)

_MATERIAL_HEADER = '===== FILE {path} (sha256 {digest}) ====='
_READ_ERROR = 'inline_file_unreadable'
_EMPTY_TREE_SHA = '4b825dc642cb6eb9a060e54bf8d69288f04904eb'
_ZERO_SHA = '0' * 40
_BLOB_PROBE_BYTES = 65536
_UNSUPPORTED_MODES = frozenset({'120000', '160000'})
_TEXT_BLOB_MODES = frozenset({'100644', '100755'})


class DispatchPromptError(ValueError):
    def __init__(self, code: str, message: str = ''):
        super().__init__(message or code)
        self.code = code


def _read_bytes(path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise DispatchPromptError(_READ_ERROR, f'{path}: {exc}') from exc


def load_task_prompt(task_file) -> str:
    """Read the task file as UTF-8 text; decoding problems fail closed."""
    raw = _read_bytes(task_file)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise DispatchPromptError('task_file_not_utf8', str(exc)) from exc


def material_record(path, raw: bytes) -> dict:
    return {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(),
            'bytes': len(raw)}


def _collect_fs_material_blocks(material_paths) -> tuple[list[str], list[dict]]:
    blocks, records = [], []
    for path in material_paths or ():
        raw = _read_bytes(path)
        try:
            body = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise DispatchPromptError('inline_file_not_utf8', f'{path}: {exc}') from exc
        rec = material_record(path, raw)
        records.append(rec)
        blocks.append(_MATERIAL_HEADER.format(path=path, digest=rec['sha256']))
        blocks.append(body)
    return blocks, records


def compose_prompt(prompt_text: str, material_paths=()) -> tuple[str, list[dict]]:
    """Append each material as a ``===== FILE <path> (sha256 ...) =====`` block.

    Returns the composed prompt and one hash record per material so receipts
    can prove exact bytes to review seats without workspace access.
    """
    return compose_prompt_with_blocks(prompt_text, material_paths, ())


def compose_prompt_with_blocks(
    prompt_text: str,
    fs_material_paths=(),
    packaged_blocks=(),
) -> tuple[str, list[dict]]:
    """Compose prompt with filesystem inline materials and in-memory packaged blocks."""
    blocks, records = _collect_fs_material_blocks(fs_material_paths)
    for rec, body in packaged_blocks or ():
        rec_copy = dict(rec)
        records.append(rec_copy)
        blocks.append(_MATERIAL_HEADER.format(path=rec_copy['path'],
                                              digest=rec_copy['sha256']))
        blocks.append(body)
    if not blocks:
        return prompt_text, records
    return '\n'.join([prompt_text.rstrip('\n'), *blocks]) + '\n', records


def _packaged_fail(reason: str, *, overflow: bool = False,
                   unsupported_object: bool = False, **extra) -> dict:
    result = {
        'ok': False,
        'overflow': overflow,
        'unsupported_object': unsupported_object,
        'reason': reason,
        'blocks': [],
        'materials': [],
        'summary': None,
    }
    result.update(extra)
    return result


def _verify_git_commit(root: Path, ref: str | None) -> str | None:
    if not isinstance(ref, str) or not ref.strip():
        return None
    proc = subprocess.run(
        ['git', '-C', str(root), 'rev-parse', '--verify', f'{ref.strip()}^{{commit}}'],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha if len(sha) == 40 else None


def _resolve_base_commit(root: Path, anchor_sha: str,
                         base_commit: str | None) -> tuple[str | None, str | None]:
    if base_commit is not None:
        base_sha = _verify_git_commit(root, base_commit)
        return (base_sha, 'explicit') if base_sha is not None else (None, None)
    proc = subprocess.run(
        ['git', '-C', str(root), 'rev-list', '--parents', '-n', '1', anchor_sha],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None, None
    parents = proc.stdout.strip().split()[1:]
    if not parents:
        return _EMPTY_TREE_SHA, 'empty_tree'
    if len(parents) == 1:
        return parents[0], 'parent'
    return parents[0], 'first_parent'


def _normalize_write_set(write_set: Sequence[str] | None) -> tuple[list[str] | None, list[str]]:
    if write_set is None:
        return [], []
    norm: set[str] = set()
    bad: list[str] = []
    for raw in write_set:
        if not isinstance(raw, str):
            bad.append(str(raw))
            continue
        s = raw.strip().replace('\\', '/')
        if (not s or '\x00' in s or s.startswith('/')
                or (len(s) >= 2 and s[1] == ':' and s[0].isalpha())):
            bad.append(raw)
            continue
        parts = [p for p in s.split('/') if p and p != '.']
        if not parts or '..' in parts:
            bad.append(raw)
            continue
        norm.add('/'.join(parts))
    return (None, sorted(set(bad))) if bad else (sorted(norm), [])


def _parse_diff_tree_entries(raw: bytes) -> dict | None:
    tokens = raw.split(b'\x00')
    affected: set[str] = set()
    blob_paths: set[str] = set()
    deleted: set[str] = set()
    unsupported: list[str] = []
    base_blobs: set[tuple[str, str]] = set()
    i = 0
    while i < len(tokens):
        if not tokens[i]:
            i += 1
            continue
        meta = tokens[i].decode('utf-8', errors='replace')
        if not meta.startswith(':'):
            i += 1
            continue
        fields = meta[1:].split(' ')
        if len(fields) < 5:
            return None
        src_mode, dst_mode, old_sha, _, status = fields[:5]
        s_char = status[:1]
        step = 3 if s_char in ('R', 'C') else 2
        if i + step > len(tokens):
            return None
        try:
            p1 = tokens[i + 1].decode('utf-8')
            p2 = tokens[i + 2].decode('utf-8') if step == 3 else None
        except UnicodeDecodeError:
            unsupported.append(tokens[i + 1].decode('utf-8', errors='replace'))
            i += step
            continue
        dst_path = p2 if p2 is not None else p1
        affected.add(p1)
        if p2 is not None:
            affected.add(p2)
        if src_mode in _UNSUPPORTED_MODES or dst_mode in _UNSUPPORTED_MODES:
            unsupported.append(dst_path)
        elif s_char == 'D' or dst_mode == '000000':
            deleted.add(dst_path)
        else:
            blob_paths.add(dst_path)
        if src_mode in _TEXT_BLOB_MODES and old_sha != _ZERO_SHA:
            base_blobs.add((p1, old_sha))
        i += step
    return {
        'file_count': len(affected),
        'blob_paths': sorted(blob_paths),
        'deleted_paths': sorted(deleted),
        'base_blobs': sorted(base_blobs),
        'unsupported': sorted(set(unsupported)),
    }


def _blob_is_text(root: Path, sha: str) -> bool:
    """Stream the entire blob in bounded chunks; require NUL-free UTF-8."""
    proc = subprocess.Popen(
        ['git', '-C', str(root), 'cat-file', 'blob', sha],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    try:
        decoder = codecs.getincrementaldecoder('utf-8')()
        while True:
            chunk = proc.stdout.read(_BLOB_PROBE_BYTES)
            if not chunk:
                break
            if b'\x00' in chunk:
                proc.kill()
                return False
            try:
                decoder.decode(chunk, final=False)
            except UnicodeDecodeError:
                proc.kill()
                return False
        try:
            decoder.decode(b'', final=True)
        except UnicodeDecodeError:
            return False
        return True
    finally:
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        proc.wait()


def _base_blob_offenders(root: Path, base_sha: str,
                         base_blobs: Sequence[tuple[str, str]]) -> list[str]:
    if base_sha == _EMPTY_TREE_SHA:
        return []
    return [path for path, sha in base_blobs if not _blob_is_text(root, sha)]


def _batch_check_blob_bytes(root: Path, anchor_sha: str,
                            blob_paths: Sequence[str]) -> tuple[int | None, list[str]]:
    if not blob_paths:
        return 0, []
    query = '\n'.join(f'{anchor_sha}:{p}' for p in blob_paths) + '\n'
    proc = subprocess.run(
        ['git', '-C', str(root), 'cat-file', '--batch-check'],
        input=query.encode('utf-8'), capture_output=True, check=False,
    )
    if proc.returncode != 0:
        return None, list(blob_paths)
    lines = proc.stdout.decode('utf-8', errors='replace').splitlines()
    if len(lines) != len(blob_paths):
        return None, list(blob_paths)
    total = 0
    for path, line in zip(blob_paths, lines):
        parts = line.split()
        if len(parts) < 3 or parts[1] != 'blob' or not parts[2].isdigit():
            return None, [path]
        total += int(parts[2])
    return total, []


def _read_repo_blobs(root: Path, anchor_sha: str,
                     blob_paths: Sequence[str]) -> tuple[list[tuple[dict, str]] | None, list[str]]:
    blocks: list[tuple[dict, str]] = []
    for rel in blob_paths:
        proc = subprocess.run(
            ['git', '-C', str(root), 'cat-file', 'blob', f'{anchor_sha}:{rel}'],
            capture_output=True, check=False,
        )
        if proc.returncode != 0 or b'\x00' in proc.stdout:
            return None, [rel]
        try:
            text = proc.stdout.decode('utf-8')
        except UnicodeDecodeError:
            return None, [rel]
        rec = {
            'kind': 'repo_blob',
            'path': rel,
            'code_anchor': anchor_sha,
            'sha256': hashlib.sha256(proc.stdout).hexdigest(),
            'bytes': len(proc.stdout),
        }
        blocks.append((rec, text))
    return blocks, []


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
    max_bytes: int = 65536,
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
